import copy
import io
import re
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from django.core.management import call_command

from listings.models import (Community, CommunityGroceryStore, CommunityTransitStation, Downtown, FloorPlan, GroceryStore, GuidedSearchEvent, Listing, ListingGroceryStore, ListingImage, ListingInquiry, ListingSchool, ListingTransitStation, MODE_BADGE_COLORS, School, StationRoute, TransitAgency, TransitRoute, TransitStation, Unit, UserListingEvent)
from listings.services import (commute_score, distance, downtowns, drivetime, greatschools,
                               groceries, gtfs, transit)
from portal.models import Lead


class ListingWorkflowTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username='owner',
            password='pw',
            email='owner@example.com',
        )
        self.agent = User.objects.create_user(
            username='agent',
            password='pw',
            email='agent@example.com',
            is_staff=True,
        )
        self.active_listing = Listing.objects.create(
            owner=self.owner,
            title='Active Rental',
            description='Visible listing',
            category='rentals',
            city='Irving',
            price=Decimal('1800.00'),
            bedrooms=2,
            status='active',
            tags='pet-friendly, parking',
        )
        self.expired_listing = Listing.objects.create(
            owner=self.owner,
            title='Expired Rental',
            description='Expired listing',
            category='rentals',
            city='Irving',
            price=Decimal('1500.00'),
            status='active',
            expires_at=date.today() - timedelta(days=1),
        )
        self.other_owner = User.objects.create_user(
            username='other-owner',
            password='pw',
            email='other-owner@example.com',
        )
        self.other_listing = Listing.objects.create(
            owner=self.other_owner,
            title='Other Rental',
            description='Visible listing from another owner',
            category='rentals',
            city='Irving',
            price=Decimal('1750.00'),
            bedrooms=2,
            status='active',
        )
        self.community = Community.objects.create(
            owner=self.owner,
            name='The Reserve',
            description='Modern apartments with pool and gym.',
            city='Irving',
            status='active',
            contact_email='leasing@reserve.example.com',
            community_type='apartment_complex',
        )
        self.community_floor_plan = FloorPlan.objects.create(
            community=self.community,
            name='B1',
            bedrooms=2,
            bathrooms=2,
        )
        Unit.objects.create(
            floor_plan=self.community_floor_plan,
            unit_number='201',
            price=Decimal('1700.00'),
            status='available',
        )

    def test_listing_list_hides_expired_listing(self):
        response = self.client.get(reverse('listing_list'))
        self.assertEqual(response.status_code, 200)
        listings = response.context['listings']
        self.assertIn(self.active_listing, listings)
        self.assertNotIn(self.expired_listing, listings)

    def test_listing_list_includes_owners_own_listings_badged(self):
        # Owners search to see how renters see them; hiding their own inventory
        # made the match count disagree with the live-inventory total.
        self.client.force_login(self.owner)

        response = self.client.get(reverse('listing_list'))

        self.assertEqual(response.status_code, 200)
        listings = response.context['listings']
        self.assertIn(self.active_listing, listings)
        self.assertIn(self.other_listing, listings)
        self.assertContains(response, 'Your listing')

    def test_guided_search_post_creates_lead_preference_and_session(self):
        user = User.objects.create_user(
            username='priya',
            password='pw',
            email='priya@example.com',
            first_name='Priya',
        )
        self.client.force_login(user)

        response = self.client.post('/search/guided/', {
            'category': 'rentals',
            'city': 'Plano',
            'bedrooms': '2',
            'max_price': '2400',
            'tags': 'parking,pool',
            'available_by': '2026-05-01',
            'fmm': '1',
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('listing_list') + '?'))
        lead = Lead.objects.get(email='priya@example.com', source='guided_search')
        self.assertEqual(lead.preference.city, 'Plano')
        self.assertEqual(lead.preference.bedrooms, 2)
        self.assertEqual(lead.preference.max_budget, Decimal('2400'))
        self.assertEqual(self.client.session['gs_lead_id'], lead.pk)
        self.assertTrue(GuidedSearchEvent.objects.filter(event_type='complete').exists())

    def test_guided_search_results_include_matching_communities_for_apartments(self):
        self.community.community_amenities = 'pool, gym'
        self.community.save(update_fields=['community_amenities'])

        response = self.client.get(reverse('listing_list'), {
            'category': 'rentals',
            'city': 'Irving',
            'property_type': 'apartment',
            'bedrooms': '2',
            'max_price': '1800',
            'tags': 'pool',
            'fmm': '1',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.community, response.context['communities'])
        self.assertEqual(response.context['total_matches'], len(response.context['listings']) + 1)
        self.assertContains(response, 'The Reserve')
        self.assertContains(response, 'Verified community')
        self.assertContains(response, 'Pool')
        self.assertContains(response, 'match')

    def test_community_card_has_message_button_to_inquiry_form(self):
        response = self.client.get(reverse('listing_list'), {
            'category': 'rentals',
            'city': 'Irving',
            'property_type': 'apartment',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.community, response.context['communities'])
        self.assertContains(
            response,
            f'href="{reverse("community_detail", args=[self.community.pk])}#inquiry-form" class="result-msg">Message</a>',
            html=False,
        )

    def test_listing_inquiry_creates_assigned_lead_and_sends_email(self):
        response = self.client.post(f'/listing/{self.active_listing.pk}/', {
            'name': 'Arjun Patel',
            'email': 'arjun@example.com',
            'phone': '5551234567',
            'message': 'I am interested in this listing.',
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(ListingInquiry.objects.count(), 1)
        lead = Lead.objects.get(email='arjun@example.com', source='inquiry')
        self.assertEqual(lead.listing, self.active_listing)
        self.assertEqual(lead.assigned_agent, self.agent)
        self.assertEqual(lead.preference.city, 'Irving')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('New inquiry for', mail.outbox[0].subject)

    def test_community_detail_renders_and_accepts_tour_request(self):
        response = self.client.get(f'/communities/{self.community.pk}/')

        self.assertEqual(response.status_code, 200)

        response = self.client.post(f'/communities/{self.community.pk}/', {
            'name': 'Taylor Reed',
            'email': 'taylor@example.com',
            'phone': '5551112222',
            'message': 'I would like to tour this week.',
            'tour_type': 'virtual',
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        lead = Lead.objects.get(email='taylor@example.com', source='inquiry')
        self.assertIsNone(lead.listing)
        self.assertEqual(lead.community, self.community)
        self.assertEqual(lead.assigned_agent, self.agent)
        self.assertEqual(lead.preference.city, 'Irving')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('New community tour request', mail.outbox[0].subject)

    def test_log_impressions_requires_csrf(self):
        response = Client(enforce_csrf_checks=True).post(
            '/listing/impressions/',
            data='{"search_id": "", "impressions": []}',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_log_impressions_accepts_community_events(self):
        client = Client(enforce_csrf_checks=True)
        response = client.get('/')
        self.assertEqual(response.status_code, 200)
        csrf_token = response.cookies['csrftoken'].value

        response = client.post('/listing/impressions/', {
            'search_id': '',
            'impressions': [
                {'kind': 'community', 'pk': self.community.pk, 'rank': 0, 'fmm_score': None},
                {'kind': 'listing', 'pk': self.active_listing.pk, 'rank': 1, 'fmm_score': 0.75},
            ],
        }, content_type='application/json', HTTP_X_CSRFTOKEN=csrf_token)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(UserListingEvent.objects.filter(event_type='impression').count(), 2)
        self.assertTrue(UserListingEvent.objects.filter(community=self.community, listing__isnull=True).exists())
        self.assertTrue(UserListingEvent.objects.filter(listing=self.active_listing).exists())


class PartnerCsvImportTests(TestCase):
    """
    Covers the two rules that make partner ingestion safe to re-run:
    stable identity (upsert, never duplicate) and two-strike deactivation.
    """

    HEADER = ('source_listing_id,address_line,city,price,bedrooms,property_type\n')

    def setUp(self):
        self.owner = User.objects.create_user(
            username='partner-owner', password='pw', email='pm@example.com')

    def _org(self, slug='acme'):
        from partners.models import Membership, Organization
        org, created = Organization.objects.get_or_create(
            slug=slug, defaults={'name': slug.title(), 'status': 'active'})
        if created:
            Membership.objects.create(user=self.owner, organization=org, role='owner')
        return org

    def _import(self, body, **kwargs):
        from listings.services.partner_import import CsvAdapter, import_partner_inventory
        slug = kwargs.pop('partner_ref', 'acme')
        kwargs.setdefault('organization', self._org(slug))
        return import_partner_inventory(CsvAdapter(io.StringIO(body)), **kwargs)

    def test_import_creates_listings_from_csv(self):
        result = self._import(
            self.HEADER
            + 'A-1,100 Main St,Dallas,1500,1,apartment\n'
            + 'A-2,102 Main St,Dallas,1800,2,apartment\n')

        self.assertEqual(result.created, 2)
        self.assertEqual(Listing.objects.filter(organization=self._org('acme')).count(), 2)

        listing = Listing.objects.get(source_listing_id='A-1')
        self.assertEqual(listing.price, Decimal('1500'))
        self.assertEqual(listing.source_type, 'partner_csv')
        self.assertEqual(listing.title, '1BR Apartment in Dallas')

    def test_reimport_updates_instead_of_duplicating(self):
        self._import(self.HEADER + 'A-1,100 Main St,Dallas,1500,1,apartment\n')
        result = self._import(self.HEADER + 'A-1,100 Main Street,Dallas,1595,1,apartment\n')

        self.assertEqual(result.created, 0)
        self.assertEqual(result.updated, 1)
        self.assertEqual(Listing.objects.filter(organization=self._org('acme')).count(), 1)
        # Address changed but identity held — the old bug would have made a second row.
        self.assertEqual(Listing.objects.get(source_listing_id='A-1').price, Decimal('1595'))

    def test_absent_listing_needs_two_runs_to_deactivate(self):
        both = (self.HEADER
                + 'A-1,100 Main St,Dallas,1500,1,apartment\n'
                + 'A-2,102 Main St,Dallas,1800,2,apartment\n')
        self._import(both)

        # First run without A-2: pending, still visible.
        result = self._import(self.HEADER + 'A-1,100 Main St,Dallas,1500,1,apartment\n',
                              deactivation_ceiling=0.9)
        self.assertEqual(result.pending_deactivation, 1)
        self.assertEqual(result.deactivated, 0)
        absent = Listing.objects.get(source_listing_id='A-2')
        self.assertEqual(absent.status, 'active')
        self.assertIsNotNone(absent.deactivation_pending_since)

        # Second run without A-2: now closed.
        result = self._import(self.HEADER + 'A-1,100 Main St,Dallas,1500,1,apartment\n',
                              deactivation_ceiling=0.9)
        self.assertEqual(result.deactivated, 1)
        self.assertEqual(Listing.objects.get(source_listing_id='A-2').status, 'closed')

    def test_returning_listing_clears_pending_deactivation(self):
        both = (self.HEADER
                + 'A-1,100 Main St,Dallas,1500,1,apartment\n'
                + 'A-2,102 Main St,Dallas,1800,2,apartment\n')
        self._import(both)
        self._import(self.HEADER + 'A-1,100 Main St,Dallas,1500,1,apartment\n',
                     deactivation_ceiling=0.9)
        self._import(both)

        restored = Listing.objects.get(source_listing_id='A-2')
        self.assertIsNone(restored.deactivation_pending_since)
        self.assertEqual(restored.status, 'active')

    def test_truncated_file_aborts_instead_of_mass_deactivating(self):
        rows = ''.join(
            f'A-{n},{n} Main St,Dallas,1500,1,apartment\n' for n in range(10))
        self._import(self.HEADER + rows)

        # A file with one row would retire 9 of 10 — that is a broken upload.
        result = self._import(self.HEADER + 'A-0,0 Main St,Dallas,1500,1,apartment\n')

        self.assertFalse(result.ok)
        self.assertIn('partial upload', result.aborted_reason)
        self.assertEqual(
            Listing.objects.filter(organization=self._org('acme')).exclude(status='closed').count(), 10)

    def test_bad_rows_are_rejected_without_failing_the_file(self):
        result = self._import(
            self.HEADER
            + 'A-1,100 Main St,Dallas,1500,1,apartment\n'
            + 'A-2,102 Main St,Dallas,not-a-number,2,apartment\n'
            + ',104 Main St,Dallas,1900,2,apartment\n')

        self.assertEqual(result.created, 1)
        self.assertEqual(len(result.rejections), 2)
        reasons = ' '.join(r.reason for r in result.rejections)
        self.assertIn('price', reasons)
        self.assertIn('source_listing_id is required', reasons)

    def test_missing_required_column_rejects_whole_file(self):
        result = self._import('address_line,city,price\n100 Main St,Dallas,1500\n')

        self.assertFalse(result.ok)
        self.assertIn('source_listing_id', result.rejections[0].reason)
        self.assertEqual(Listing.objects.count(), 0)

    def test_partners_do_not_deactivate_each_others_listings(self):
        self._import(self.HEADER + 'A-1,100 Main St,Dallas,1500,1,apartment\n',
                     partner_ref='acme')
        self._import(self.HEADER + 'B-1,200 Elm St,Plano,1600,1,apartment\n',
                     partner_ref='globex')

        acme = Listing.objects.get(organization=self._org('acme'))
        self.assertEqual(acme.status, 'active')
        self.assertIsNone(acme.deactivation_pending_since)

    def test_pipe_separated_tags_become_comma_separated(self):
        self._import('source_listing_id,address_line,city,price,tags\n'
                     'A-1,100 Main St,Dallas,1500,pet-friendly|parking\n')

        listing = Listing.objects.get(source_listing_id='A-1')
        self.assertEqual(listing.tags, 'pet-friendly, parking')
        self.assertEqual(listing.get_tags_list(), ['pet-friendly', 'parking'])


class PartnerCommunityImportTests(TestCase):
    """
    Units inside a managed property must import as Community -> FloorPlan -> Unit,
    because that is what renders the Community chip and the floor-plan tables.
    """

    HEADER = ('community_ref,community_name,community_city,floor_plan_name,'
              'unit_number,bedrooms,bathrooms,square_footage,price\n')

    ROWS = ('MAPLE,Maple Court,Dallas,A1 - 1 Bed,101,1,1,720,1450\n'
            'MAPLE,Maple Court,Dallas,A1 - 1 Bed,104,1,1,720,1495\n'
            'MAPLE,Maple Court,Dallas,B2 - 2 Bed,201,2,2,1040,1875\n')

    def setUp(self):
        self.owner = User.objects.create_user(
            username='pm-owner', password='pw', email='pm2@example.com')

    def _org(self, slug='acme'):
        from partners.models import Membership, Organization
        org, created = Organization.objects.get_or_create(
            slug=slug, defaults={'name': slug.title(), 'status': 'active'})
        if created:
            Membership.objects.create(user=self.owner, organization=org, role='owner')
        return org

    def _import(self, body, **kwargs):
        from listings.services.partner_import import CsvAdapter, import_partner_inventory
        slug = kwargs.pop('partner_ref', 'acme')
        kwargs.setdefault('organization', self._org(slug))
        return import_partner_inventory(CsvAdapter(io.StringIO(body)), **kwargs)

    def test_unit_rows_build_the_community_hierarchy(self):
        result = self._import(self.HEADER + self.ROWS)

        self.assertEqual(result.communities, 1)
        self.assertEqual(result.floor_plans, 2)
        self.assertEqual(result.units, 3)

        community = Community.objects.get(name='Maple Court')
        self.assertEqual(community.managed_by, self._org('acme'))
        self.assertEqual(community.floor_plans.count(), 2)
        # These three properties drive the search card.
        self.assertEqual(community.available_unit_count, 3)
        self.assertEqual(community.price_range, (Decimal('1450'), Decimal('1875')))
        self.assertEqual(community.bedroom_types, [1, 2])

    def test_repeated_community_columns_do_not_duplicate_the_community(self):
        self._import(self.HEADER + self.ROWS)
        result = self._import(self.HEADER + self.ROWS)

        self.assertEqual(Community.objects.filter(managed_by=self._org('acme')).count(), 1)
        self.assertEqual(FloorPlan.objects.count(), 2)
        self.assertEqual(Unit.objects.count(), 3)
        self.assertEqual(result.communities, 0)   # updated, not created

    def test_absent_unit_needs_two_runs_to_go_off_market(self):
        self._import(self.HEADER + self.ROWS)
        shorter = self.HEADER + ''.join(self.ROWS.splitlines(keepends=True)[:2])

        result = self._import(shorter, deactivation_ceiling=0.9)
        self.assertEqual(result.pending_deactivation, 1)
        unit = Unit.objects.get(source_unit_id='201')
        self.assertEqual(unit.status, 'available')

        result = self._import(shorter, deactivation_ceiling=0.9)
        self.assertEqual(result.deactivated, 1)
        unit.refresh_from_db()
        self.assertEqual(unit.status, Unit.OFF_MARKET)

    def test_off_market_unit_drops_out_of_the_community_card(self):
        self._import(self.HEADER + self.ROWS)
        shorter = self.HEADER + ''.join(self.ROWS.splitlines(keepends=True)[:2])
        self._import(shorter, deactivation_ceiling=0.9)
        self._import(shorter, deactivation_ceiling=0.9)

        community = Community.objects.get(name='Maple Court')
        self.assertEqual(community.available_unit_count, 2)
        # The 2BR floor plan is gone from the chip row, and the top price with it.
        self.assertEqual(community.price_range, (Decimal('1450'), Decimal('1495')))

    def test_price_changes_update_the_existing_unit(self):
        self._import(self.HEADER + self.ROWS)
        bumped = self.ROWS.replace(',1450\n', ',1550\n')
        self._import(self.HEADER + bumped)

        self.assertEqual(Unit.objects.get(source_unit_id='101').price, Decimal('1550'))
        self.assertEqual(Unit.objects.count(), 3)

    def test_one_file_can_carry_communities_and_standalone_rentals(self):
        body = ('community_ref,community_name,community_city,floor_plan_name,unit_number,'
                'bedrooms,bathrooms,square_footage,price,source_listing_id,address_line,city\n'
                'MAPLE,Maple Court,Dallas,A1 - 1 Bed,101,1,1,720,1450,,,\n'
                ',,,,,,,,2400,SFH-1,1807 Cedar Ln,Plano\n')
        result = self._import(body)

        self.assertEqual(result.communities, 1)
        self.assertEqual(result.units, 1)
        self.assertEqual(Listing.objects.filter(organization=self._org('acme')).count(), 1)
        self.assertEqual(Listing.objects.get(source_listing_id='SFH-1').city, 'Plano')

    def test_community_row_missing_floor_plan_is_rejected(self):
        result = self._import(
            'community_ref,community_name,community_city,floor_plan_name,unit_number,bedrooms,price\n'
            'MAPLE,Maple Court,Dallas,,101,1,1450\n')

        self.assertFalse(result.ok)
        self.assertIn('floor_plan_name is required', result.rejections[0].reason)

    def test_units_from_one_partner_do_not_withdraw_anothers(self):
        self._import(self.HEADER + self.ROWS, partner_ref='acme')
        self._import('community_ref,community_name,community_city,floor_plan_name,'
                     'unit_number,bedrooms,bathrooms,square_footage,price\n'
                     'ELM,Elm Tower,Plano,C1,301,1,1,600,1300\n', partner_ref='globex')

        for unit in Unit.objects.filter(floor_plan__community__managed_by=self._org('acme')):
            self.assertEqual(unit.status, 'available')
            self.assertIsNone(unit.deactivation_pending_since)


class NearbySchoolTests(TestCase):
    """
    Covers the GreatSchools sync and the card it feeds.

    The API is never called: `_fake_response` stands in for it, so these tests
    pin our mapping and write behaviour rather than GreatSchools' uptime.
    """

    # The three schools from the reference design, deliberately supplied out of
    # display order and mixing the two field spellings the API has shipped.
    PAYLOAD = {'schools': [
        {'universal-id': 'gs-3', 'name': 'Central High School', 'level-codes': 'h',
         'gradeRange': '9-12', 'rating': 6, 'test-score-rating': 7,
         'college-readiness-rating': 6, 'student-progress-rating': 4, 'distance': 1.9},
        {'universalId': 'gs-1', 'name': 'Freedom Elementary School', 'levelCodes': 'e',
         'grade-range': 'PK-4', 'rating': 8, 'testScoreRating': 8,
         'studentProgressRating': 8, 'distance': 1.42},
        {'universal-id': 'gs-2', 'name': 'Hillwood Middle School', 'level-codes': 'm',
         'gradeRange': '7, 8', 'rating': 8, 'test-score-rating': 8,
         'student-progress-rating': 7, 'distance': 3.4},
    ]}

    def setUp(self):
        # A pre_save signal geocodes every Listing.save(), and sync_instance
        # saves. Stubbed for the whole class so these tests never call Google —
        # including on the save that stamps schools_updated.
        patcher = mock.patch('listings.services.geocoding.geocode_address',
                             return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = User.objects.create_user(username='schoolowner', password='pw')
        self.listing = Listing.objects.create(
            owner=self.owner,
            title='Geocoded Rental',
            description='Has coordinates',
            category='rentals',
            price=Decimal('1500'),
            city='Keller',
            state='TX',
            status='active',
            latitude=Decimal('32.914178'),
            longitude=Decimal('-96.964342'),
        )
        cache.clear()  # the service caches per coordinate grid square

    def _sync(self, payload=None, status=200, **kwargs):
        body = self.PAYLOAD if payload is None else payload

        class _Resp:
            status_code = status

            def raise_for_status(self):
                if status >= 400:
                    raise requests.HTTPError(f'{status}')

            def json(self):
                return body

        with override_settings(GREATSCHOOLS_API_KEY='test-key'):
            with mock.patch('listings.services.greatschools.requests.get',
                            return_value=_Resp()) as get:
                result = greatschools.sync_instance(self.listing, **kwargs)
        return result, get

    def test_sync_stores_schools_and_distances(self):
        count, _ = self._sync()

        self.assertEqual(count, 3)
        self.assertEqual(School.objects.count(), 3)

        freedom = School.objects.get(gs_id='gs-1')
        self.assertEqual(freedom.name, 'Freedom Elementary School')
        self.assertEqual(freedom.grade_range, 'PK-4')
        self.assertEqual(freedom.rating, 8)
        # 1.42 from the API rounds to the one decimal place the card shows.
        link = ListingSchool.objects.get(listing=self.listing, school=freedom)
        self.assertEqual(link.distance_miles, Decimal('1.4'))

    def test_cards_read_elementary_then_middle_then_high(self):
        self._sync()
        self.assertEqual(
            [l.school.name for l in self.listing.school_cards],
            ['Freedom Elementary School', 'Hillwood Middle School', 'Central High School'],
        )

    def test_only_populated_rating_rows_are_offered(self):
        self._sync()
        elementary = School.objects.get(gs_id='gs-1')
        high = School.objects.get(gs_id='gs-3')

        # College readiness is a high-school measure — the elementary card must
        # not show an empty row for it.
        self.assertEqual([label for label, _ in elementary.rating_rows],
                         ['Test Score Rating', 'Student Progress Rating'])
        self.assertIn('College Readiness Rating', [label for label, _ in high.rating_rows])

    def test_a_failed_lookup_leaves_stored_schools_alone(self):
        self._sync()
        self.assertEqual(self.listing.nearby_schools.count(), 3)

        cache.clear()
        count, _ = self._sync(status=500, force=True)

        # A quota error or outage must not read as "this address has no schools".
        self.assertIsNone(count)
        self.assertEqual(self.listing.nearby_schools.count(), 3)

    def test_a_school_that_leaves_the_radius_is_unlinked(self):
        self._sync()
        cache.clear()

        shrunk = {'schools': [self.PAYLOAD['schools'][1]]}  # elementary only
        count, _ = self._sync(payload=shrunk, force=True)

        self.assertEqual(count, 1)
        self.assertEqual([l.school.gs_id for l in self.listing.school_cards], ['gs-1'])
        # The School rows survive — another listing may still be near them.
        self.assertEqual(School.objects.count(), 3)

    def test_fresh_listings_are_not_refetched_without_force(self):
        self._sync()
        cache.clear()

        count, get = self._sync()
        self.assertIsNone(count)
        get.assert_not_called()

    def test_repeat_sync_updates_rather_than_duplicates(self):
        self._sync()
        cache.clear()

        rerated = copy.deepcopy(self.PAYLOAD)
        rerated['schools'][0]['rating'] = 9  # GreatSchools re-rates Central High
        self._sync(payload=rerated, force=True)

        self.assertEqual(School.objects.count(), 3)
        self.assertEqual(ListingSchool.objects.filter(listing=self.listing).count(), 3)
        self.assertEqual(School.objects.get(gs_id='gs-3').rating, 9)

    def test_rows_without_an_id_are_dropped(self):
        # Storing these would create a duplicate School on every refresh.
        count, _ = self._sync(payload={'schools': [{'name': 'Nameless School', 'rating': 5}]})
        self.assertEqual(count, 0)
        self.assertEqual(School.objects.count(), 0)

    def test_no_api_key_means_no_call_and_no_schools(self):
        with override_settings(GREATSCHOOLS_API_KEY=''):
            with mock.patch('listings.services.greatschools.requests.get') as get:
                count = greatschools.sync_instance(self.listing)

        get.assert_not_called()
        self.assertIsNone(count)
        self.assertEqual(self.listing.nearby_schools.count(), 0)

    def test_ungeocoded_listing_is_skipped(self):
        bare = Listing.objects.create(
            owner=self.owner, title='No coords', description='x',
            category='rentals', price=Decimal('900'), city='Keller', status='active',
        )
        with override_settings(GREATSCHOOLS_API_KEY='test-key'):
            with mock.patch('listings.services.greatschools.requests.get') as get:
                self.assertIsNone(greatschools.sync_instance(bare))
        get.assert_not_called()

    def test_nearby_listings_share_one_api_call(self):
        """Units in one community must not cost one call each."""
        self._sync()
        # ~20cm away: the same grid square, so the cached response should serve it.
        twin = Listing.objects.create(
            owner=self.owner, title='Same block', description='x', category='rentals',
            price=Decimal('1600'), city='Keller', status='active',
            latitude=Decimal('32.914180'), longitude=Decimal('-96.964340'),
        )
        with override_settings(GREATSCHOOLS_API_KEY='test-key'):
            with mock.patch('listings.services.greatschools.requests.get') as get:
                greatschools.sync_instance(twin)
        get.assert_not_called()
        self.assertEqual(twin.nearby_schools.count(), 3)

    def test_detail_page_renders_the_card(self):
        self._sync()
        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        body = response.content.decode()

        self.assertContains(response, 'Nearby schools in Keller')
        self.assertContains(response, 'Freedom Elementary School')
        self.assertContains(response, 'Grades 9-12')
        # Attribution is a licence condition of showing the rating.
        self.assertIn('GreatSchools', body)
        # High school only, so exactly one such row on the page.
        self.assertEqual(body.count('College Readiness Rating'), 1)

    def test_card_is_absent_when_no_schools_are_stored(self):
        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertNotContains(response, 'Nearby schools')

    def test_rating_colors_band_the_way_the_design_does(self):
        self.assertEqual(School(rating=8).rating_color, '#2b7c9e')   # blue
        self.assertEqual(School(rating=6).rating_color, '#4c8c3f')   # green
        self.assertEqual(School(rating=2).rating_color, '#c0642a')   # orange
        self.assertEqual(School(rating=None).rating_color, '#6b7280')  # unrated

    def test_multi_level_school_sorts_with_its_lowest_level(self):
        # A K-8 campus belongs where a parent looking for an elementary school
        # would scan, not after the middle schools.
        self.assertEqual(School.rank_for_levels('e,m'), School.rank_for_levels('e'))


class NearestDowntownTests(TestCase):
    """Downtown matching is local maths over a curated table — no API involved."""

    def setUp(self):
        patcher = mock.patch('listings.services.geocoding.geocode_address', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = User.objects.create_user(username='dtowner', password='pw')
        self.dallas = Downtown.objects.create(
            name='Downtown Dallas', city='Dallas', state='TX',
            latitude=Decimal('32.7767'), longitude=Decimal('-96.7970'))
        self.fort_worth = Downtown.objects.create(
            name='Downtown Fort Worth', city='Fort Worth', state='TX',
            latitude=Decimal('32.7555'), longitude=Decimal('-97.3308'))

    def _listing(self, lat, lng, **kwargs):
        return Listing.objects.create(
            owner=self.owner, title='L', description='x', category='rentals',
            price=Decimal('1500'), city=kwargs.pop('city', 'Dallas'),
            status='active', latitude=Decimal(str(lat)), longitude=Decimal(str(lng)), **kwargs)

    def test_haversine_matches_a_known_distance(self):
        # Dallas to Fort Worth city centres is a shade over 30 miles.
        miles = distance.haversine_miles(32.7767, -96.7970, 32.7555, -97.3308)
        self.assertAlmostEqual(miles, 31.0, delta=0.5)

    def test_haversine_returns_none_on_missing_coordinates(self):
        self.assertIsNone(distance.haversine_miles(None, -96.79, 32.77, -96.79))
        self.assertIsNone(distance.haversine_miles(32.77, -96.79, 32.77, None))

    def test_nearest_downtown_can_be_another_city(self):
        # A listing in west Irving is nearer Fort Worth than its own city hall.
        # Ignoring city boundaries is the point — this is a commute cue.
        listing = self._listing(32.76, -97.20, city='Irving')
        downtowns.assign_instance(listing)
        self.assertEqual(listing.nearest_downtown, self.fort_worth)

    def test_assign_sets_distance_to_one_decimal(self):
        listing = self._listing(32.7767, -96.7970)
        self.assertTrue(downtowns.assign_instance(listing))
        self.assertEqual(listing.nearest_downtown, self.dallas)
        self.assertEqual(listing.downtown_distance_miles, 0.0)

    def test_inactive_downtowns_are_not_matched(self):
        Downtown.objects.update(is_active=False)
        listing = self._listing(32.7767, -96.7970)
        self.assertFalse(downtowns.assign_instance(listing))
        self.assertIsNone(listing.nearest_downtown)

    def test_a_listing_that_stops_matching_is_cleared(self):
        listing = self._listing(32.7767, -96.7970)
        downtowns.assign_instance(listing)
        listing.save()

        Downtown.objects.update(is_active=False)
        downtowns.assign_instance(listing)

        # A stale downtown left behind would misreport the commute.
        self.assertIsNone(listing.nearest_downtown)
        self.assertIsNone(listing.downtown_distance_miles)

    def test_ungeocoded_listing_matches_nothing(self):
        bare = Listing.objects.create(
            owner=self.owner, title='No coords', description='x', category='rentals',
            price=Decimal('900'), city='Dallas', status='active')
        self.assertFalse(downtowns.assign_instance(bare))

    def test_seed_command_is_idempotent(self):
        call_command('seed_downtowns', verbosity=0)
        first = Downtown.objects.count()
        call_command('seed_downtowns', verbosity=0)
        self.assertEqual(Downtown.objects.count(), first)

    def test_missing_only_skips_already_assigned_rows(self):
        """The deploy runs this on every boot — it must be a no-op once settled."""
        assigned = self._listing(32.7767, -96.7970)
        downtowns.assign_instance(assigned)
        assigned.save()
        unassigned = self._listing(32.7555, -97.3308)

        call_command('assign_downtowns', '--missing-only', verbosity=0)

        unassigned.refresh_from_db()
        self.assertEqual(unassigned.nearest_downtown, self.fort_worth)
        # Re-running changes nothing further.
        call_command('assign_downtowns', '--missing-only', verbosity=0)
        self.assertEqual(Listing.objects.filter(nearest_downtown__isnull=True).count(), 0)

    def test_assign_does_not_trigger_the_geocoding_signal(self):
        """
        bulk_update, not save(). This command runs on every container boot, and
        save() would fire pre_save -> geocode_on_save -> a Google call for any
        row whose address drifted from geocoded_address.
        """
        listing = self._listing(32.7767, -96.7970)
        Listing.objects.filter(pk=listing.pk).update(geocoded_address='stale mismatch')

        with mock.patch('listings.services.geocoding.geocode_address') as geo:
            call_command('assign_downtowns', verbosity=0)

        geo.assert_not_called()
        listing.refresh_from_db()
        self.assertEqual(listing.nearest_downtown, self.dallas)

    def test_detail_page_shows_the_downtown_row(self):
        listing = self._listing(32.7767, -96.7970)
        downtowns.assign_instance(listing)
        listing.save()

        response = Client().get(reverse('listing_detail', args=[listing.pk]))
        self.assertContains(response, 'Neighborhood')
        self.assertContains(response, 'Downtown Dallas')
        self.assertContains(response, 'nearest downtown')


class NearbyGroceryTests(TestCase):
    """
    Covers the Places sync and, above all, what it refuses to store.

    The API is never called — `_sync` stands in for it.
    """

    def _place(self, place_id, name, lat, lng, types=('supermarket',)):
        return {'id': place_id, 'displayName': {'text': name}, 'types': list(types),
                'formattedAddress': f'{name}, TX', 'location': {'latitude': lat, 'longitude': lng}}

    def setUp(self):
        patcher = mock.patch('listings.services.geocoding.geocode_address', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = User.objects.create_user(username='groceryowner', password='pw')
        self.listing = Listing.objects.create(
            owner=self.owner, title='Geocoded Rental', description='x', category='rentals',
            price=Decimal('1500'), city='Keller', state='TX', status='active',
            latitude=Decimal('32.9346'), longitude=Decimal('-97.2289'))
        cache.clear()

    def _sync(self, places, status=200, **kwargs):
        class _Resp:
            status_code = status

            def raise_for_status(self):
                if status >= 400:
                    raise requests.HTTPError(f'{status}')

            def json(self):
                return {'places': places}

        with override_settings(GOOGLE_PLACES_API_KEY='test-key'):
            with mock.patch('listings.services.groceries.requests.post',
                            return_value=_Resp()) as post:
                result = groceries.sync_instance(self.listing, **kwargs)
        return result, post

    # ── the chain whitelist ───────────────────────────────────────────────

    def test_known_chains_resolve_to_canonical_names(self):
        for raw, expected in [
            ('Walmart Supercenter', 'Walmart'),
            ('Walmart Neighborhood Market', 'Walmart'),
            ("Sam's Club", "Sam's Club"),
            ('Costco Wholesale', 'Costco'),
            ('Kroger', 'Kroger'),
            ('H-E-B plus!', 'H-E-B'),
            ('HEB', 'H-E-B'),
            ('Sprouts Farmers Market', 'Sprouts'),
        ]:
            self.assertEqual(groceries.match_chain(raw), expected, raw)

    def test_petrol_stations_are_never_groceries(self):
        for name in ('Shell', '7-Eleven', 'QuikTrip', 'RaceTrac', 'Exxon', 'Buc-ee’s'):
            self.assertIsNone(groceries.match_chain(name), name)

    def test_chain_branded_fuel_and_pharmacy_outlets_are_excluded(self):
        # The subtle case: these carry a real chain name but are not a grocery
        # run, and Places returns them as separate places in the same car park.
        for name in ("Sam's Club Gas", 'Costco Gasoline', 'Kroger Fuel Center',
                     'Walmart Pharmacy', 'Walmart Auto Care Center', 'Costco Tire Center'):
            self.assertIsNone(groceries.match_chain(name), name)

    def test_a_place_typed_as_a_gas_station_is_dropped(self):
        # Belt and braces: the type check catches what the name check misses.
        count, _ = self._sync([self._place('p1', 'Kroger', 32.93, -97.22,
                                           types=('gas_station', 'supermarket'))])
        self.assertEqual(count, 0)
        self.assertEqual(GroceryStore.objects.count(), 0)

    def test_unknown_independents_are_dropped(self):
        count, _ = self._sync([self._place('p1', 'Bobs Corner Store', 32.93, -97.22)])
        self.assertEqual(count, 0)

    # ── sync behaviour ────────────────────────────────────────────────────

    def test_sync_stores_chains_with_distances(self):
        count, _ = self._sync([
            self._place('p1', 'Kroger', 32.9400, -97.2300),
            self._place('p2', 'Costco Wholesale', 32.9800, -97.2800),
        ])
        self.assertEqual(count, 2)
        self.assertEqual(
            [(l.store.chain, float(l.distance_miles)) for l in self.listing.grocery_cards],
            sorted([(l.store.chain, float(l.distance_miles)) for l in self.listing.grocery_cards],
                   key=lambda p: p[1]))
        self.assertEqual(self.listing.grocery_cards.first().store.chain, 'Kroger')

    def test_only_the_nearest_branch_of_a_chain_is_kept(self):
        # Three Walmarts must not fill the card.
        count, _ = self._sync([
            self._place('far', 'Walmart Supercenter', 33.10, -97.40),
            self._place('near', 'Walmart Neighborhood Market', 32.9350, -97.2290),
            self._place('mid', 'Walmart Supercenter', 33.00, -97.30),
        ])
        self.assertEqual(count, 1)
        self.assertEqual(self.listing.grocery_cards.first().store.place_id, 'near')

    def test_chain_count_is_capped(self):
        places = [self._place(f'p{i}', chain, 32.93 + i / 100, -97.22)
                  for i, chain in enumerate(['Kroger', 'Costco Wholesale', 'Target', 'Aldi',
                                             'Tom Thumb', 'Whole Foods Market', 'Publix'])]
        count, _ = self._sync(places, limit=3)
        self.assertEqual(count, 3)

    def test_a_failed_lookup_leaves_stored_stores_alone(self):
        self._sync([self._place('p1', 'Kroger', 32.94, -97.23)])
        cache.clear()

        count, _ = self._sync([], status=500, force=True)

        self.assertIsNone(count)
        self.assertEqual(self.listing.nearby_groceries.count(), 1)

    def test_a_store_that_closes_is_unlinked(self):
        self._sync([self._place('p1', 'Kroger', 32.94, -97.23),
                    self._place('p2', 'Aldi', 32.95, -97.24)])
        cache.clear()

        count, _ = self._sync([self._place('p1', 'Kroger', 32.94, -97.23)], force=True)

        self.assertEqual(count, 1)
        self.assertEqual([l.store.chain for l in self.listing.grocery_cards], ['Kroger'])

    def test_fresh_listings_are_not_refetched_without_force(self):
        self._sync([self._place('p1', 'Kroger', 32.94, -97.23)])
        cache.clear()

        count, post = self._sync([self._place('p1', 'Kroger', 32.94, -97.23)])
        self.assertIsNone(count)
        post.assert_not_called()

    def test_nearby_listings_share_one_api_call(self):
        self._sync([self._place('p1', 'Kroger', 32.94, -97.23)])
        twin = Listing.objects.create(
            owner=self.owner, title='Same block', description='x', category='rentals',
            price=Decimal('1600'), city='Keller', status='active',
            latitude=Decimal('32.934610'), longitude=Decimal('-97.228870'))

        with override_settings(GOOGLE_PLACES_API_KEY='test-key'):
            with mock.patch('listings.services.groceries.requests.post') as post:
                groceries.sync_instance(twin)

        post.assert_not_called()
        self.assertEqual(twin.nearby_groceries.count(), 1)

    def test_no_api_key_means_no_call(self):
        with override_settings(GOOGLE_PLACES_API_KEY='', GOOGLE_GEOCODING_API_KEY='',
                               GOOGLE_MAPS_API_KEY=''):
            with mock.patch('listings.services.groceries.requests.post') as post:
                count = groceries.sync_instance(self.listing)

        post.assert_not_called()
        self.assertIsNone(count)

    def test_field_mask_requests_only_stored_fields(self):
        # Places (New) bills by requested fields — an over-broad mask silently
        # moves every call to a dearer SKU.
        _, post = self._sync([self._place('p1', 'Kroger', 32.94, -97.23)])
        mask = post.call_args.kwargs['headers']['X-Goog-FieldMask']
        self.assertNotIn('places.rating', mask)
        self.assertNotIn('*', mask)

    def test_detail_page_shows_grocery_rows(self):
        self._sync([self._place('p1', 'Kroger', 32.94, -97.23),
                    self._place('p2', 'Costco Wholesale', 32.98, -97.28)])

        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertContains(response, 'Grocery stores nearby')
        self.assertContains(response, 'Kroger')
        self.assertContains(response, 'Costco')

    def test_card_is_absent_when_nothing_is_stored(self):
        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertNotContains(response, 'Grocery stores nearby')
        self.assertNotContains(response, 'Neighborhood')


class DriveTimeTests(TestCase):
    """
    Covers the Routes matrix sync.

    The API is never called — `_sync` stands in for it. The behaviour most worth
    pinning is that results are matched by index, not by position.
    """

    def setUp(self):
        patcher = mock.patch('listings.services.geocoding.geocode_address', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = User.objects.create_user(username='driveowner', password='pw')
        self.downtown = Downtown.objects.create(
            name='Downtown Las Colinas', city='Irving', state='TX',
            latitude=Decimal('32.8626'), longitude=Decimal('-96.9433'))
        self.listing = Listing.objects.create(
            owner=self.owner, title='Rental', description='x', category='rentals',
            price=Decimal('1500'), city='Irving', state='TX', status='active',
            latitude=Decimal('32.9346'), longitude=Decimal('-97.2289'),
            nearest_downtown=self.downtown, downtown_distance_miles=Decimal('3.8'))

    def _store(self, place_id, chain, miles, lat=32.94, lng=-97.23):
        store = GroceryStore.objects.create(place_id=place_id, chain=chain, name=chain,
                                            latitude=lat, longitude=lng)
        return ListingGroceryStore.objects.create(
            listing=self.listing, store=store, distance_miles=Decimal(str(miles)))

    def _sync(self, elements, status=200, **kwargs):
        class _Resp:
            status_code = status

            def raise_for_status(self):
                if status >= 400:
                    raise requests.HTTPError(f'{status}')

            def json(self):
                return elements

        with override_settings(GOOGLE_ROUTES_API_KEY='test-key'):
            with mock.patch('listings.services.drivetime.requests.post',
                            return_value=_Resp()) as post:
                result = drivetime.sync_instance(self.listing, **kwargs)
        return result, post

    def test_downtown_and_groceries_share_one_api_call(self):
        """The whole point: one request, not one per destination."""
        self._store('p1', 'Kroger', 0.4)
        self._store('p2', 'Costco', 4.3)

        count, post = self._sync([
            {'originIndex': 0, 'destinationIndex': 0, 'condition': 'ROUTE_EXISTS', 'duration': '540s', 'distanceMeters': 8047},
            {'originIndex': 0, 'destinationIndex': 1, 'condition': 'ROUTE_EXISTS', 'duration': '180s', 'distanceMeters': 1127},
            {'originIndex': 0, 'destinationIndex': 2, 'condition': 'ROUTE_EXISTS', 'duration': '600s', 'distanceMeters': 9656},
        ])

        self.assertEqual(post.call_count, 1)
        self.assertEqual(count, 3)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.downtown_drive_minutes, 9)

    def test_results_are_matched_by_index_not_position(self):
        # The matrix response is a stream and arrives out of order. Zipping by
        # position here would silently give the downtown the Kroger's time.
        kroger = self._store('p1', 'Kroger', 0.4)
        costco = self._store('p2', 'Costco', 4.3)

        self._sync([
            {'originIndex': 0, 'destinationIndex': 2, 'condition': 'ROUTE_EXISTS', 'duration': '600s'},
            {'originIndex': 0, 'destinationIndex': 0, 'condition': 'ROUTE_EXISTS', 'duration': '540s'},
            {'originIndex': 0, 'destinationIndex': 1, 'condition': 'ROUTE_EXISTS', 'duration': '180s'},
        ])

        self.listing.refresh_from_db()
        kroger.refresh_from_db()
        costco.refresh_from_db()
        self.assertEqual(self.listing.downtown_drive_minutes, 9)   # slot 0
        self.assertEqual(kroger.drive_minutes, 3)                  # slot 1
        self.assertEqual(costco.drive_minutes, 10)                 # slot 2

    def test_road_distance_is_stored_and_preferred_over_straight_line(self):
        """
        The card must not mix measurements: showing a straight-line mileage
        beside a driving time reads as one number and is two.
        """
        kroger = self._store('p1', 'Kroger', 0.4)   # 0.4 straight-line

        self._sync([
            {'originIndex': 0, 'destinationIndex': 0, 'condition': 'ROUTE_EXISTS',
             'duration': '540s', 'distanceMeters': 8047},   # 5.0 road miles
            {'originIndex': 0, 'destinationIndex': 1, 'condition': 'ROUTE_EXISTS',
             'duration': '180s', 'distanceMeters': 1127},   # 0.7 road miles
        ])

        self.listing.refresh_from_db()
        kroger.refresh_from_db()
        # Straight-line values are preserved — they drive ranking and ordering.
        self.assertEqual(kroger.distance_miles, Decimal('0.4'))
        self.assertEqual(kroger.drive_miles, Decimal('0.7'))
        self.assertEqual(kroger.display_miles, Decimal('0.7'))
        self.assertEqual(self.listing.downtown_drive_miles, Decimal('5.0'))
        self.assertEqual(self.listing.downtown_display_miles, Decimal('5.0'))

    def test_display_falls_back_to_straight_line_without_a_route(self):
        kroger = self._store('p1', 'Kroger', 0.4)
        self._sync([{'originIndex': 0, 'destinationIndex': 1,
                     'condition': 'ROUTE_NOT_FOUND'}])
        kroger.refresh_from_db()
        self.assertIsNone(kroger.drive_miles)
        self.assertEqual(kroger.display_miles, Decimal('0.4'))

    def test_distance_is_requested_in_the_field_mask(self):
        self._store('p1', 'Kroger', 0.4)
        _, post = self._sync([])
        mask = post.call_args.kwargs['headers']['X-Goog-FieldMask']
        self.assertIn('distanceMeters', mask)

    def test_traffic_unaware_is_requested(self):
        # Traffic-aware is a dearer SKU and would be stale by render time.
        self._store('p1', 'Kroger', 0.4)
        _, post = self._sync([])
        self.assertEqual(post.call_args.kwargs['json']['routingPreference'], 'TRAFFIC_UNAWARE')
        self.assertEqual(post.call_args.kwargs['json']['travelMode'], 'DRIVE')

    def test_one_origin_many_destinations(self):
        self._store('p1', 'Kroger', 0.4)
        self._store('p2', 'Costco', 4.3)
        _, post = self._sync([])
        body = post.call_args.kwargs['json']
        self.assertEqual(len(body['origins']), 1)
        self.assertEqual(len(body['destinations']), 3)  # downtown + 2 stores

    def test_unroutable_destinations_are_skipped(self):
        kroger = self._store('p1', 'Kroger', 0.4)
        count, _ = self._sync([
            {'originIndex': 0, 'destinationIndex': 0, 'condition': 'ROUTE_NOT_FOUND'},
            {'originIndex': 0, 'destinationIndex': 1, 'condition': 'ROUTE_EXISTS', 'duration': '180s'},
        ])
        self.listing.refresh_from_db()
        kroger.refresh_from_db()
        self.assertEqual(count, 1)
        self.assertIsNone(self.listing.downtown_drive_minutes)
        self.assertEqual(kroger.drive_minutes, 3)

    def test_sub_minute_hops_round_to_one_minute(self):
        kroger = self._store('p1', 'Kroger', 0.1)
        self._sync([{'originIndex': 0, 'destinationIndex': 1,
                     'condition': 'ROUTE_EXISTS', 'duration': '25s'}])
        kroger.refresh_from_db()
        self.assertEqual(kroger.drive_minutes, 1)  # never "0 min"

    def test_a_failed_lookup_leaves_stored_times_alone(self):
        self._store('p1', 'Kroger', 0.4)
        self._sync([{'originIndex': 0, 'destinationIndex': 0,
                     'condition': 'ROUTE_EXISTS', 'duration': '540s'}])

        count, _ = self._sync([], status=500, force=True)

        self.assertIsNone(count)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.downtown_drive_minutes, 9)

    def test_listing_with_nothing_to_measure_makes_no_call(self):
        bare = Listing.objects.create(
            owner=self.owner, title='No proximity', description='x', category='rentals',
            price=Decimal('900'), city='Irving', status='active',
            latitude=Decimal('32.9'), longitude=Decimal('-97.2'))
        with override_settings(GOOGLE_ROUTES_API_KEY='test-key'):
            with mock.patch('listings.services.drivetime.requests.post') as post:
                self.assertIsNone(drivetime.sync_instance(bare))
        post.assert_not_called()

    def test_no_api_key_means_no_call(self):
        self._store('p1', 'Kroger', 0.4)
        with override_settings(GOOGLE_ROUTES_API_KEY='', GOOGLE_PLACES_API_KEY='',
                               GOOGLE_GEOCODING_API_KEY='', GOOGLE_MAPS_API_KEY=''):
            with mock.patch('listings.services.drivetime.requests.post') as post:
                self.assertIsNone(drivetime.sync_instance(self.listing))
        post.assert_not_called()

    def test_detail_page_shows_drive_times(self):
        self._store('p1', 'Kroger', 0.4)
        self._sync([
            {'originIndex': 0, 'destinationIndex': 0, 'condition': 'ROUTE_EXISTS', 'duration': '540s'},
            {'originIndex': 0, 'destinationIndex': 1, 'condition': 'ROUTE_EXISTS', 'duration': '180s'},
        ])

        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertContains(response, '9 min drive')
        self.assertContains(response, '3 min')
        self.assertContains(response, 'Driving distance and time in typical traffic')
        self.assertNotContains(response, 'Straight-line distance')

    def test_footnote_omits_drive_wording_when_absent(self):
        self._store('p1', 'Kroger', 0.4)
        response = Client().get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertNotContains(response, 'Driving distance and time')
        self.assertContains(response, 'Straight-line distance')


class TemplateRenderHygieneTests(TestCase):
    """
    Guards against template syntax leaking into rendered pages.

    Motivated by a real escape: a multi-line `{# ... #}` comment in base.html.
    That form is single-line only, so Django never treated it as a comment and
    the text rendered on every page — the browser hoists stray text out of
    <head> into the visible body. Assertions on specific tags all passed while
    the site displayed the comment, so this checks for absence, not presence.
    """

    # Any of these surviving into output means a tag or comment did not parse.
    LEAK_MARKERS = ('{#', '#}', '{%', '%}', '{{', '}}')

    def setUp(self):
        patcher = mock.patch('listings.services.geocoding.geocode_address', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.owner = User.objects.create_user(username='hygiene', password='pw')
        self.listing = Listing.objects.create(
            owner=self.owner, title='Rental', description='x', category='rentals',
            price=Decimal('1200'), city='Irving', state='TX', status='active')

    def _pages(self):
        return [
            reverse('home'),
            reverse('listing_list'),
            reverse('listing_detail', args=[self.listing.pk]),
        ]

    def test_no_template_syntax_leaks_into_any_page(self):
        for path in self._pages():
            body = Client().get(path).content.decode()
            for marker in self.LEAK_MARKERS:
                self.assertNotIn(
                    marker, body,
                    f'{path} leaked template syntax {marker!r} into the response')

    def test_head_contains_no_stray_text(self):
        """
        Text directly inside <head> is the symptom users actually see, because
        browsers move it into the body. Only the <title> and inline CSS/JS are
        legitimate.
        """
        body = Client().get(reverse('home')).content.decode()
        head = body[body.find('<head>'):body.find('</head>')]

        # Drop the elements whose text content is meant to be there.
        for tag in ('title', 'style', 'script'):
            head = re.sub(rf'<{tag}\b.*?</{tag}>', '', head, flags=re.S)

        stray = re.sub(r'<[^>]+>', '', head).strip()
        self.assertEqual(stray, '', f'stray text in <head>: {stray[:200]!r}')

    def test_title_and_description_are_within_search_limits(self):
        body = Client().get(reverse('home')).content.decode()
        title = re.search(r'<title>(.*?)</title>', body, re.S).group(1).strip()
        desc = re.search(r'<meta name="description" content="(.*?)">', body, re.S).group(1).strip()

        self.assertIn('Dallas', title)
        # Google truncates past roughly these lengths.
        self.assertLessEqual(len(title), 60, f'title too long: {title!r}')
        self.assertLessEqual(len(desc), 160, f'description too long: {desc!r}')

    def test_favicon_is_served_from_the_site_root(self):
        # Crawlers probe /favicon.ico directly and ignore the <link> tags.
        response = Client().get('/favicon.ico')
        self.assertIn(response.status_code, (301, 302))
        self.assertIn('favicon', response.headers['Location'])


def _gtfs_zip(*, calendar=None, calendar_dates=None, routes=None,
              stops=None, trips=None, stop_times=None, feed_info=True):
    """
    Build a GTFS zip in memory.

    A real zip rather than a mocked parser: the parser's whole job is tolerating
    the shapes agencies actually publish, so a test that stubbed it out would
    pin nothing worth pinning.
    """
    files = {
        'agency.txt': 'agency_id,agency_name\n1,TEST TRANSIT\n',
        'routes.txt': routes if routes is not None else '',
        'stops.txt': stops if stops is not None else '',
        'trips.txt': trips if trips is not None else '',
        'stop_times.txt': stop_times if stop_times is not None else '',
    }
    if calendar is not None:
        files['calendar.txt'] = calendar
    if calendar_dates is not None:
        files['calendar_dates.txt'] = calendar_dates
    if feed_info:
        files['feed_info.txt'] = ('feed_publisher_name,feed_lang,feed_version\n'
                                  'TEST,en,v1\n')

    buf = io.BytesIO()
    import zipfile
    with zipfile.ZipFile(buf, 'w') as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def _stop_times(pairs):
    """`pairs` is [(trip_id, stop_id, n_calls)] → a stop_times.txt body."""
    rows = ['trip_id,arrival_time,departure_time,stop_id,stop_sequence']
    seq = 0
    for trip_id, stop_id, n in pairs:
        for _ in range(n):
            seq += 1
            rows.append(f'{trip_id},08:00:00,08:00:00,{stop_id},{seq}')
    return '\n'.join(rows) + '\n'


class GtfsParsingTests(TestCase):
    """
    Covers services.gtfs — the shapes real agency feeds actually ship in.

    Nothing here downloads anything: each test builds the zip it needs.
    """

    ROUTES = (
        'route_id,route_short_name,route_long_name,route_type,route_color,route_text_color\n'
        'R1,RED,RED LINE,0,FD3E3E,FFFFFF\n'          # light rail
        'B1,101,MAIN STREET,3,,\n'                   # frequent bus
        'B2,102,QUIET LANE,3,,\n'                    # infrequent bus
        'F1,900,FERRY,4,,\n'                         # unmappable route_type
    )
    STOPS = (
        'stop_id,stop_name,stop_lat,stop_lon\n'
        'S1,12TH STREET STATION,32.800000,-96.800000\n'
        'S2,MAIN @ 1ST,32.810000,-96.810000\n'
        'S3,QUIET @ 2ND,32.820000,-96.820000\n'
        'S4,EAST TEX YARD LIMIT,32.830000,-96.830000\n'
        'S5,FERRY DOCK,32.840000,-96.840000\n'
    )
    TRIPS = ('route_id,service_id,trip_id\n'
             'R1,WK,t_rail\nB1,WK,t_busy\nB2,WK,t_quiet\nF1,WK,t_ferry\n')
    # 80 calls clears FREQUENT_TRIPS_PER_WEEKDAY (60); 10 does not.
    TIMES = _stop_times([('t_rail', 'S1', 12), ('t_rail', 'S4', 12),
                         ('t_busy', 'S2', 80), ('t_quiet', 'S3', 10),
                         ('t_ferry', 'S5', 40)])
    CALENDAR = ('service_id,monday,tuesday,wednesday,thursday,friday,'
                'saturday,sunday,start_date,end_date\n'
                'WK,1,1,1,1,1,0,0,20260101,20261231\n')

    def _parse(self, **kwargs):
        kwargs.setdefault('routes', self.ROUTES)
        kwargs.setdefault('stops', self.STOPS)
        kwargs.setdefault('trips', self.TRIPS)
        kwargs.setdefault('stop_times', self.TIMES)
        kwargs.setdefault('calendar', self.CALENDAR)
        return gtfs.parse_feed(_gtfs_zip(**kwargs))

    def test_keeps_every_served_stop_and_flags_the_frequent_ones(self):
        """
        Frequency labels a stop, it does not exclude one.

        The card gives rail and bus separate sections, so a thin bus stop no
        longer displaces a rail station and there is no reason to hide it.
        Valley Ranch forced this: its only service is two Irving circulators at
        ~32 trips a day, so the listing showed no bus at all rather than
        "every ~25 min".
        """
        feed = self._parse()
        by_name = {s.name: s for s in feed.stations}

        self.assertIn('12th Street Station', by_name)  # rail, kept regardless
        self.assertIn('Main @ 1st', by_name)           # 80 trips
        self.assertIn('Quiet @ 2nd', by_name)          # 10 trips — kept, flagged
        # A yard limit is timed through but nobody boards there.
        self.assertNotIn('East TEX Yard Limit', by_name)
        self.assertNotIn('Ferry Dock', by_name)        # route_type 4 is unmapped

        self.assertGreaterEqual(by_name['Main @ 1st'].trips_per_weekday,
                                gtfs.FREQUENT_TRIPS_PER_WEEKDAY)
        self.assertLess(by_name['Quiet @ 2nd'].trips_per_weekday,
                        gtfs.FREQUENT_TRIPS_PER_WEEKDAY)

    def test_drops_a_stop_with_no_weekday_service(self):
        """A stop nothing calls at on a weekday is not somewhere you can go."""
        feed = self._parse(
            calendar='service_id,monday,tuesday,wednesday,thursday,friday,'
                     'saturday,sunday,start_date,end_date\n'
                     'WK,0,0,0,0,0,1,0,20260101,20261231\n')  # Saturday only

        self.assertEqual([s.name for s in feed.stations], ['12th Street Station'])

    def test_directional_suffixes_are_stripped_from_stop_names(self):
        """
        6,460 of DART's 6,976 stops end in a "- S - FS" operator code. It says
        which pole to service and title-cases into the broken-looking "- S - Fs".
        """
        stops = ('stop_id,stop_name,stop_lat,stop_lon\n'
                 'S2,LUNA @ VALLEY VIEW - S - FS,32.81,-96.81\n')
        feed = gtfs.parse_feed(_gtfs_zip(
            routes=self.ROUTES, stops=stops,
            trips='route_id,service_id,trip_id\nB1,WK,t_busy\n',
            stop_times=_stop_times([('t_busy', 'S2', 80)]),
            calendar=self.CALENDAR))

        self.assertEqual([s.name for s in feed.stations], ['Luna @ Valley View'])

    def test_station_carries_mode_and_routes(self):
        feed = self._parse()
        station = next(s for s in feed.stations if s.name == '12th Street Station')

        self.assertEqual(station.mode, 'light_rail')
        self.assertTrue(station.is_rail)
        self.assertEqual(station.route_ids, ['R1'])

        bus = next(s for s in feed.stations if s.name == 'Main @ 1st')
        self.assertFalse(bus.is_rail)

    def test_route_colours_and_frequency(self):
        feed = self._parse()
        red = next(r for r in feed.routes if r.source_id == 'R1')

        self.assertEqual(red.color, 'FD3E3E')
        self.assertEqual(red.mode, 'light_rail')

        busy = next(r for r in feed.routes if r.source_id == 'B1')
        self.assertEqual(busy.trips_per_weekday, 80)
        self.assertTrue(busy.is_frequent)

        thin = next(r for r in feed.routes if r.source_id == 'B2')
        self.assertEqual(thin.trips_per_weekday, 10)
        self.assertFalse(thin.is_frequent)
        # F1 is a ferry: no stop of its own survives, so the route goes too.
        self.assertNotIn('F1', {r.source_id for r in feed.routes})

    def test_calendar_dates_only_feed_is_counted(self):
        """
        CapMetro ships no calendar.txt at all — service is entirely exceptions.

        Reading only calendar.txt scored every one of its stops at zero trips,
        which silently dropped every frequent bus stop in Austin.
        """
        # 20260826 is a Wednesday.
        feed = self._parse(calendar=None,
                           calendar_dates='service_id,date,exception_type\n'
                                          'WK,20260826,1\n')
        by_name = {s.name: s for s in feed.stations}

        self.assertEqual(by_name['Main @ 1st'].trips_per_weekday, 80)
        self.assertEqual(by_name['Quiet @ 2nd'].trips_per_weekday, 10)

    def test_holiday_weekend_service_does_not_inflate_a_weekday(self):
        """
        DART adds its *Sunday* services on Labor Day, a Monday.

        Folded in naively, Monday gets a weekday timetable plus a full Sunday
        one; because the count takes the busiest weekday, that fabricated day
        wins and more than doubles the stops clearing the threshold.
        """
        calendar = self.CALENDAR + 'SU,0,0,0,0,0,0,1,20260101,20261231\n'
        trips = self.TRIPS + 'B2,SU,t_quiet_sun\n'
        # On its own the Sunday trip is well under the threshold; added to
        # Monday's weekday total it would carry S3 over it.
        times = self.TIMES + _stop_times([('t_quiet_sun', 'S3', 55)])
        feed = gtfs.parse_feed(_gtfs_zip(
            routes=self.ROUTES, stops=self.STOPS, trips=trips,
            stop_times=times, calendar=calendar,
            # 20260907 is Labor Day, a Monday.
            calendar_dates='service_id,date,exception_type\nSU,20260907,1\n'))

        by_name = {s.name: s for s in feed.stations}
        # Weekday service only — not weekday plus a Sunday timetable on top.
        self.assertEqual(by_name['Quiet @ 2nd'].trips_per_weekday, 10)
        self.assertLess(by_name['Quiet @ 2nd'].trips_per_weekday,
                        gtfs.FREQUENT_TRIPS_PER_WEEKDAY)

    def test_parent_station_platforms_collapse(self):
        """A four-platform station is one row, not four."""
        stops = ('stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n'
                 'P0,UNION STATION,32.80,-96.80,1,\n'
                 'P1,UNION STATION PLATFORM 1,32.80,-96.80,0,P0\n'
                 'P2,UNION STATION PLATFORM 2,32.80,-96.80,0,P0\n')
        times = _stop_times([('t_rail', 'P0', 6), ('t_rail', 'P1', 6),
                             ('t_rail', 'P2', 6)])
        feed = gtfs.parse_feed(_gtfs_zip(
            routes=self.ROUTES, stops=stops,
            trips='route_id,service_id,trip_id\nR1,WK,t_rail\n',
            stop_times=times, calendar=self.CALENDAR))

        self.assertEqual([s.name for s in feed.stations], ['Union Station'])

    def test_shouted_names_are_title_cased(self):
        self.assertEqual(gtfs._title('12TH STREET STATION'), '12th Street Station')
        self.assertEqual(gtfs._title('MCKINNEY AVENUE TROLLEY'), 'McKinney Avenue Trolley')
        self.assertEqual(gtfs._title('SMU/MOCKINGBIRD STATION'), 'SMU/Mockingbird Station')
        # Already mixed case — the agency knew what it meant.
        self.assertEqual(gtfs._title('CityLine/Bush'), 'CityLine/Bush')

    def test_unreadable_payload_returns_none(self):
        """None, not an exception and not an empty feed — see load_feed."""
        self.assertIsNone(gtfs.parse_feed(b'not a zip'))


class TransitProximityTests(TestCase):
    """Covers services.transit and the Commute Score built on top of it."""

    def setUp(self):
        patcher = mock.patch('listings.services.geocoding.geocode_address',
                             return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.agency = TransitAgency.objects.create(
            slug='test', name='TEST', gtfs_url='https://example.com/gtfs.zip')
        self.red = TransitRoute.objects.create(
            agency=self.agency, source_id='R', short_name='RED',
            mode='light_rail', color='FD3E3E', trips_per_weekday=200,
            is_frequent=True)
        self.tre = TransitRoute.objects.create(
            agency=self.agency, source_id='T', short_name='TRE',
            mode='commuter_rail', color='112458', trips_per_weekday=40)

        self.owner = User.objects.create_user(username='transitowner', password='pw')
        self.listing = Listing.objects.create(
            owner=self.owner, title='Transit Rental', category='rentals',
            price=Decimal('1500'), city='Dallas', state='TX', status='active',
            latitude=Decimal('32.800000'), longitude=Decimal('-96.800000'))

    def _station(self, name, lat, lng, *, mode='light_rail', routes=(), rail=True):
        station = TransitStation.objects.create(
            agency=self.agency, source_id=name, name=name,
            latitude=Decimal(str(lat)), longitude=Decimal(str(lng)),
            mode=mode, is_rail=rail, trips_per_weekday=120)
        for route in routes:
            StationRoute.objects.create(station=station, route=route)
        return station

    def test_nearest_rail_wins_over_a_higher_ranked_mode_further_away(self):
        """
        Distance decides between two rail stations; mode must not.

        Ranking by mode first put a commuter-rail station 3.9 miles away ahead
        of the light-rail station across the street, because commuter rail
        outranks light rail. A listing on top of SMU/Mockingbird scored 47.
        """
        near = self._station('Near Light Rail', 32.8005, -96.8005,
                             mode='light_rail', routes=[self.red])
        self._station('Far Commuter Rail', 32.8600, -96.8600,
                      mode='commuter_rail', routes=[self.tre])

        matches = transit.nearest_stations(Decimal('32.800000'), Decimal('-96.800000'))

        self.assertEqual(matches[0][0], near)
        self.assertLess(matches[0][1], 0.1)

    def test_rail_and_surface_have_independent_limits(self):
        """
        The card shows rail and bus in separate sections, so they do not compete
        for slots. An earlier version spent one budget of three with a single
        slot held for surface, which capped a listing at one bus stop however
        many distinct routes it had.
        """
        for i in range(5):
            self._station(f'Rail {i}', 32.80 + i / 1000, -96.80, routes=[self.red])
        buses = []
        for i in range(4):
            route = TransitRoute.objects.create(
                agency=self.agency, source_id=f'B{i}', short_name=str(60 + i),
                mode='bus', trips_per_weekday=90, is_frequent=True)
            buses.append(self._station(f'Bus {i}', 32.8008 + i / 1000, -96.8000,
                                       mode='bus', rail=False, routes=[route]))

        matches = transit.nearest_stations(Decimal('32.800000'), Decimal('-96.800000'))
        rail = [st for st, _ in matches if st.is_rail]
        surface = [st for st, _ in matches if not st.is_rail]

        self.assertEqual(len(rail), transit.DEFAULT_RAIL_LIMIT)
        self.assertEqual(len(surface), transit.DEFAULT_SURFACE_LIMIT)
        # Rail still leads the list.
        self.assertTrue(matches[0][0].is_rail)

    def test_a_stop_adding_no_new_route_is_dropped(self):
        """
        Bus stops are directional and come in pairs, and feeds name the two
        poles from opposite streets, so they do not look like duplicates.
        Valley Ranch showed "Luna @ Valley View" and "Valley View @ Luna" —
        both route 227 — as two of its three bus rows.
        """
        route = TransitRoute.objects.create(
            agency=self.agency, source_id='B7', short_name='227',
            mode='bus', trips_per_weekday=90, is_frequent=True)
        near = self._station('Luna @ Valley View', 32.8008, -96.8000,
                             mode='bus', rail=False, routes=[route])
        self._station('Valley View @ Luna', 32.8009, -96.8000,
                      mode='bus', rail=False, routes=[route])

        surface = [st for st, _ in
                   transit.nearest_stations(Decimal('32.800000'), Decimal('-96.800000'))
                   if not st.is_rail]

        self.assertEqual(surface, [near])

    def test_a_match_older_than_the_last_import_is_stale(self):
        """
        Stations only move when a feed is re-imported, so a match from before
        the newest import is out of date however recent it is.

        Without this the symptom is silent: `fetch_transit` reports "0 candidate
        rows", exits successfully, and the card keeps showing the old set. It
        cost two rounds of "the bus stops still aren't there".
        """
        cache.clear()
        self._station('Rail', 32.8005, -96.8005, routes=[self.red])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()
        self.assertFalse(transit.is_stale(self.listing))

        # A later import moves the station table under the existing match.
        TransitAgency.objects.update(last_imported=timezone.now())
        cache.clear()

        self.assertTrue(transit.is_stale(self.listing))

    def test_an_agency_never_imported_does_not_make_everything_stale(self):
        """A null last_imported must not read as 'imported at the epoch'."""
        cache.clear()
        self._station('Rail', 32.8005, -96.8005, routes=[self.red])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()

        TransitAgency.objects.update(last_imported=None)
        cache.clear()

        self.assertIsNone(transit.latest_import_at())
        self.assertFalse(transit.is_stale(self.listing))

    def test_score_is_none_until_the_listing_has_been_matched(self):
        """
        Unmatched is 'we do not know', not zero.

        A hard zero on the card would read as a claim we cannot support.
        """
        self.assertIsNone(commute_score.score_listing(self.listing))

        self.listing.latitude = None
        self.assertIsNone(commute_score.score_listing(self.listing))

    def test_score_rewards_rail_proximity_and_line_count(self):
        self._station('Interchange', 32.8005, -96.8005, routes=[self.red, self.tre])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()
        self.listing.downtown_drive_minutes = 10

        result = commute_score.score_listing(self.listing)

        # Rail at the door takes the full access allocation, undiscounted.
        self.assertEqual(result.components['transit_access'],
                         commute_score.ACCESS_POINTS)
        self.assertEqual(result.components['network_reach'],
                         commute_score.REACH_POINTS[2])
        self.assertEqual(result.components['downtown_drive'],
                         commute_score.DOWNTOWN_POINTS)
        self.assertEqual(result.score, 94)
        self.assertEqual(result.label, 'Exceptional Transit')

    def test_score_is_zero_but_present_where_nothing_is_in_range(self):
        """A matched listing with no transit scores zero — that is a finding."""
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()

        result = commute_score.score_listing(self.listing)

        self.assertEqual(result.score, 0)
        self.assertEqual(result.label, 'Car-Dependent')

    def test_two_stations_on_one_line_count_as_one_line(self):
        """Reach counts lines, not stations — a corridor is not an interchange."""
        self._station('Stop A', 32.8005, -96.8005, routes=[self.red])
        self._station('Stop B', 32.8105, -96.8105, routes=[self.red])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()

        result = commute_score.score_listing(self.listing)

        self.assertEqual(result.components['network_reach'],
                         commute_score.REACH_POINTS[1])

    def test_a_bus_only_address_is_not_capped_below_the_rail_bands(self):
        """
        An earlier cut scored rail and bus as separate components and counted
        only rail lines toward reach, so 65 of the 100 points were unreachable
        without rail. A bus-only address was capped at 35 however good its
        service — a corner with four frequent routes and a ten-minute drive
        downtown was permanently "Some Transit".
        """
        routes = [TransitRoute.objects.create(
            agency=self.agency, source_id=f'B{i}', short_name=str(50 + i),
            mode='bus', trips_per_weekday=90, is_frequent=True) for i in range(4)]
        self._station('Busy Corner', 32.8010, -96.8000,
                      mode='bus', rail=False, routes=routes)
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()
        self.listing.downtown_drive_minutes = 10

        result = commute_score.score_listing(self.listing)

        # A bus stop earns its mode's share of the access allocation, not all
        # of it, and four frequent routes count as two line-equivalents.
        self.assertEqual(result.components['transit_access'],
                         round(commute_score.ACCESS_POINTS
                               * commute_score.MODE_ACCESS_FACTOR['bus'], 1))
        self.assertEqual(result.components['network_reach'],
                         commute_score.REACH_POINTS[2])
        self.assertEqual(result.label, 'Excellent Transit')
        # Still short of what the same address would score with rail.
        self.assertLess(result.score, 100)

    def test_no_transit_at_all_cannot_claim_a_transit_band(self):
        """
        The downtown drive is the one component a listing earns with no transit
        whatsoever, because it measures a car commute. Its ceiling is therefore
        the ceiling for an address with nothing in range, and it must stay below
        the "Some Transit" floor or that address claims a stop it does not have.
        """
        some_transit_floor = dict((label, floor) for floor, label
                                  in commute_score.SCORE_BANDS)['Some Transit']
        self.assertLess(commute_score.DOWNTOWN_POINTS, some_transit_floor)

        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()
        self.listing.downtown_drive_minutes = 1  # right next to downtown

        result = commute_score.score_listing(self.listing)

        self.assertEqual(result.components['transit_access'], 0.0)
        self.assertEqual(result.label, 'Car-Dependent')

    def test_assign_instance_clears_a_score_it_can_no_longer_support(self):
        self.listing.commute_score = 88
        self.listing.commute_score_label = 'Excellent Transit'
        self.listing.latitude = None

        self.assertIsNone(commute_score.assign_instance(self.listing))
        self.assertIsNone(self.listing.commute_score)
        self.assertEqual(self.listing.commute_score_label, '')

    def test_badge_text_colour_is_derived_not_taken_from_the_feed(self):
        """
        DART publishes the Silver Line as C0C0C0 with FFFFFF text — white on
        light grey. The feed does not get to ship us an illegible badge.
        """
        silver = TransitRoute.objects.create(
            agency=self.agency, source_id='S', short_name='SILVER',
            mode='commuter_rail', color='C0C0C0', text_color='FFFFFF')

        self.assertEqual(silver.badge_color, '#C0C0C0')
        self.assertEqual(silver.badge_text_color, '#111827')
        self.assertEqual(self.tre.badge_text_color, '#ffffff')

    def test_route_with_no_colour_falls_back_to_its_mode(self):
        plain = TransitRoute.objects.create(
            agency=self.agency, source_id='P', short_name='55', mode='bus')

        self.assertEqual(plain.badge_color, MODE_BADGE_COLORS['bus'])

    def test_walk_minutes_only_for_walkable_distances(self):
        station = self._station('Walkable', 32.8005, -96.8005, routes=[self.red])
        link = ListingTransitStation.objects.create(
            listing=self.listing, station=station, distance_miles=Decimal('0.4'))
        self.assertEqual(link.walk_minutes, 8)

        link.distance_miles = Decimal('2.5')
        self.assertIsNone(link.walk_minutes)

    def test_drive_time_matrix_includes_stations(self):
        """
        Stations ride along in the downtown/grocery matrix rather than taking a
        call of their own — Routes bills per element, so extra destinations on
        an existing request are far cheaper than a second request.
        """
        station = self._station('Rail', 32.8005, -96.8005, routes=[self.red])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()

        with mock.patch('listings.services.drivetime.fetch_drive_matrix',
                        return_value={0: {'minutes': 7, 'miles': 2.1}}) as matrix:
            drivetime.sync_instance(self.listing, force=True)

        _, targets = matrix.call_args[0]
        self.assertEqual(len(targets), 1)  # one station, no downtown or grocery
        link = self.listing.nearby_transit.get(station=station)
        self.assertEqual(link.drive_minutes, 7)

    def test_detail_page_shows_the_commute_card_and_not_transit_score(self):
        self._station('Deep Ellum Station', 32.8005, -96.8005,
                      routes=[self.red, self.tre])
        bus_route = TransitRoute.objects.create(
            agency=self.agency, source_id='B5', short_name='227', mode='bus')
        self._station('Luna @ Valley View', 32.8008, -96.8000,
                      mode='bus', rail=False, routes=[bus_route])
        transit.sync_instance(self.listing)
        self.listing.refresh_from_db()
        commute_score.assign_instance(self.listing)
        self.listing.save()
        # Populated but deliberately not rendered — see Listing.walk_score_rows.
        Listing.objects.filter(pk=self.listing.pk).update(
            walk_score=91, walk_score_description="Walker's Paradise",
            # A description no band name could collide with — 'Good Transit'
            # is itself a Commute Score band, so it proves nothing here.
            transit_score=62, transit_description='WALKSCORE-TRANSIT-MARKER')

        html = self.client.get(reverse('listing_detail',
                                       args=[self.listing.pk])).content.decode()

        self.assertIn('Commute Score', html)
        self.assertIn(self.listing.commute_score_label, html)
        # Rail and bus are shown as separate sections.
        self.assertIn('Rail stations', html)
        self.assertIn('Bus stops', html)
        self.assertIn('Deep Ellum Station', html)
        self.assertIn('#FD3E3E', html)          # the Red Line badge
        self.assertIn('Luna @ Valley View', html)
        self.assertLess(html.index('Rail stations'), html.index('Bus stops'))
        # The Walk Score card is untouched; only its transit row is gone.
        self.assertIn('Walk Score', html)
        self.assertIn('Walker&#x27;s Paradise', html)  # escaped by the template
        self.assertNotIn('Transit Score', html)
        self.assertNotIn('WALKSCORE-TRANSIT-MARKER', html)


class SearchIncludesCommunitiesTests(TestCase):
    """
    The default /listings/ view must show community inventory.

    `category` is blank unless a tab is chosen, and blank was being compared
    against 'rentals' as a mismatch — so the page a renter lands on after
    signing in showed standalone listings only, and communities appeared only
    once a category landed in the URL.
    """

    def setUp(self):
        self.community = Community.objects.create(
            name='Maple Court', description='', city='Dallas',
            community_type='apartment_complex', status='active')

    def test_a_bare_search_includes_communities(self):
        response = self.client.get('/listings/')

        self.assertEqual(list(response.context['communities']), [self.community])

    def test_the_rent_tab_includes_communities(self):
        response = self.client.get('/listings/?category=rentals')

        self.assertEqual(list(response.context['communities']), [self.community])

    def test_the_buy_tab_excludes_communities(self):
        response = self.client.get('/listings/?category=properties')

        self.assertEqual(list(response.context['communities']), [])

    def test_a_signed_in_renter_still_sees_them(self):
        renter = User.objects.create_user('renter', 'r@example.com', 'pw')
        self.client.force_login(renter)

        response = self.client.get('/listings/')

        self.assertEqual(list(response.context['communities']), [self.community])


class SignInReturnsYouWhereYouWereTests(TestCase):
    """Signing in from the home page landed you on /listings/ instead."""

    def test_the_nav_sign_in_link_carries_the_current_page(self):
        response = self.client.get('/')

        self.assertContains(response, '/accounts/login/?next=/')

    def test_signing_in_from_home_returns_to_home(self):
        user = User.objects.create_user('renter', 'r@example.com', 'pw')

        response = self.client.post('/accounts/login/', {
            'username': 'renter', 'password': 'pw', 'next': '/',
        })

        # Login is two-legged; the destination has to outlive the OTP screen.
        self.assertRedirects(response, '/accounts/login/confirm/',
                             fetch_redirect_response=False)
        self.assertEqual(self.client.session['pw_otp_next'], '/')


class CommunityMapMarkerTests(TestCase):
    """
    Community cards must carry the attributes the map reads.

    `_placeMarkers` selects `.listing-card[data-city]`, so a community card
    without those data-* attributes was silently skipped — the property showed
    in the list and vanished on the map.
    """

    def setUp(self):
        self.community = Community.objects.create(
            name='Maple Court', description='', city='Dallas',
            address_line='4521 Maple Ave', community_type='apartment_complex',
            status='active', latitude='32.811871', longitude='-96.823574')
        floor_plan = FloorPlan.objects.create(
            community=self.community, name='A1', bedrooms=1, bathrooms=1)
        Unit.objects.create(floor_plan=floor_plan, unit_number='101',
                            price=1450, status='available')

    def test_the_card_carries_the_coordinates_the_map_needs(self):
        response = self.client.get('/listings/')
        html = response.content.decode()

        self.assertIn('data-city="Dallas"', html)
        self.assertIn('data-lat="32.811871"', html)
        self.assertIn('data-lng="-96.823574"', html)
        self.assertIn('data-title="Maple Court"', html)
        self.assertIn('data-price="1450', html)

    def test_the_card_is_still_tagged_as_a_community(self):
        """The pin builds its link from data-kind; listing pks are a different space."""
        response = self.client.get('/listings/')

        self.assertContains(response, 'data-kind="community"')


class CommunityProximityTests(TestCase):
    """
    A community carries the same proximity data as a listing.

    The services were always written against a bare instance — they only ever
    read lat/lng and write named fields — so this closes the gap by giving
    Community the columns rather than by forking the pipeline.
    """

    def setUp(self):
        self.community = Community.objects.create(
            name='Maple Court', description='', city='Dallas',
            address_line='4521 Maple Ave', state='TX',
            community_type='apartment_complex', status='active',
            latitude='32.811871', longitude='-96.823574')

    def test_walk_scores_render_on_the_community_page(self):
        self.community.walk_score = 54
        self.community.walk_score_description = 'Somewhat Walkable'
        self.community.bike_score = 44
        self.community.bike_description = 'Somewhat Bikeable'
        self.community.save()

        response = self.client.get(f'/communities/{self.community.pk}/')

        self.assertContains(response, 'Getting Around')
        self.assertContains(response, 'Somewhat Walkable')
        self.assertContains(response, 'Somewhat Bikeable')

    def test_commute_score_and_rail_stations_render(self):
        agency = TransitAgency.objects.create(slug='dart', name='DART', gtfs_url='https://example.com/g.zip')
        station = TransitStation.objects.create(
            agency=agency, source_id='belt-line', name='Belt Line Station',
            latitude='32.90', longitude='-96.95', is_rail=True)
        CommunityTransitStation.objects.create(
            community=self.community, station=station,
            distance_miles='3.5', drive_minutes=9)
        self.community.commute_score = 73
        self.community.commute_score_label = 'Excellent Transit'
        self.community.save()

        response = self.client.get(f'/communities/{self.community.pk}/')

        self.assertContains(response, 'Commute')
        self.assertContains(response, 'Excellent Transit')
        self.assertContains(response, 'Belt Line Station')
        self.assertContains(response, 'DART')

    def test_downtown_and_groceries_render(self):
        downtown = Downtown.objects.create(
            name='Downtown Dallas', city='Dallas', state='TX',
            latitude='32.7800', longitude='-96.7970')
        self.community.nearest_downtown = downtown
        self.community.downtown_distance_miles = '5.5'
        self.community.downtown_drive_minutes = 11
        self.community.save()
        store = GroceryStore.objects.create(
            place_id='p1', name='Kroger', chain='Kroger',
            latitude='32.81', longitude='-96.82')
        CommunityGroceryStore.objects.create(
            community=self.community, store=store,
            distance_miles='0.9', drive_minutes=3)

        response = self.client.get(f'/communities/{self.community.pk}/')

        self.assertContains(response, 'Neighborhood')
        self.assertContains(response, 'Downtown Dallas')
        self.assertContains(response, 'Kroger')

    def test_a_community_with_no_proximity_data_renders_nothing_extra(self):
        """Empty cards must not appear — the page has to survive a fresh import."""
        response = self.client.get(f'/communities/{self.community.pk}/')

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Getting Around')
        self.assertNotContains(response, 'Neighborhood')

    def test_the_downtown_service_works_on_a_community_unchanged(self):
        from listings.services.downtowns import assign_instance

        Downtown.objects.create(name='Downtown Dallas', city='Dallas', state='TX',
                                latitude='32.7800', longitude='-96.7970')

        self.assertTrue(assign_instance(self.community))
        self.assertEqual(self.community.nearest_downtown.name, 'Downtown Dallas')
        self.assertIsNotNone(self.community.downtown_distance_miles)

    def test_the_commute_score_service_works_on_a_community_unchanged(self):
        from listings.services.commute_score import assign_instance

        agency = TransitAgency.objects.create(slug='dart', name='DART', gtfs_url='https://example.com/g.zip')
        station = TransitStation.objects.create(
            agency=agency, source_id='s1', name='Belt Line Station',
            latitude='32.812', longitude='-96.824', is_rail=True)
        CommunityTransitStation.objects.create(
            community=self.community, station=station, distance_miles='0.4')
        # A score is only defined once stations have actually been matched —
        # see commute_score.score_listing.
        self.community.transit_updated = timezone.now()

        score = assign_instance(self.community)

        self.assertIsNotNone(score)
        self.assertTrue(self.community.commute_score_label)


class GuidedInventoryConsistencyTests(TestCase):
    """
    The guided-search rail, the home page and the results page must agree on
    what is live and on what "entire place" and "a room" mean.

    Regression: picking "entire place" still matched a private bedroom posted
    under Rentals; the rail said "1 of 1 live listings" and the home page showed
    one trending rental while the Rent tab showed that rental plus two
    communities.
    """

    def setUp(self):
        self.owner = User.objects.create_user(username='landlord', password='pw')
        self.whole = Listing.objects.create(
            owner=self.owner, title='Whole 2BR Apartment', description='x',
            category='rentals', accommodation_type='whole', price=Decimal('1800'),
            city='Irving', status='active')
        self.room = Listing.objects.create(
            owner=self.owner, title='Private Bedroom in a 5BR Townhouse', description='x',
            category='rentals', accommodation_type='room', price=Decimal('800'),
            city='Irving', status='active')
        self.roommate = Listing.objects.create(
            owner=self.owner, title='Room share near DART', description='x',
            category='roommates', price=Decimal('700'), city='Irving', status='active')
        self.communities = [
            Community.objects.create(name=f'Community {n}', description='x', city='Irving', status='active')
            for n in (1, 2)
        ]

    def _preview(self, **params):
        return self.client.get(reverse('guided_match_preview'), params).json()

    def test_entire_place_excludes_rooms(self):
        data = self._preview(category='rentals', accommodation_type='whole')
        titles = {item['title'] for item in data['listings']}
        self.assertNotIn(self.room.title, titles)
        self.assertNotIn(self.roommate.title, titles)
        self.assertIn(self.whole.title, titles)

    def test_a_room_matches_rooms_under_rentals_and_roommates(self):
        data = self._preview(accommodation_type='room')
        titles = {item['title'] for item in data['listings']}
        self.assertEqual(titles, {self.room.title, self.roommate.title})
        self.assertEqual(data['total'], 2)

    def test_rail_counts_communities_like_the_rent_tab(self):
        data = self._preview(category='rentals', accommodation_type='whole')
        # One whole rental + two communities, matching the results page.
        self.assertEqual(data['total'], 3)
        self.assertEqual(
            sum(1 for item in data['listings'] if item['kind'] == 'community'), 2)
        # Live inventory = 3 listings + 2 communities.
        self.assertEqual(data['inventory'], 5)

    def test_results_page_agrees_with_the_rail(self):
        response = self.client.get(reverse('listing_list'),
                                   {'category': 'rentals', 'accommodation_type': 'whole'})
        shown = len(response.context['listings']) + len(response.context['communities'])
        self.assertEqual(shown, self._preview(category='rentals', accommodation_type='whole')['total'])

    def test_home_trending_includes_communities(self):
        response = self.client.get(reverse('home'))
        kinds = [item['kind'] for item in response.context['trend_rent_items']]
        self.assertEqual(kinds.count('community'), 2)
        self.assertEqual(len(kinds), 3)
        self.assertEqual(response.context['stats']['listing_count'], 5)


class RoommatesFoldedIntoRentalsTests(TestCase):
    """
    Roommates is no longer its own tab: a private room is a kind of rental.
    Listings still filed under the old category must show under Rentals, and
    old ?category=roommates links must land on rooms rather than nothing.
    """

    def setUp(self):
        owner = User.objects.create_user(username='rooms-owner', password='pw')
        mk = lambda title, **kw: Listing.objects.create(
            owner=owner, title=title, description='x', city='Irving', status='active',
            price=Decimal('900'), **kw)
        self.whole = mk('Whole home', category='rentals', accommodation_type='whole')
        self.room = mk('Private room', category='rentals', accommodation_type='room')
        self.share = mk('Room share', category='roommates')
        self.sale = mk('House for sale', category='properties')

    def titles(self, **params):
        return {l.title for l in self.client.get(reverse('listing_list'), params).context['listings']}

    def test_rentals_include_old_roommate_listings(self):
        self.assertEqual(self.titles(category='rentals'), {'Whole home', 'Private room', 'Room share'})

    def test_old_roommates_link_shows_rooms_within_rentals(self):
        self.assertEqual(self.titles(category='roommates'), {'Private room', 'Room share'})

    def test_no_roommates_tab_anywhere(self):
        for url in (reverse('home'), reverse('listing_list')):
            html = self.client.get(url).content.decode()
            self.assertNotIn('category=roommates', html, url)
            self.assertNotIn('value="roommates"', html, url)


class NoIncomeRequirementTests(TestCase):
    """
    The income requirement (3x rent on cards and detail pages, and the income
    slider in guided search) was removed: it read as a hard landlord rule we
    could not stand behind. None of those surfaces may mention income.
    """

    def setUp(self):
        owner = User.objects.create_user(username='inc-owner', password='pw')
        self.listing = Listing.objects.create(
            owner=owner, title='Rental', description='x', category='rentals', city='Irving',
            price=Decimal('800'), price_unit='mo', status='active')

    def test_no_income_anywhere_a_renter_looks(self):
        for url in (reverse('listing_list'), reverse('listing_detail', args=[self.listing.pk]),
                    reverse('guided_search')):
            html = self.client.get(url).content.decode()
            self.assertNotIn('Income', html, url)
            self.assertNotIn('$2,400', html, url)


class NoFeePromiseTests(TestCase):
    """
    "$0 agency fees", "commission-free", "zero-markup" and "free to list" were
    removed: they read as cheap and commit Listojo to never charging. No page a
    renter or lister sees may make a fee promise, in English or Spanish.
    """
    PROMISES = ('agency fee', 'zero-markup', 'commission-free', 'zero fees',
                'free to list', 'comisión de agencia', 'comisiones de agencia',
                'publica gratis', '100% gratis')

    def setUp(self):
        owner = User.objects.create_user(username='fee-owner', password='pw')
        self.owner = owner
        self.listing = Listing.objects.create(
            owner=owner, title='Rental', description='x', category='rentals', city='Irving',
            price=Decimal('1500'), price_unit='mo', status='active')
        self.community = Community.objects.create(
            name='Maple Court', description='x', city='Irving', status='active', owner=owner)

    def test_no_fee_promises(self):
        self.client.force_login(self.owner)
        urls = [reverse('home'), '/es/', reverse('listing_list'), reverse('guided_search'),
                reverse('listing_detail', args=[self.listing.pk]),
                reverse('community_detail', args=[self.community.pk]),
                reverse('create_listing'), reverse('about')]
        for url in urls:
            html = self.client.get(url, follow=True).content.decode().lower()
            for phrase in self.PROMISES:
                self.assertNotIn(phrase, html, f'{url} still says {phrase!r}')
            self.assertNotIn('$0', html, url)


class DailyDigestTests(TestCase):
    """
    Saved-search alerts are a daily digest: one email per search per day at
    most, however often the cron fires, and no listing is ever sent twice.
    """

    def setUp(self):
        from listings.models import SavedSearch
        self.renter = User.objects.create_user(username='digest-renter', email='r@example.com', password='pw')
        self.owner = User.objects.create_user(username='digest-owner', password='pw')
        self.search = SavedSearch.objects.create(user=self.renter, search_type='rent', city='Irving')

    def listing(self, title):
        return Listing.objects.create(owner=self.owner, title=title, description='x', category='rentals',
                                      city='Irving', price=Decimal('1500'), price_unit='mo', status='active')

    def run_digest(self):
        from listings.services import saved_search_alerts
        with mock.patch.object(saved_search_alerts, 'notify_user') as notify:
            saved_search_alerts.send_alerts_for_all('https://listojo.com')
        self.search.refresh_from_db()
        return notify

    def test_second_run_the_same_day_sends_nothing(self):
        self.listing('First')
        self.assertEqual(self.run_digest().call_count, 1)
        sent_at = self.search.last_alerted_at

        self.listing('Posted an hour later')
        self.assertEqual(self.run_digest().call_count, 0)
        # Watermark untouched, so tomorrow's digest still includes it.
        self.assertEqual(self.search.last_alerted_at, sent_at)

    def test_next_days_digest_has_only_the_new_listings(self):
        old = self.listing('Old')
        self.run_digest()
        # Rewind a day: yesterday's listing, yesterday's digest.
        Listing.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=22))
        type(self.search).objects.filter(pk=self.search.pk).update(
            last_alerted_at=timezone.now() - timedelta(hours=21))
        self.listing('New today')

        notify = self.run_digest()
        self.assertEqual(notify.call_count, 1)
        body = notify.call_args.kwargs['email_body']
        self.assertIn('New today', body)
        self.assertNotIn('Old', body)

    def test_cron_config_runs_the_digest_daily(self):
        import json
        from django.conf import settings
        with open(settings.BASE_DIR / 'railway.cron.json') as fh:
            deploy = json.load(fh)['deploy']
        self.assertIn('python manage.py send_saved_search_alerts', deploy['startCommand'])
        # The same daily run asks owners "still available?" — see availability_checks.
        self.assertIn('python manage.py send_availability_checks', deploy['startCommand'])
        self.assertEqual(deploy['cronSchedule'], '0 14 * * *')


class HeroCarouselWeightTests(TestCase):
    """
    Regression: the home carousel painted 12 camera originals (4000-7000px,
    up to 8 MB each, ~1 GB decoded). Safari dropped them off-screen and showed
    a blank hero for ~2 seconds when scrolling back to the top. Slides must
    point at the right-sized copies, and only the first may start loaded.
    """

    def test_slides_use_right_sized_photos(self):
        import os, re
        from django.conf import settings
        from PIL import Image

        html = self.client.get(reverse('home')).content.decode()
        urls = re.findall(r"--hc-(lg|sm):url\('([^']+)'\)", html)
        self.assertEqual(len(urls), 24)  # 12 slides x (desktop + phone)
        for size, url in urls:
            rel = url.split('/static/', 1)[1]
            path = os.path.join(settings.BASE_DIR, 'static', rel)
            self.assertTrue(os.path.exists(path), rel)
            limit = 2400 if size == 'lg' else 1280
            with Image.open(path) as im:
                self.assertLessEqual(im.width, limit, rel)
            self.assertLess(os.path.getsize(path), 1_200_000, rel)

    def test_only_the_first_slide_starts_loaded(self):
        import re
        html = self.client.get(reverse('home')).content.decode()
        slides = re.findall(r'class="(hc-slide[^"]*)"', html)
        self.assertEqual(len(slides), 12)
        self.assertEqual(slides[0], 'hc-slide hc-active hc-loaded')
        self.assertFalse(any('hc-loaded' in c for c in slides[1:]))


class BentoGalleryLightboxTests(TestCase):
    """
    Regression: the listing-detail bento gallery never fed the photo viewer.
    The viewer reads `#gallery-data` and only the old collage wrote it, so the
    hero, the tiles and "View all N photos" were all dead clicks.
    """

    def setUp(self):
        owner = User.objects.create_user(username='bento-owner', password='pw')
        self.listing = Listing.objects.create(
            owner=owner, title='Bento', description='x', category='rentals', city='Irving',
            price=Decimal('1500'), price_unit='mo', status='active')
        for n in range(6):
            ListingImage.objects.create(listing=self.listing, image=f'listing_images/p{n}.jpg')

    def test_every_photo_reaches_the_viewer(self):
        html = self.client.get(reverse('listing_detail', args=[self.listing.pk])).content.decode()
        self.assertIn('id="gallery-data"', html)
        self.assertEqual(len(re.findall(r'<span data-src="[^"]+p\d\.jpg"', html)), 6)
        self.assertIn('id="lightbox"', html)

    def test_hero_and_tiles_open_the_viewer(self):
        html = self.client.get(reverse('listing_detail', args=[self.listing.pk])).content.decode()
        self.assertIn('class="bento-tile bento-hero-btn" data-lightbox-index="0"', html)
        # Hero + four tiles; the sixth photo is only reachable through "View all".
        self.assertEqual(re.findall(r'data-lightbox-index="(\d+)"', html), ['0', '1', '2', '3', '4'])
        self.assertIn('id="bento-view-all"', html)


class MatchScoreTests(TestCase):
    """The match score is measured against real preferences, the same everywhere."""

    def setUp(self):
        from listings.services import matching
        self.matching = matching
        self.owner = User.objects.create_user(username='ms-owner', password='pw')
        self.listing = Listing.objects.create(
            owner=self.owner, title='Two bed near Las Colinas', description='Bright unit',
            category='rentals', city='Irving', price=Decimal('1500.00'), bedrooms=2,
            status='active', tags='pet-friendly, parking',
        )

    def test_no_preferences_gives_no_score(self):
        self.assertIsNone(self.matching.score_listing(self.listing).pct)

    def test_featured_does_not_raise_the_score(self):
        before = self.matching.score_listing(self.listing, max_price=1600, bedrooms=3).pct
        self.listing.featured = True
        after = self.matching.score_listing(self.listing, max_price=1600, bedrooms=3).pct
        self.assertEqual(before, after)

    def test_freshness_does_not_raise_the_score(self):
        fresh = self.matching.score_listing(self.listing, bedrooms=3)
        Listing.objects.filter(pk=self.listing.pk).update(created_at=timezone.now() - timedelta(days=30))
        self.listing.refresh_from_db()
        stale = self.matching.score_listing(self.listing, bedrooms=3)
        self.assertEqual(fresh.pct, stale.pct)
        self.assertIn('Just listed', fresh.reasons)

    def test_bedrooms_one_extra_is_partial_and_studio_counts(self):
        self.assertEqual(self.matching.score_listing(self.listing, bedrooms=2).pct, 100)
        self.assertEqual(self.matching.score_listing(self.listing, bedrooms=1).pct, 60)
        self.assertEqual(self.matching.score_listing(self.listing, bedrooms=3).pct, 0)
        self.listing.bedrooms = 0
        self.assertEqual(self.matching.score_listing(self.listing, bedrooms=0).pct, 100)

    def test_missing_must_have_is_named(self):
        result = self.matching.score_listing(self.listing, requested_tags=['pet-friendly', 'pool'])
        self.assertIn('No pool', result.caveats)

    def test_detail_page_hides_score_and_offers_sheet_without_preferences(self):
        response = self.client.get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertIsNone(response.context['match'])
        self.assertContains(response, 'Get my match score')

    def test_sheet_answers_score_the_card_and_the_detail_page_the_same(self):
        self.client.post(reverse('match_prefs_update'), {
            'max_price': '1,700', 'bedrooms': '2', 'tags': ['pet-friendly', 'pool'],
            'next': reverse('listing_list'),
        })
        listing_page = self.client.get(reverse('listing_list'))
        card_pct = listing_page.context['listing_scores'][self.listing.pk]
        detail = self.client.get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertEqual(detail.context['match']['pct'], card_pct)
        self.assertLess(card_pct, 100)
        self.assertIn("Doesn't list: pool", listing_page.context['listing_fit'][self.listing.pk].mismatches)

    def test_find_my_match_search_is_what_the_detail_page_scores_against(self):
        listing_page = self.client.get(reverse('listing_list'), {'fmm': '1', 'max_price': '1600', 'bedrooms': '2', 'tags': 'pool'})
        card_pct = listing_page.context['listing_scores'][self.listing.pk]
        detail = self.client.get(reverse('listing_detail', args=[self.listing.pk]))
        self.assertEqual(detail.context['match']['pct'], card_pct)

    def test_sheet_rejects_offsite_redirect(self):
        response = self.client.post(reverse('match_prefs_update'), {
            'max_price': '1500', 'next': 'https://evil.example.com/',
        })
        self.assertEqual(response['Location'], reverse('listing_list'))


class SavedSearchVisibilityTests(TestCase):
    """A finished guided search is kept, and the visitor can find it again."""

    GUIDED = {'category': 'rentals', 'city': 'Irving', 'max_price': '2000', 'bedrooms': '2'}

    def setUp(self):
        self.user = User.objects.create_user(username='saver', password='pw', email='saver@example.com')

    def test_signed_out_search_is_saved_when_they_sign_in(self):
        from django.contrib.auth.signals import user_logged_in
        from listings.models import SavedSearch
        self.client.post(reverse('guided_search'), self.GUIDED)
        self.assertFalse(SavedSearch.objects.exists())

        # The answers wait in the session; signing in fires user_logged_in,
        # which saves them.
        session = self.client.session
        self.assertEqual(session['gs_pending_search']['city'], 'Irving')
        user_logged_in.send(sender=User, request=mock.Mock(session=session), user=self.user)
        self.assertNotIn('gs_pending_search', session)

        search = SavedSearch.objects.get(user=self.user)
        self.assertEqual(search.city, 'Irving')
        self.assertEqual(search.bedrooms, 2)
        self.assertEqual(int(search.max_budget), 2000)

    def test_signed_out_results_offer_sign_in_to_save(self):
        self.client.post(reverse('guided_search'), self.GUIDED)
        response = self.client.get(reverse('listing_list'), {'fmm': '1', **self.GUIDED})
        self.assertContains(response, 'Sign in to save')

    def test_saved_search_shows_on_every_browse_not_only_after_login(self):
        self.client.force_login(self.user)
        self.client.post(reverse('guided_search'), self.GUIDED)
        for _ in range(2):
            response = self.client.get(reverse('listing_list'))
            self.assertContains(response, 'search is saved')

    def test_guided_search_starts_with_nothing_chosen(self):
        html = self.client.get(reverse('guided_search')).content.decode()
        self.assertNotIn('room-card sel" id="rc-whole"', html)
        self.assertRegex(html, r'<input id="max_price"(?![^>]*value=)[^>]*>')
        self.assertIn("var roomType = '';", html)


class FitReportTests(TestCase):
    """The Fit Report: every claim from real data, reasons chosen by what sets a listing apart."""

    def setUp(self):
        from listings.services.match_prefs import MatchPrefs
        self.MatchPrefs = MatchPrefs
        self.owner = User.objects.create_user(username='fit-owner', password='pw')

        def make(title, price, tags='pet-friendly, parking', bedrooms=2):
            listing = Listing.objects.create(
                owner=self.owner, title=title, description='x', category='rentals', city='Irving',
                price=Decimal(price), price_unit='mo', bedrooms=bedrooms, status='active', tags=tags)
            ListingImage.objects.create(listing=listing, image='listing_images/test.jpg')
            return listing

        self.cheap = make('Cheap', '1400')
        self.mid = make('Mid', '1600')
        self.dear = make('Dear', '1950', tags='pet-friendly')

    def reports(self, *items, **prefs):
        from listings.services.fit import build_reports
        return build_reports(items or [self.cheap, self.mid, self.dear], self.MatchPrefs(**prefs))

    def report(self, listing, **prefs):
        from listings.services.fit import build_report
        return build_report(listing, self.MatchPrefs(**prefs))

    def test_no_preferences_no_report(self):
        self.assertEqual(self.reports(), {})

    def test_best_of_names_the_cheapest_and_the_gap(self):
        r = self.reports(max_price=2000, bedrooms=2)
        self.assertEqual(r[self.cheap.pk].best_of, 'Cheapest of your 3 matches, $200 less than the next')
        self.assertIsNone(r[self.mid.pk].best_of)

    def test_two_matches_are_compared_positively_only(self):
        r = self.reports(self.cheap, self.mid, max_price=2000)
        self.assertEqual(r[self.cheap.pk].best_of, 'Cheaper than your other match by $200')
        # The pricier one is never called out as the worse of the two.
        self.assertIsNone(r[self.mid.pk].best_of)
        self.assertEqual(r[self.mid.pk].mismatches, [])

    def test_a_strength_every_match_shares_is_dropped(self):
        for report in self.reports(max_price=2000, bedrooms=2).values():
            self.assertNotIn('2 bed, as asked', report.strengths)

    def test_missing_must_have_is_a_neutral_mismatch_and_caps_the_score(self):
        r = self.reports(max_price=2000, tags=['pet-friendly', 'parking'])
        self.assertEqual(r[self.dear.pk].mismatches, ["Doesn't list: parking"])
        self.assertLessEqual(r[self.dear.pk].pct, 69)

    def test_over_budget_is_a_mismatch(self):
        r = self.reports(max_price=1800)
        self.assertEqual(r[self.dear.pk].mismatches, ['$150 over your $1,800 budget'])

    def test_landlord_fixable_gaps_are_not_shown_to_renters(self):
        self.mid.images.all().delete()
        report = self.report(self.mid, max_price=2000)
        self.assertEqual(report.mismatches, [])
        self.assertNotIn('photo', ' '.join(report.strengths + report.mismatches).lower())

    def test_place_facts_are_never_mismatches(self):
        # A long drive to groceries and low walkability are facts, not flaws.
        from listings.models import GroceryStore, ListingGroceryStore
        store = GroceryStore.objects.create(place_id='p1', chain='Kroger', name='Kroger')
        ListingGroceryStore.objects.create(listing=self.mid, store=store,
                                           distance_miles=Decimal('6.0'), drive_minutes=16)
        self.mid.walk_score, self.mid.walk_score_description = 22, 'Car-Dependent'
        report = self.report(self.mid, max_price=2000)
        self.assertEqual(report.mismatches, [])
        facts = {d.key: d.evidence for d in report.good_to_know}
        self.assertEqual(facts['errands'], 'Kroger, 16 min drive')
        self.assertEqual(facts['walk'], 'Walk Score 22 · Car-Dependent')
        self.assertIn('Google Places', report.sources)

    def test_no_neighbourhood_data_is_said_plainly(self):
        report = self.report(self.mid, max_price=2000, bedrooms=2)
        self.assertTrue(all(not d.available for d in report.good_to_know))
        self.assertEqual(report.good_to_know[0].evidence, 'Not available yet for this address')
        self.assertEqual((report.covered, report.possible), (2, 6))

    def test_card_never_empty_when_strengths_are_all_shared(self):
        self.cheap.walk_score, self.mid.walk_score = 72, 72
        r = self.reports(self.cheap, self.mid, max_price=5000)
        self.assertIn('Walk Score 72', r[self.mid.pk].strengths)

    def test_utilities_tag_counts_as_included(self):
        from listings.services.matching import utilities_included
        self.mid.tags = 'utilities included, gym'
        self.assertTrue(utilities_included(self.mid))
        budget = next(d for d in self.report(self.mid, max_price=2000).dimensions if d.key == 'budget')
        self.assertIn('$1,450/mo after utilities', budget.evidence)

    def test_detail_page_shows_criteria_and_good_to_know(self):
        session = self.client.session
        session['gs_criteria'] = {'max_price': 2000, 'bedrooms': 2, 'tags': 'pet-friendly,pool'}
        session.save()
        response = self.client.get(reverse('listing_detail', args=[self.mid.pk]))
        self.assertContains(response, 'Differs from your search')
        self.assertContains(response, "Doesn&#x27;t list: pool")
        self.assertContains(response, 'Good to know')
        self.assertNotContains(response, 'The catch')
        self.assertContains(response, 'Based on 3 of 7 factors')


class LandlordInsightTests(TestCase):
    """The landlord half of the Fit Report: listing strength, renter demand, fit on each lead."""

    def setUp(self):
        self.owner = User.objects.create_user(username='ll', password='pw', email='ll@example.com')
        self.listing = Listing.objects.create(
            owner=self.owner, title='Two bed', description='Short.', category='rentals', city='Irving',
            price=Decimal('1700'), price_unit='mo', bedrooms=2, status='active', tags='pet-friendly, parking')

    def _views(self, wants_list):
        from listings.models import UserListingEvent
        for i, wants in enumerate(wants_list):
            UserListingEvent.objects.create(session_key=f's{i}', listing=self.listing,
                                            event_type='click', user_features_snapshot=wants)

    def test_strength_lists_landlord_fixable_gaps(self):
        from listings.services.landlord_insights import listing_strength
        strength = listing_strength(self.listing)
        todo = {c.key for c in strength.todo}
        self.assertEqual(todo, {'photos', 'amenities', 'address', 'sqft', 'description'})
        self.assertEqual(strength.next_step.action, 'Add photos (aim for 5)')
        self.assertEqual(strength.pct, 0)

    def test_demand_waits_for_enough_renters(self):
        from listings.services.landlord_insights import renter_demand
        self._views([{'max_price': '1500', 'tags': 'washer/dryer'}] * 4)
        demand = renter_demand(self.listing)
        # Four events from four sessions; still under the minimum.
        self.assertFalse(demand.ready)
        self.assertEqual(demand.still_needed, 6)

    def test_demand_reports_shared_wants_only(self):
        from listings.services.landlord_insights import renter_demand
        wants = ([{'max_price': '1500', 'tags': 'washer/dryer,pet-friendly'}] * 7
                 + [{'max_price': '2000', 'tags': 'pool'}] * 2
                 + [{'max_price': '2000', 'tags': 'parking'}] * 3)
        self._views(wants)
        demand = renter_demand(self.listing)
        self.assertTrue(demand.ready)
        self.assertEqual(demand.unmet, ["7 of 12 wanted washer/dryer, which you don't list"])
        # Only two renters wanted a pool: too few to report.
        self.assertNotIn('pool', ' '.join(demand.unmet + demand.met))
        self.assertIn('7 of 12 wanted pet-friendly, and you list it', demand.met)
        self.assertEqual(demand.budget_note, '7 of 12 had a budget below your price of $1,700')

    def test_listing_view_records_the_renters_preferences(self):
        from listings.models import UserListingEvent
        self.client.post(reverse('match_prefs_update'), {'max_price': '1800', 'bedrooms': '2',
                                                        'tags': ['washer/dryer']})
        self.client.get(reverse('listing_detail', args=[self.listing.pk]))
        snap = UserListingEvent.objects.filter(listing=self.listing).latest('created_at').user_features_snapshot
        self.assertEqual(snap['max_price'], '1800')
        self.assertEqual(snap['tags'], 'washer/dryer')

    def test_inquiry_carries_the_renters_fit_to_the_landlord(self):
        self.client.post(reverse('match_prefs_update'), {'max_price': '2000', 'bedrooms': '2',
                                                        'tags': ['pet-friendly', 'washer/dryer']})
        self.client.post(reverse('listing_detail', args=[self.listing.pk]), {
            'name': 'Ana', 'email': 'ana@example.com', 'phone': '', 'message': 'Is it available?'})
        inquiry = self.listing.inquiries.get()
        fit = inquiry.fit_snapshot
        self.assertEqual(fit['wants'], ['Budget $2,000/mo', '2 bed', 'Needs pet-friendly, washer/dryer'])
        self.assertEqual(fit['differs'], ["Doesn't list: washer/dryer"])
        self.assertEqual(fit['fits'], 'Fits 2 of 3 of their criteria')
        body = mail.outbox[-1].body
        self.assertIn('How your home fits this renter', body)
        self.assertIn("Differs: Doesn't list: washer/dryer", body)
        self.client.force_login(self.owner)
        page = self.client.get(reverse('inquiries_overview'))
        self.assertContains(page, 'Fits 2 of 3 of their criteria')
        self.assertContains(page, 'Needs pet-friendly, washer/dryer')

    def test_inquiry_without_preferences_has_no_fit(self):
        self.client.post(reverse('listing_detail', args=[self.listing.pk]), {
            'name': 'Bo', 'email': 'bo@example.com', 'phone': '', 'message': 'Hi'})
        self.assertEqual(self.listing.inquiries.get().fit_snapshot, {})
        self.assertNotIn('How your home fits', mail.outbox[-1].body)

    def test_performance_page_shows_how_renters_see_the_listing(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('performance'))
        self.assertContains(response, 'How renters see your listings')
        self.assertContains(response, 'Add photos (aim for 5)')
        self.assertContains(response, 'more renters with preferences set have viewed')


class SpanishHomePageTests(TestCase):
    """
    The renter-facing pages are served in English at their existing URLs and
    in Spanish under /es/. Needs the compiled catalog (`make translations`).
    """

    def test_english_home_keeps_its_url_and_offers_spanish(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<html lang="en">')
        self.assertContains(response, 'Find your next home')
        self.assertContains(response, 'href="/es/"')

    def test_spanish_home_is_translated(self):
        response = self.client.get('/es/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<html lang="es">')
        self.assertContains(response, 'Encuentra tu próximo hogar')
        self.assertContains(response, 'hreflang="en" href="http://testserver/"')

    def test_links_on_a_spanish_page_stay_in_spanish(self):
        response = self.client.get('/es/')
        self.assertContains(response, 'href="/es/listings/?category=rentals"')

    def test_spanish_prices_keep_us_number_format(self):
        owner = User.objects.create_user('es-owner', password='pw')
        Listing.objects.create(
            owner=owner, title='Casa', category='rentals', city='Irving', state='TX',
            price=Decimal('1450'), price_unit='mo', status='active', view_count=50,
        )
        response = self.client.get('/es/')
        self.assertContains(response, '$1,450')
        self.assertContains(response, '/mes')

    def test_english_only_pages_hide_the_switch(self):
        response = self.client.get(reverse('login'))
        self.assertNotContains(response, 'nav-lang-opt')


# ── Community onboarding, photos & unit availability ─────────────────────────

import base64
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile

from listings.models import CommunityImage
from listings.services import availability_checks, community_photos

# Smallest valid PNG — ImageField reads real bytes when it saves.
_PNG = base64.b64decode(
    b'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


def _png(name='p.png'):
    return SimpleUploadedFile(name, _PNG, content_type='image/png')


class _CommunityFixture:
    def setUp(self):
        self.owner = User.objects.create_user('landlord', 'landlord@example.com', 'pw')
        self.community = Community.objects.create(
            owner=self.owner, name='Maple Court', description='', city='Frisco',
            status='active')
        self.one_bed = FloorPlan.objects.create(
            community=self.community, name='A1', bedrooms=1, bathrooms=1)
        self.two_bed = FloorPlan.objects.create(
            community=self.community, name='B1', bedrooms=2, bathrooms=2)


class UnitVisibilityTests(_CommunityFixture, TestCase):
    """Only vacant or soon-vacant units reach the public page."""

    def _unit(self, number, status, days=None, plan=None, price=1500):
        return Unit.objects.create(
            floor_plan=plan or self.one_bed, unit_number=number, price=price, status=status,
            available_from=(timezone.localdate() + timedelta(days=days)) if days is not None else None)

    def test_visible_is_available_plus_coming_soon_within_60_days(self):
        self._unit('101', Unit.AVAILABLE)
        self._unit('102', Unit.COMING_SOON, days=30)
        self._unit('103', Unit.COMING_SOON, days=90)
        self._unit('104', Unit.LEASED)
        self._unit('105', Unit.OFF_MARKET)

        visible = set(Unit.objects.visible().values_list('unit_number', flat=True))
        self.assertEqual(visible, {'101', '102'})
        self.assertEqual(
            {u.unit_number for u in Unit.objects.all() if u.is_visible}, visible)
        self.assertEqual(self.community.available_unit_count, 2)

    def test_leased_units_do_not_set_the_price(self):
        self._unit('101', Unit.AVAILABLE, price=1400)
        self._unit('102', Unit.LEASED, price=900)
        self.assertEqual(self.community.price_range, (Decimal('1400'), Decimal('1400')))

    def test_a_plan_with_nothing_visible_says_contact_for_availability(self):
        self._unit('101', Unit.AVAILABLE)
        self._unit('201', Unit.LEASED, plan=self.two_bed)

        html = self.client.get(reverse('community_detail', args=[self.community.pk])).content.decode()

        self.assertIn('Contact for availability', html)
        self.assertNotIn('>201<', html)

    def test_hidden_communities_show_no_units(self):
        self._unit('101', Unit.AVAILABLE)
        self.community.availability_hidden_at = timezone.now()
        self.community.save()

        self.assertEqual(Unit.objects.visible().count(), 0)
        self.assertEqual(self.community.available_unit_count, 0)
        self.assertEqual(self.one_bed.available_units, [])

    def test_search_budget_ignores_leased_units(self):
        self._unit('101', Unit.LEASED, price=900)
        self._unit('102', Unit.AVAILABLE, price=2500)
        from django.test import RequestFactory
        from listings.services.search import _matching_communities, _parse_search_params

        def matches(budget):
            request = RequestFactory().get('/listings/', {'max_price': budget})
            return _matching_communities(None, _parse_search_params(request))

        self.assertEqual(matches('1000'), [])
        self.assertEqual(matches('3000'), [self.community])


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class CommunityPhotoHeadingTests(_CommunityFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_upload_saves_each_photo_with_its_heading(self):
        response = self.client.post(
            reverse('save_community_photos', args=[self.community.pk]),
            {'images': [_png('a.png'), _png('b.png'), _png('c.png')],
             'new_belongs': ['community', str(self.two_bed.pk), 'community'],
             'new_shows': ['pool', 'kitchen', 'other'],
             'new_label': ['', '', 'Rooftop']})

        self.assertEqual(response.status_code, 302)
        photos = list(self.community.images.order_by('order'))
        self.assertEqual([(p.floor_plan, p.shows) for p in photos],
                         [(None, 'pool'), (self.two_bed, 'kitchen'), (None, 'other')])
        self.assertEqual(photos[2].shows_label, 'Rooftop')

    def test_a_room_tag_cannot_land_on_a_community_photo(self):
        other = Community.objects.create(name='Elsewhere', description='', city='Plano')
        foreign_plan = FloorPlan.objects.create(community=other, name='X', bedrooms=1)

        self.client.post(reverse('save_community_photos', args=[self.community.pk]),
                         {'images': [_png()], 'new_belongs': [str(foreign_plan.pk)],
                          'new_shows': ['kitchen']})

        photo = self.community.images.get()
        self.assertIsNone(photo.floor_plan)      # not someone else's plan
        self.assertEqual(photo.shows, '')        # kitchen is not a community tag

    def test_existing_photos_can_be_reheaded_and_deleted(self):
        keep = CommunityImage.objects.create(community=self.community, image=_png('k.png'))
        drop = CommunityImage.objects.create(community=self.community, image=_png('d.png'))

        self.client.post(reverse('save_community_photos', args=[self.community.pk]), {
            f'belongs_{keep.pk}': str(self.one_bed.pk), f'shows_{keep.pk}': 'bathroom',
            'delete_images': [str(drop.pk)]})

        keep.refresh_from_db()
        self.assertEqual((keep.floor_plan, keep.shows), (self.one_bed, 'bathroom'))
        self.assertFalse(CommunityImage.objects.filter(pk=drop.pk).exists())

    def test_another_owner_cannot_touch_the_photos(self):
        self.client.force_login(User.objects.create_user('mallory', 'm@x.com', 'pw'))
        response = self.client.post(reverse('save_community_photos', args=[self.community.pk]),
                                    {'images': [_png()]})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.community.images.exists())

    def test_gallery_groups_by_heading_community_first(self):
        CommunityImage.objects.create(community=self.community, image=_png(),
                                      floor_plan=self.two_bed, shows='kitchen')
        CommunityImage.objects.create(community=self.community, image=_png(), shows='gym')
        CommunityImage.objects.create(community=self.community, image=_png(), shows='pool')
        CommunityImage.objects.create(community=self.community, image=_png(), shows='pool')

        community = Community.objects.get(pk=self.community.pk)
        groups = community.photo_groups
        self.assertEqual([(g.heading, len(g.photos), g.start) for g in groups], [
            ('Community – Swimming Pool', 2, 0),
            ('Community – Gym', 1, 2),
            ('2 Bedroom – Kitchen', 1, 3),
        ])
        self.assertEqual(community.gallery_captions[3], '2 Bedroom – Kitchen')

    def test_twin_bedroom_plans_keep_separate_headings(self):
        twin = FloorPlan.objects.create(community=self.community, name='B2', bedrooms=2)
        self.assertEqual(community_photos.belongs_to_label(twin, [self.one_bed, self.two_bed, twin]),
                         '2 Bedroom · B2')

    def test_public_page_shows_headings_and_plan_photos(self):
        CommunityImage.objects.create(community=self.community, image=_png(), shows='pool')
        CommunityImage.objects.create(community=self.community, image=_png(),
                                      floor_plan=self.one_bed, shows='kitchen')

        html = self.client.get(reverse('community_detail', args=[self.community.pk])).content.decode()

        self.assertIn('Community – Swimming Pool', html)
        self.assertIn('1 Bedroom – Kitchen', html)
        self.assertIn('class="cd-fp-photos"', html)

    def test_create_page_tags_photos_and_offers_csv_on_the_side(self):
        from partners.models import Membership, Organization
        org = Organization.objects.create(name='Oak Co', slug='oak-co')
        Membership.objects.create(user=self.owner, organization=org)
        page = self.client.get(reverse('create_community')).content.decode()
        self.assertIn('Bulk upload (CSV)', page)

        self.client.post(reverse('create_community'), {
            'name': 'Oak Flats', 'description': 'New build', 'city': 'Plano',
            'country': 'USA', 'images': [_png()], 'new_shows': ['exterior']})

        photo = Community.objects.get(name='Oak Flats').images.get()
        self.assertEqual((photo.floor_plan, photo.shows), (None, 'exterior'))


class DuplicateFloorPlanTests(_CommunityFixture, TestCase):
    def test_duplicate_copies_specs_not_units(self):
        Unit.objects.create(floor_plan=self.two_bed, unit_number='201', price=1800)
        self.client.force_login(self.owner)

        self.client.post(reverse('duplicate_floor_plan', args=[self.two_bed.pk]))

        copy = FloorPlan.objects.get(name='B1 (copy)')
        self.assertEqual((copy.bedrooms, copy.bathrooms), (2, Decimal('2.0')))
        self.assertFalse(copy.units.exists())

    def test_edit_page_offers_duplicate_and_new_statuses(self):
        Unit.objects.create(floor_plan=self.one_bed, unit_number='101', price=1500)
        self.client.force_login(self.owner)
        html = self.client.get(reverse('edit_community', args=[self.community.pk])).content.decode()

        self.assertIn('data-dup-unit', html)
        self.assertIn('Duplicate Plan', html)
        self.assertIn('value="leased"', html)
        self.assertIn('value="off_market"', html)
        self.assertNotIn('value="occupied"', html)


class AvailabilityCheckTests(_CommunityFixture, TestCase):
    SITE = 'https://listojo.test'

    def setUp(self):
        super().setUp()
        Unit.objects.create(floor_plan=self.one_bed, unit_number='101', price=1500)

    def _age(self, days):
        Community.objects.filter(pk=self.community.pk).update(
            last_confirmed_at=timezone.now() - timedelta(days=days))

    def test_fresh_communities_are_left_alone(self):
        self._age(5)
        result = availability_checks.run_availability_checks(self.SITE)
        self.assertEqual((result.asked, result.hidden), ([], []))
        self.assertEqual(len(mail.outbox), 0)

    def test_owner_is_asked_after_14_days_then_hidden_after_7_more(self):
        self._age(15)
        result = availability_checks.run_availability_checks(self.SITE)
        self.assertEqual([c.pk for c in result.asked], [self.community.pk])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Still available?', mail.outbox[0].subject)
        self.assertIn('/communities/confirm/', mail.outbox[0].body)

        # A second run the same week neither re-asks nor hides.
        availability_checks.run_availability_checks(self.SITE)
        self.assertEqual(len(mail.outbox), 1)

        later = timezone.now() + timedelta(days=8)
        result = availability_checks.run_availability_checks(self.SITE, now=later)
        self.assertEqual([c.pk for c in result.hidden], [self.community.pk])
        self.assertEqual(Unit.objects.visible().count(), 0)
        # The community page itself stays up.
        self.assertEqual(self.client.get(
            reverse('community_detail', args=[self.community.pk])).status_code, 200)

    def test_confirm_link_get_does_not_confirm_but_post_does(self):
        self._age(15)
        availability_checks.run_availability_checks(self.SITE)
        url = reverse('confirm_availability_link',
                      args=[availability_checks.confirm_token(self.community)])

        self.client.get(url)
        self.community.refresh_from_db()
        self.assertIsNotNone(self.community.confirmation_requested_at)

        self.client.post(url)
        self.community.refresh_from_db()
        self.assertIsNone(self.community.confirmation_requested_at)
        self.assertLess(timezone.now() - self.community.last_confirmed_at, timedelta(minutes=1))

    def test_forged_link_is_rejected(self):
        response = self.client.post(reverse('confirm_availability_link', args=['1:bogus:sig']))
        self.assertEqual(response.status_code, 404)

    def test_editing_a_unit_counts_as_confirming_and_unhides(self):
        self.community.availability_hidden_at = timezone.now()
        self.community.save()
        unit = Unit.objects.get()
        self.client.force_login(self.owner)

        self.client.post(reverse('edit_unit', args=[unit.pk]),
                         {'unit_number': '101', 'price': '1450', 'status': Unit.AVAILABLE})

        self.community.refresh_from_db()
        self.assertIsNone(self.community.availability_hidden_at)
        self.assertEqual(Unit.objects.visible().count(), 1)


class CommunityPartnerOnlyTests(TestCase):
    """
    Communities are partner inventory. An individual lister posts listings and
    never sees, or reaches, the community tools.
    """

    def setUp(self):
        from partners.models import Membership, Organization
        self.lister = User.objects.create_user('lister', 'lister@example.com', 'pw')
        self.partner = User.objects.create_user('pm', 'pm@example.com', 'pw')
        org = Organization.objects.create(name='Acme PM', slug='acme-pm')
        Membership.objects.create(user=self.partner, organization=org)

    def test_lister_cannot_create_a_community(self):
        self.client.force_login(self.lister)
        get = self.client.get(reverse('create_community'))
        self.assertRedirects(get, reverse('partner_apply'), fetch_redirect_response=False)

        self.client.post(reverse('create_community'), {
            'name': 'Sneaky Flats', 'description': '', 'city': 'Plano', 'country': 'USA'})
        self.assertFalse(Community.objects.filter(name='Sneaky Flats').exists())

    def test_lister_without_communities_is_sent_to_apply(self):
        self.client.force_login(self.lister)
        response = self.client.get(reverse('my_communities'))
        self.assertRedirects(response, reverse('partner_apply'), fetch_redirect_response=False)

    def test_existing_owner_keeps_my_communities(self):
        Community.objects.create(owner=self.lister, name='Old Court', city='Frisco')
        self.client.force_login(self.lister)
        self.assertEqual(self.client.get(reverse('my_communities')).status_code, 200)

    def test_lister_sees_no_community_tools(self):
        self.client.force_login(self.lister)
        page = self.client.get(reverse('create_listing')).content.decode()
        self.assertNotIn(reverse('create_community'), page)
        self.assertNotIn(reverse('my_communities'), page)
        self.assertNotIn('Multi-family community', page)
        # The public call to action leads to the partner application instead.
        self.assertIn(reverse('partner_apply'), page)

    def test_partner_can_open_community_tools(self):
        # A partner never sees the posting page (PartnerCannotPostListingTests),
        # so the community form is reached directly or from the portal.
        self.client.force_login(self.partner)
        self.assertEqual(self.client.get(reverse('create_community')).status_code, 200)

    def test_admin_sees_the_community_tab_on_the_posting_page(self):
        self.client.force_login(User.objects.create_superuser('root3', 'r3@example.com', 'pw'))
        page = self.client.get(reverse('create_listing')).content.decode()
        self.assertIn('Multi-family community', page)

    @staticmethod
    def _account_menu(html):
        """The signed-in account menu, without the footer's marketing links."""
        start = html.index('class="nav-menu-id"')
        return html[start:html.index('nav-menu-signout', start)]

    def test_partner_menu_is_about_managing_properties(self):
        self.client.force_login(self.partner)
        html = self.client.get(reverse('home')).content.decode()
        menu = self._account_menu(html)
        self.assertIn('Manage Properties', menu)
        self.assertIn(reverse('partner_dashboard'), menu)
        self.assertIn(reverse('partner_upload'), menu)
        self.assertIn('Partner', menu)
        for lister_item in ('My Listings', 'Post a Listing', 'List a Community', 'My Communities'):
            self.assertNotIn(lister_item, menu)
        # The header button and the mobile tab go to the portfolio too.
        self.assertNotIn('class="nav-cta"', html.replace(
            f'href="{reverse("partner_dashboard")}" class="nav-cta"', ''))

    def test_lister_menu_keeps_posting_tools(self):
        self.client.force_login(self.lister)
        menu = self._account_menu(self.client.get(reverse('home')).content.decode())
        self.assertIn('My Listings', menu)
        self.assertIn('Post a Listing', menu)
        self.assertNotIn('Manage Properties', menu)
        self.assertNotIn('List a Community', menu)

    def test_admin_keeps_the_normal_menu(self):
        admin = User.objects.create_superuser('root', 'root@example.com', 'pw')
        self.client.force_login(admin)
        menu = self._account_menu(self.client.get(reverse('home')).content.decode())
        self.assertIn('Post a Listing', menu)
        self.assertIn('List a Community', menu)
        self.assertNotIn('Manage Properties', menu)


class PartnerCannotPostListingTests(TestCase):
    """A partner's inventory goes through the portal, not the posting form."""

    def setUp(self):
        from partners.models import Membership, Organization
        self.partner = User.objects.create_user('pm2', 'pm2@example.com', 'pw')
        org = Organization.objects.create(name='Beta PM', slug='beta-pm')
        Membership.objects.create(user=self.partner, organization=org)
        self.client.force_login(self.partner)

    def test_partner_sees_explanation_with_way_out(self):
        response = self.client.get(reverse('create_listing'), HTTP_REFERER='http://testserver/listings/')
        self.assertEqual(response.status_code, 403)
        html = response.content.decode()
        self.assertIn("Partners can't post individual listings", html)
        self.assertIn(f'href="{reverse("partner_dashboard")}" class="button accent"', html)
        self.assertIn('href="http://testserver/listings/" class="button secondary"', html)
        self.assertNotIn('id="amenity-picker"', html)

    def test_back_link_ignores_other_sites(self):
        html = self.client.get(reverse('create_listing'),
                               HTTP_REFERER='https://evil.example/').content.decode()
        self.assertIn(f'href="{reverse("home")}" class="button secondary"', html)

    def test_partner_post_creates_nothing(self):
        response = self.client.post(reverse('create_listing'), {
            'title': 'Hand posted', 'category': 'rentals', 'price': '1200', 'city': 'Dallas'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Listing.objects.filter(title='Hand posted').exists())

    def test_admin_and_lister_still_reach_the_form(self):
        for user in (User.objects.create_superuser('root2', 'r2@example.com', 'pw'),
                     User.objects.create_user('plain', 'plain@example.com', 'pw')):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('create_listing')).status_code, 200)


class PartnerTeamInquiryTests(TestCase):
    """Inquiries on an organization's units reach the whole team."""

    def setUp(self):
        from partners.models import Membership, Organization
        self.org = Organization.objects.create(name='Gamma PM', slug='gamma-pm')
        self.org_owner = User.objects.create_user('gowner', 'go@example.com', 'pw')
        self.teammate = User.objects.create_user('gmate', 'gm@example.com', 'pw')
        Membership.objects.create(user=self.org_owner, organization=self.org, role='owner')
        Membership.objects.create(user=self.teammate, organization=self.org)
        unit = Listing.objects.create(owner=self.org_owner, organization=self.org, title='Gamma 101',
                                      category='rentals', price=1400, city='Dallas', status='active')
        self.inquiry = ListingInquiry.objects.create(listing=unit, name='Rita', email='r@example.com',
                                                     message='Is it available?')
        outsider = User.objects.create_user('solo', 'solo@example.com', 'pw')
        other = Listing.objects.create(owner=outsider, title='Solo home', category='rentals',
                                       price=900, city='Plano', status='active')
        self.other_inquiry = ListingInquiry.objects.create(listing=other, name='Sam',
                                                           email='s@example.com', message='Hi')

    def test_teammate_sees_the_organizations_inquiries(self):
        from listings.services.ownership import received_inquiries
        self.assertEqual(list(received_inquiries(self.teammate)), [self.inquiry])
        self.client.force_login(self.teammate)
        self.assertContains(self.client.get(reverse('inquiries_overview')), 'Gamma 101')
        self.assertEqual(self.client.get(reverse('inquiry_detail', args=[self.inquiry.pk])).status_code, 200)

    def test_teammate_cannot_open_someone_elses_inquiry(self):
        self.client.force_login(self.teammate)
        self.assertEqual(self.client.get(reverse('inquiry_detail', args=[self.other_inquiry.pk])).status_code, 404)

    def test_unread_badge_counts_team_inquiries(self):
        self.client.force_login(self.teammate)
        self.assertEqual(self.client.get(reverse('inquiry_unread_count')).json()['unread_count'], 1)

    def test_partner_menu_groups_leads_and_drops_renter_tools(self):
        self.client.force_login(self.teammate)
        html = self.client.get(reverse('home')).content.decode()
        start = html.index('class="nav-menu-id"')
        menu = html[start:html.index('nav-menu-signout', start)]
        self.assertIn('Leads', menu)
        self.assertLess(menu.index('Leads'), menu.index(reverse('inbox')))
        self.assertIn(reverse('inquiries_overview'), menu)
        self.assertNotIn(reverse('guided_search'), menu)
        self.assertNotIn(reverse('saved_listings'), menu)


class SalePriceUnitTests(TestCase):
    """A sale listing has a one-off asking price, never a per-month one."""

    def test_sale_listing_drops_price_unit(self):
        from listings.forms import ListingForm
        form = ListingForm({'title': 'House', 'category': 'properties',
                            'price': '450000', 'price_unit': 'mo'}, draft=True)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['price_unit'], '')

    def test_rental_listing_keeps_monthly_unit(self):
        from listings.forms import ListingForm
        form = ListingForm({'title': 'Apt', 'category': 'rentals',
                            'price': '1850', 'price_unit': 'mo'}, draft=True)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['price_unit'], 'mo')

    def test_price_with_thousands_separators_is_accepted(self):
        from decimal import Decimal
        from listings.forms import ListingForm
        form = ListingForm({'title': 'House', 'category': 'properties',
                            'price': '1,250,000.50'}, draft=True)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['price'], Decimal('1250000.50'))


class PostingMarketStatsCategoryTests(TestCase):
    """The posting sidebar's market card counts only the chosen listing type."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.user = get_user_model().objects.create_user('poster', 'p@example.com', 'pw-12345!')
        for cat in ('rentals', 'rentals', 'properties'):
            Listing.objects.create(owner=self.user, title=cat, category=cat, city='Irving',
                                   price=Decimal('1000'), price_unit='mo' if cat == 'rentals' else '',
                                   status='active')
        self.client.force_login(self.user)

    def _stats(self, **params):
        from django.urls import reverse
        return self.client.get(reverse('posting_market_stats'), params).json()

    def test_counts_follow_category(self):
        self.assertEqual(self._stats(category='rentals')['active_count'], 2)
        self.assertEqual(self._stats(category='properties')['active_count'], 1)
        self.assertEqual(self._stats()['active_count'], 3)

    def test_sale_count_is_zero_when_no_sale_listings_in_city(self):
        self.assertEqual(self._stats(city='Dallas', category='properties')['active_count'], 0)
