"""Comprehensive tests for the ALL LOCAL advertising platform."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import db as storage
from routes import advertisements as ads
from routes.promotions import PROMOTIONS
import test_orders_api as fixture


class AdvertisingPlatformTests(unittest.TestCase):
    def setUp(self):
        fixture.OrdersTests.setUp(self)
        self.app.register_blueprint(ads.advertisements_bp)
        self.store.data[(storage.USERS, 'admin')] = {'role': 'admin'}
        self.store.data[(storage.USERS, 'vendor1')] = {'role': 'vendor'}
        self.store.data[(storage.USERS, 'vendor2')] = {'role': 'vendor'}
        self.store.data[(storage.USERS, 'customer1')] = {'role': 'customer'}
        self.store.data[(storage.USERS, 'customer2')] = {'role': 'customer'}
        for name, value in (('doc', self.store.doc), ('col', self.store.col), ('db', lambda: self.store)):
            current = patch.object(ads, name, value)
            current.start()
            self.addCleanup(current.stop)
        now = datetime.now(timezone.utc)
        self.content = {
            'title': 'Festival Sale',
            'body': 'Special local deals',
            'image_url': 'https://firebasestorage.googleapis.com/v0/b/example/o/banner.png?alt=media&token=abc',
            'starts_at': (now - timedelta(hours=1)).isoformat(),
            'ends_at': (now + timedelta(days=2)).isoformat(),
            'is_active': True,
            'priority': 10,
            'target_audience': 'all',
            'placement': 'home_popup',
        }

    def request(self, method, path, body=None, user='admin'):
        return self.client.open(
            path,
            method=method,
            json=body,
            headers={'Authorization': f'Bearer {user}'} if user else {},
        )

    def create(self, **changes):
        return self.request('POST', '/admin/advertisements', {**self.content, **changes})

    def event(self, ad_id, kind, key, user='customer1', extra=None):
        payload = {'event': kind, 'idempotency_key': key, **(extra or {})}
        return self.request('POST', f'/advertisements/{ad_id}/events', payload, user=user)

    def test_rejects_html_and_search_image_urls(self):
        for bad_url in (
            'https://www.pexels.com/search/dummy/',
            'https://example.com/tag/sale',
            'https://example.com/discover/deals',
            'https://example.com/ad.html',
            'https://example.com/image.php',
        ):
            r = self.create(image_url=bad_url)
            self.assertEqual(r.status_code, 422, msg=bad_url)

    def test_greeting_ad_requires_no_vendor_destination(self):
        r = self.create(
            title='Happy Diwali',
            ad_type='greeting',
            destination_type='none',
            popup_countdown_seconds=3,
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json['ad_type'], 'greeting')
        self.assertIsNone(r.json.get('vendor_id'))
        self.assertEqual(r.json['popup_countdown_seconds'], 3)

    def test_ist_buckets_use_asia_kolkata(self):
        # 2026-12-18 20:00 UTC == 2026-12-19 01:30 IST
        utc_dt = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
        m_b, h_b, d_b = ads._buckets(utc_dt)
        self.assertEqual(d_b, '2026-12-19')
        self.assertEqual(h_b, '2026-12-19T01')
        self.assertEqual(m_b, '2026-12-19T01:30')

    def test_complete_cycle_rotation_and_new_ad_mid_cycle(self):
        ids = []
        for idx, prio in enumerate((40, 30, 20), start=1):
            r = self.create(title=f'Ad {idx}', priority=prio)
            self.assertEqual(r.status_code, 201)
            ids.append(r.json['uid'])

        seen = []
        for i in range(3):
            r = self.request('GET', '/advertisements/active', user='customer1')
            self.assertEqual(r.status_code, 200)
            ad_id = r.json['uid']
            seen.append(ad_id)
            ev = self.event(ad_id, 'displayed', f'd_{i}', user='customer1')
            self.assertEqual(ev.status_code, 201)
        self.assertEqual(seen, ids)

        # Newly approved ad enters before cycle resets
        r4 = self.create(title='Ad 4', priority=5)
        self.assertEqual(r4.status_code, 201)
        next_ad = self.request('GET', '/advertisements/active', user='customer1').json['uid']
        self.assertEqual(next_ad, r4.json['uid'])
        self.assertEqual(self.event(next_ad, 'displayed', 'd_4', user='customer1').status_code, 201)

        # Cycle completes and starts over with highest priority
        wrap = self.request('GET', '/advertisements/active', user='customer1').json['uid']
        self.assertEqual(wrap, ids[0])

    def test_frequency_caps_return_429(self):
        ad_id = self.create(minute_cap=1, hourly_cap=2, daily_cap=2, per_user_cap=2, total_impression_cap=2).json['uid']
        self.assertEqual(self.event(ad_id, 'displayed', 'k1', user='customer1').status_code, 201)
        self.assertEqual(self.event(ad_id, 'displayed', 'k2', user='customer1').status_code, 429)

    def test_dismiss_cooldown_hides_ad(self):
        ad_id = self.create(dismiss_cooldown_minutes=30).json['uid']
        self.assertEqual(self.event(ad_id, 'dismissed', 'dm1', user='customer1').status_code, 201)
        r = self.request('GET', '/advertisements/active', user='customer1')
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json)

    def test_budget_tracking_paise_ledger_and_exhaustion(self):
        ad_id = self.create(
            budget_total_paise=150,
            cost_per_impression_paise=100,
            cost_per_reach_paise=50,
            cost_per_click_paise=25,
        ).json['uid']
        # First display: 100 + 50 reach = 150 paise (exact budget)
        r1 = self.event(ad_id, 'displayed', 'b1', user='customer1')
        self.assertEqual(r1.status_code, 201)
        # Second display exceeds total budget of 150 paise -> 429
        r2 = self.event(ad_id, 'displayed', 'b2', user='customer2')
        self.assertEqual(r2.status_code, 429)
        # Click tracks estimate only
        self.assertEqual(self.event(ad_id, 'clicked', 'c1', user='customer1').status_code, 201)
        analytics = self.request('GET', f'/admin/advertisements/{ad_id}/analytics', user='admin')
        self.assertEqual(analytics.status_code, 200)
        self.assertEqual(analytics.json['impression_count'], 1)
        self.assertEqual(analytics.json['unique_reach_count'], 1)
        self.assertEqual(analytics.json['click_count'], 1)
        self.assertEqual(analytics.json['ctr'], 100.0)
        self.assertEqual(analytics.json['spent_total_paise'], 175)
        self.assertTrue(analytics.json['is_estimate_only'])

    def test_listing_view_separate_from_impressions(self):
        ad_id = self.create().json['uid']
        self.assertEqual(self.event(ad_id, 'listing_view', 'lv1', user='customer1').status_code, 201)
        a = self.request('GET', f'/admin/advertisements/{ad_id}/analytics', user='admin').json
        self.assertEqual(a['listing_view_count'], 1)
        self.assertEqual(a['impression_count'], 0)

    def test_unique_reach_counts_user_once(self):
        ad_id = self.create().json['uid']
        self.assertEqual(self.event(ad_id, 'displayed', 'u1a', user='customer1').status_code, 201)
        self.assertEqual(self.event(ad_id, 'displayed', 'u1b', user='customer1').status_code, 201)
        self.assertEqual(self.event(ad_id, 'displayed', 'u2a', user='customer2').status_code, 201)
        a = self.request('GET', f'/admin/advertisements/{ad_id}/analytics', user='admin').json
        self.assertEqual(a['impression_count'], 3)
        self.assertEqual(a['unique_reach_count'], 2)
        self.assertEqual(a['customer_reach_count'], 2)

    def test_feed_filters_by_placement_and_location(self):
        self.create(
            title='Banner Here',
            placement='home_banner',
            target_city='Pune',
            target_lat=18.5204,
            target_lng=73.8567,
            target_radius_km=10,
        )
        self.create(
            title='Popup Only',
            placement='home_popup',
        )
        r_near = self.request(
            'GET',
            '/advertisements/feed?placement=home_banner&city=Pune&lat=18.53&lng=73.86',
            user='customer1',
        )
        self.assertEqual(r_near.status_code, 200)
        self.assertEqual([item['title'] for item in r_near.json], ['Banner Here'])

        r_far = self.request(
            'GET',
            '/advertisements/feed?placement=home_banner&city=Mumbai&lat=19.07&lng=72.87',
            user='customer1',
        )
        self.assertEqual(r_far.status_code, 200)
        self.assertEqual(r_far.json, [])

    def test_vendor_ad_ownership_and_analytics_isolation(self):
        self.store.data[(PROMOTIONS, 'p_other')] = {'vendor_id': 'vendor2', 'owner_id': 'vendor2'}
        bad_promo = self.request(
            'POST',
            '/vendor/advertisements',
            {**self.content, 'linked_promotion_id': 'p_other'},
            user='vendor1',
        )
        self.assertEqual(bad_promo.status_code, 403)

        created = self.request('POST', '/vendor/advertisements', self.content, user='vendor1')
        self.assertEqual(created.status_code, 201)
        ad_id = created.json['uid']
        self.assertEqual(created.json['vendor_id'], 'vendor1')
        self.assertEqual(created.json['shop_id'], 'vendor1')
        self.assertEqual(created.json['approval_status'], 'pending_approval')

        self.assertEqual(
            self.request('GET', f'/vendor/advertisements/{ad_id}/analytics', user='vendor1').status_code,
            200,
        )
        self.assertEqual(
            self.request('GET', f'/vendor/advertisements/{ad_id}/analytics', user='vendor2').status_code,
            403,
        )

    def test_destination_validation(self):
        bad = self.create(destination_type='route', destination_value='/admin/secret')
        self.assertEqual(bad.status_code, 422)
        good = self.create(destination_type='route', destination_value='/customer/promotions')
        self.assertEqual(good.status_code, 201)

    def test_admin_shop_search_and_destination_existence(self):
        self.store.data[(storage.USERS, 'shop_1')] = {
            'role': 'vendor',
            'shop_name': 'Sri Lakshmi Grocery',
            'full_name': 'Ravi Kumar',
            'phone': '9876543210',
            'email': 'ravi@example.com',
            'password_hash': 'secret_hash_must_not_leak',
            'shop_address': 'Main Road, Sagar',
            'shop_address_details': {
                'area': 'Bazar Road',
                'city': 'Sagar',
                'district': 'Shivamogga',
                'state': 'Karnataka',
                'pincode': '577401',
            },
            'latitude': 14.1667,
            'longitude': 75.0333,
        }
        self.store.data[(storage.USERS, 'shop_del')] = {
            'role': 'vendor',
            'shop_name': 'Deleted Shop',
            'deleted_at': '2026-01-01T00:00:00+00:00',
        }
        # Unauthorized non-admin blocked
        self.assertEqual(
            self.request('GET', '/admin/advertisements/shops/search?q=lakshmi', user='customer1').status_code,
            403,
        )
        # Search by shop name, owner name, phone, email, and shop ID
        for query in ('lakshmi', 'ravi', '9876543210', 'ravi@example.com', 'shop_1'):
            r = self.request('GET', f'/admin/advertisements/shops/search?q={query}', user='admin')
            self.assertEqual(r.status_code, 200, msg=query)
            self.assertEqual([item['shop_id'] for item in r.json], ['shop_1'], msg=query)
            self.assertNotIn('password_hash', r.json[0])
            self.assertEqual(r.json[0]['pincode'], '577401')
            self.assertEqual(r.json[0]['latitude'], 14.1667)
        # Empty search results
        empty = self.request('GET', '/admin/advertisements/shops/search?q=no_such_shop', user='admin')
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json, [])
        # Invalid/deleted shop destination rejected on create
        self.assertEqual(
            self.create(destination_type='shop', destination_value='missing_shop').status_code,
            422,
        )
        self.assertEqual(
            self.create(destination_type='shop', destination_value='shop_del').status_code,
            422,
        )
        self.assertEqual(
            self.create(destination_type='shop', destination_value='customer1').status_code,
            422,
        )
        self.assertEqual(
            self.create(destination_type='shop', destination_value='shop_1').status_code,
            201,
        )

    def test_pincode_lookup_validation_and_multiple_localities(self):
        # Invalid format rejected
        self.assertEqual(
            self.request('GET', '/admin/advertisements/locations/pincode/123', user='admin').status_code,
            422,
        )
        mock_payload = [{
            'Status': 'Success',
            'PostOffice': [
                {'Name': 'Sagar Town', 'Block': 'Sagar', 'District': 'Shivamogga', 'State': 'Karnataka'},
                {'Name': 'Sagar Bazar', 'Block': 'Sagar', 'District': 'Shivamogga', 'State': 'Karnataka'},
            ],
        }]
        with patch.object(ads, '_fetch_pincode_json', return_value=mock_payload):
            r = self.request('GET', '/admin/advertisements/locations/pincode/577401', user='admin')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json['pincode'], '577401')
            self.assertFalse(r.json['has_coordinates'])
            self.assertEqual(len(r.json['localities']), 2)
            self.assertIsNone(r.json['localities'][0]['latitude'])
            self.assertIsNone(r.json['localities'][0]['longitude'])
        with patch.object(ads, '_fetch_pincode_json', side_effect=OSError('offline')):
            self.assertEqual(
                self.request('GET', '/admin/advertisements/locations/pincode/577401', user='admin').status_code,
                503,
            )

    def test_list_advertisements_normalizes_legacy_image_url_key(self):
        self.store.data[(ads.ADVERTISEMENTS, 'legacy_ad')] = {
            'title': 'Legacy Ad',
            'imageUrl': 'https://cdn.example.com/legacy.png',
            'starts_at': self.content['starts_at'],
            'ends_at': self.content['ends_at'],
            'revision': 1,
            'is_active': False,
        }
        r = self.request('GET', '/admin/advertisements', user='admin')
        self.assertEqual(r.status_code, 200)
        legacy = [a for a in r.json if a['uid'] == 'legacy_ad'][0]
        self.assertEqual(legacy['image_url'], 'https://cdn.example.com/legacy.png')

    def test_allowed_routes_endpoint_and_expanded_contract(self):
        self.assertEqual(
            self.request('GET', '/admin/advertisements/routes', user='customer1').status_code,
            403,
        )
        r = self.request('GET', '/admin/advertisements/routes', user='admin')
        self.assertEqual(r.status_code, 200)
        routes = r.json.get('routes', [])
        for expected in ('/customer/catalog', '/customer/services', '/customer/promotions', '/owner/billing', '/owner/advertisements'):
            self.assertIn(expected, routes)
        self.assertEqual(
            self.create(destination_type='route', destination_value='/customer/catalog').status_code,
            201,
        )
        self.assertEqual(
            self.create(destination_type='route', destination_value='/nonexistent/route').status_code,
            422,
        )

    def test_customer_vendor_all_audience_isolation_and_multiple_feed_items(self):
        self.create(title='Customer Only 1', target_audience='customer', placement='home_banner', priority=50)
        self.create(title='Customer Only 2', target_audience='customer', placement='home_banner', priority=40)
        self.create(title='Vendor Only 1', target_audience='vendor', placement='scrolling_banner', priority=50)
        self.create(title='All Audience Banner', target_audience='all', placement='home_banner', priority=30)
        # Pending vendor ad must never appear to customer or vendor
        self.request(
            'POST',
            '/vendor/advertisements',
            {**self.content, 'title': 'Pending Vendor Ad', 'target_audience': 'all', 'placement': 'home_banner'},
            user='vendor1',
        )

        cust_feed = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner', user='customer1')
        self.assertEqual(cust_feed.status_code, 200)
        cust_titles = [a['title'] for a in cust_feed.json]
        self.assertEqual(cust_titles, ['Customer Only 1', 'Customer Only 2', 'All Audience Banner'])

        vend_feed = self.request('GET', '/advertisements/feed?workspace=vendor&placement=scrolling_banner', user='vendor1')
        self.assertEqual(vend_feed.status_code, 200)
        self.assertEqual([a['title'] for a in vend_feed.json], ['Vendor Only 1'])

        vend_banner = self.request('GET', '/advertisements/feed?workspace=vendor&placement=home_banner', user='vendor1')
        self.assertEqual(vend_banner.status_code, 200)
        self.assertEqual([a['title'] for a in vend_banner.json], ['All Audience Banner'])

    def test_notification_payload_contains_ad_id_and_destination(self):
        created = self.create(
            title='Welcome to ALL LOCAL!',
            ad_type='greeting',
            destination_type='route',
            destination_value='/customer/advertisements',
        )
        self.assertEqual(created.status_code, 201)
        ad_id = created.json['uid']
        # self.create() already notifies eligible customers idempotently.
        notif_key = (storage.NOTIFICATIONS, f'cust_ad_{ad_id}_1_customer1')
        self.assertIn(notif_key, self.store.data)
        ev = self.store.data[notif_key]
        self.assertEqual(ev.get('type'), 'advertisement')
        self.assertEqual(ev.get('advertisement_id'), ad_id)
        self.assertEqual(ev.get('reference_id'), ad_id)
        self.assertEqual(ev.get('destination_type'), 'route')
        self.assertEqual(ev.get('destination_value'), '/customer/advertisements')
        self.assertEqual(ev.get('deep_link'), '/customer/advertisements')

    def test_legacy_record_normalized_for_delivery_eligibility(self):
        self.store.data[(ads.ADVERTISEMENTS, 'legacy_live')] = {
            'title': 'Legacy Live Banner',
            'imageUrl': 'https://cdn.example.com/legacy-live.png',
            'starts_at': self.content['starts_at'],
            'ends_at': self.content['ends_at'],
            'revision': 1,
            'is_active': True,
        }
        r = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_popup', user='customer1')
        self.assertEqual(r.status_code, 200)
        titles = [a['title'] for a in r.json]
        self.assertIn('Legacy Live Banner', titles)
        match = [a for a in r.json if a['title'] == 'Legacy Live Banner'][0]
        self.assertEqual(match['image_url'], 'https://cdn.example.com/legacy-live.png')
        self.assertEqual(match['target_audience'], 'customer')
        self.assertEqual(match['placement'], 'home_popup')

    def test_inline_impression_does_not_pollute_popup_cycle_and_feed_honors_caps(self):
        popup = self.create(title='Popup Only', placement='home_popup', priority=10)
        banner1 = self.create(title='Banner One', placement='home_banner', priority=20, per_user_cap=1)
        banner2 = self.create(title='Banner Two', placement='home_banner', priority=15)
        self.assertEqual(popup.status_code, 201)
        self.assertEqual(banner1.status_code, 201)
        self.assertEqual(banner2.status_code, 201)
        b1_id = banner1.json['uid']
        p_id = popup.json['uid']

        # Both banner ads are initially returned.
        feed1 = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner', user='customer1')
        self.assertEqual(feed1.status_code, 200)
        self.assertEqual([a['title'] for a in feed1.json], ['Banner One', 'Banner Two'])

        # Displaying banner1 increments its cap, but must NOT mark it in popup completed_ad_ids.
        disp = self.request(
            'POST',
            f'/advertisements/{b1_id}/events',
            user='customer1',
            body={'event': 'displayed', 'idempotency_key': 'b1_disp_1', 'workspace': 'customer'},
        )
        self.assertEqual(disp.status_code, 201)
        state = self.store.data[(ads.ADVERTISEMENT_USER_STATE, 'customer1__customer')]
        self.assertNotIn(b1_id, state.get('completed_ad_ids') or [])
        self.assertIsNone(state.get('last_ad_id'))

        # Popup active endpoint still returns the popup ad strictly.
        active_popup = self.request(
            'GET', '/advertisements/active?workspace=customer&placement=home_popup', user='customer1'
        )
        self.assertEqual(active_popup.status_code, 200)
        self.assertEqual(active_popup.json['uid'], p_id)

        # Feed honors per_user_cap on banner1 while keeping banner2 visible.
        feed2 = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner', user='customer1')
        self.assertEqual(feed2.status_code, 200)
        self.assertEqual([a['title'] for a in feed2.json], ['Banner Two'])

    def test_public_pincode_lookup_separates_district_and_division_for_577139(self):
        fake_response = [{
            'Status': 'Success',
            'PostOffice': [{
                'Name': 'Tarikere',
                'Block': 'Tarikere',
                'District': 'Chikkamagaluru',
                'Division': 'Mysore Division',
                'State': 'Karnataka',
            }],
        }]
        with patch.object(ads, '_fetch_pincode_json', return_value=fake_response):
            r = self.request('GET', '/locations/pincode/577139', user='customer1')
        self.assertEqual(r.status_code, 200)
        loc = r.json['localities'][0]
        self.assertEqual(loc['district'], 'Chikkamagaluru')
        self.assertEqual(loc['division'], 'Mysore Division')
        self.assertEqual(loc['state'], 'Karnataka')
        self.assertEqual(loc['pincode'], '577139')

        # Even if upstream mistakenly puts "Mysore Division" in District, never map it to district.
        bad_response = [{
            'Status': 'Success',
            'PostOffice': [{
                'Name': 'Tarikere',
                'Block': 'Tarikere',
                'District': 'Mysore Division',
                'Division': '',
                'State': 'Karnataka',
            }],
        }]
        with patch.object(ads, '_fetch_pincode_json', return_value=bad_response):
            r2 = self.request('GET', '/locations/pincode/577139', user='customer1')
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json['localities'][0]['district'], '')
        self.assertEqual(r2.json['localities'][0]['division'], 'Mysore Division')

    def test_all_audience_scrolling_ad_and_notifications(self):
        # Add a shop_owner role user to confirm vendor role alias resolution.
        self.store.data[(storage.USERS, 'owner_alias')] = {
            'role': 'shop_owner',
            'is_suspended': False,
            'notifications_enabled': True,
        }
        created = self.create(
            title='All Audience Scroll',
            target_audience='all',
            placement='scrolling_banner',
            destination_type='route',
            destination_value='/customer/advertisements',
        )
        self.assertEqual(created.status_code, 201)
        ad_id = created.json['uid']

        # Both customer (without GPS) and vendor receive the unrestricted 'all' scrolling ad.
        cust_feed = self.request('GET', '/advertisements/feed?workspace=customer&placement=scrolling_banner', user='customer1')
        vend_feed = self.request('GET', '/advertisements/feed?workspace=vendor&placement=scrolling_banner', user='vendor1')
        self.assertIn(ad_id, [a['uid'] for a in cust_feed.json])
        self.assertIn(ad_id, [a['uid'] for a in vend_feed.json])

        # Vendor account also receives a Customer-workspace inbox copy for 'all'
        # audience ads, and payloads include target_audience.
        vend_notif = self.store.data[(storage.NOTIFICATIONS, f'cust_ad_{ad_id}_1_vendor1')]
        cust_copy = self.store.data[(storage.NOTIFICATIONS, f'cust_ad_{ad_id}_1_customer_vendor1')]
        self.assertEqual(vend_notif['workspace_type'], 'vendor')
        self.assertEqual(vend_notif['target_audience'], 'all')
        self.assertEqual(cust_copy['workspace_type'], 'customer')
        self.assertEqual(cust_copy['target_audience'], 'all')
        self.assertEqual(cust_copy['deep_link'], '/customer/advertisements')

        # Restricted PIN-code ad filters out wrong PIN and allows matching PIN.
        pin_ad = self.create(
            title='PIN 577139 Only',
            target_audience='customer',
            placement='home_banner',
            target_pincode='577139',
        )
        self.assertEqual(pin_ad.status_code, 201)
        pin_id = pin_ad.json['uid']
        wrong = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=560001', user='customer1')
        right = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=577139', user='customer1')
        self.assertNotIn(pin_id, [a['uid'] for a in wrong.json])
        self.assertIn(pin_id, [a['uid'] for a in right.json])

        # Notifications created for customer, vendor, and shop_owner with full metadata.
        rev = created.json['revision']
        self.assertIn((storage.NOTIFICATIONS, f'cust_ad_{ad_id}_{rev}_customer1'), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f'cust_ad_{ad_id}_{rev}_vendor1'), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f'cust_ad_{ad_id}_{rev}_owner_alias'), self.store.data)
        cust_notif = self.store.data[(storage.NOTIFICATIONS, f'cust_ad_{ad_id}_{rev}_customer1')]
        self.assertEqual(cust_notif['advertisement_id'], ad_id)
        self.assertEqual(cust_notif['destination_type'], 'route')
        self.assertEqual(cust_notif['destination_value'], '/customer/advertisements')
        self.assertEqual(cust_notif['workspace_type'], 'customer')

    def test_location_targeting_toggle_and_explicit_null_clearing(self):
        created = self.create(
            title='Targeted Promo',
            placement='home_banner',
            target_audience='customer',
            location_targeting_enabled=True,
            target_state='Karnataka',
            target_district='Chikkamagaluru',
            target_city='Koppa',
            target_locality='Agalagandi',
            target_pincode='577139',
            target_lat=13.5,
            target_lng=75.3,
            target_radius_km=5.0,
            cta_label='Shop Now',
        )
        self.assertEqual(created.status_code, 201)
        ad_id = created.json['uid']

        # When ON, non-matching customer is excluded.
        miss = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=560001', user='customer1')
        self.assertNotIn(ad_id, [a['uid'] for a in miss.json])

        # Editing with OFF and explicit nulls clears all 8 targeting fields + cta_label.
        updated = self.request(
            'PUT',
            f'/admin/advertisements/{ad_id}',
            user='admin',
            body={
                'revision': created.json['revision'],
                'location_targeting_enabled': False,
                'target_state': None,
                'target_district': None,
                'target_city': None,
                'target_locality': None,
                'target_pincode': None,
                'target_lat': None,
                'target_lng': None,
                'target_radius_km': None,
                'cta_label': None,
            },
        )
        self.assertEqual(updated.status_code, 200)
        stored = self.store.data[(ads.ADVERTISEMENTS, ad_id)]
        self.assertIs(stored['location_targeting_enabled'], False)
        for field in (
            'target_state', 'target_district', 'target_city', 'target_locality',
            'target_pincode', 'target_lat', 'target_lng', 'target_radius_km', 'cta_label',
        ):
            self.assertIsNone(stored[field])

        # Now eligible without GPS or matching PIN.
        hit = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner', user='customer1')
        self.assertIn(ad_id, [a['uid'] for a in hit.json])

        # Stale legacy targeting fields are ignored when location_targeting_enabled is explicitly False.
        self.store.data[(ads.ADVERTISEMENTS, 'stale_disabled')] = {
            **self.content,
            'title': 'Stale Disabled',
            'placement': 'home_banner',
            'target_audience': 'customer',
            'approval_status': 'approved',
            'revision': 1,
            'location_targeting_enabled': False,
            'target_pincode': '999999',
        }
        stale_hit = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=560001', user='customer1')
        self.assertIn('stale_disabled', [a['uid'] for a in stale_hit.json])

        # Legacy record WITHOUT location_targeting_enabled but WITH target_pincode stays restricted.
        self.store.data[(ads.ADVERTISEMENTS, 'legacy_restricted')] = {
            **self.content,
            'title': 'Legacy Restricted',
            'placement': 'home_banner',
            'target_audience': 'customer',
            'approval_status': 'approved',
            'revision': 1,
            'target_pincode': '577139',
        }
        leg_miss = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=560001', user='customer1')
        leg_hit = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=577139', user='customer1')
        self.assertNotIn('legacy_restricted', [a['uid'] for a in leg_miss.json])
        self.assertIn('legacy_restricted', [a['uid'] for a in leg_hit.json])

        # Legacy record WITHOUT location_targeting_enabled and WITHOUT targeting fields stays unrestricted.
        self.store.data[(ads.ADVERTISEMENTS, 'legacy_open')] = {
            **self.content,
            'title': 'Legacy Open',
            'placement': 'home_banner',
            'target_audience': 'customer',
            'approval_status': 'approved',
            'revision': 1,
        }
        open_hit = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner', user='customer1')
        self.assertIn('legacy_open', [a['uid'] for a in open_hit.json])

    def test_targeting_modes_pincode_district_state_and_aliases(self):
        pin_ad = self.create(
            title='PIN Only Ad',
            placement='home_banner',
            target_audience='customer',
            location_targeting_enabled=True,
            location_targeting_mode='pincode',
            target_pincode='577139',
        )
        dist_ad = self.create(
            title='District Only Ad',
            placement='home_banner',
            target_audience='customer',
            location_targeting_enabled=True,
            location_targeting_mode='district',
            target_district='Chikkamagaluru',
            target_state='Karnataka',
        )
        state_ad = self.create(
            title='State Only Ad',
            placement='home_banner',
            target_audience='customer',
            location_targeting_enabled=True,
            location_targeting_mode='state',
            target_state='Karnataka',
        )
        self.assertEqual(pin_ad.status_code, 201)
        self.assertEqual(dist_ad.status_code, 201)
        self.assertEqual(state_ad.status_code, 201)

        # PIN mode matches without GPS/district/city/locality.
        r_pin = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=577139', user='customer1')
        self.assertIn(pin_ad.json['uid'], [a['uid'] for a in r_pin.json])
        r_pin_miss = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&pincode=560001', user='customer1')
        self.assertNotIn(pin_ad.json['uid'], [a['uid'] for a in r_pin_miss.json])

        # District mode matches both Chikkamagaluru and legacy alias Chickmagalur.
        r_dist = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&district=Chickmagalur&state=Karnataka', user='customer1')
        self.assertIn(dist_ad.json['uid'], [a['uid'] for a in r_dist.json])
        r_dist_miss = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&district=Bengaluru&state=Karnataka', user='customer1')
        self.assertNotIn(dist_ad.json['uid'], [a['uid'] for a in r_dist_miss.json])

        # State mode matches state without GPS.
        r_state = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&state=Karnataka', user='customer1')
        self.assertIn(state_ad.json['uid'], [a['uid'] for a in r_state.json])
        r_state_miss = self.request('GET', '/advertisements/feed?workspace=customer&placement=home_banner&state=Kerala', user='customer1')
        self.assertNotIn(state_ad.json['uid'], [a['uid'] for a in r_state_miss.json])

    def test_text_only_and_compact_advertisements(self):
        scroll = self.create(title='Text Scroll', placement='scrolling_banner', image_url=None, ad_type='promotional')
        self.assertEqual(scroll.status_code, 201)
        self.assertIsNone(scroll.json['image_url'])

        compact = self.create(
            title='Compact Deal',
            placement='home_banner',
            presentation_format='compact',
            ad_type='product',
            image_url=None,
        )
        self.assertEqual(compact.status_code, 201)
        self.assertEqual(compact.json['presentation_format'], 'compact')

        greeting = self.create(title='Festival Note', placement='home_banner', ad_type='greeting', image_url=None)
        self.assertEqual(greeting.status_code, 201)

        # Standard product home_banner still requires an image.
        req_img = self.create(title='Needs Image', placement='home_banner', presentation_format='standard', ad_type='product', image_url=None)
        self.assertEqual(req_img.status_code, 422)

    def test_mode_specific_location_validation_and_stale_field_clearing(self):
        # PINCODE mode rejects invalid PINs and clears irrelevant fields.
        self.assertEqual(
            self.create(title='Bad Pin', location_targeting_enabled=True, location_targeting_mode='pincode', target_pincode='5771').status_code,
            422,
        )
        pin_ok = self.create(
            title='Valid Pin',
            location_targeting_enabled=True,
            location_targeting_mode='pincode',
            target_pincode='577139',
            target_state='Karnataka',
            target_district='Mysuru',
            target_city='Old City',
            target_locality='Old Locality',
            target_lat=13.5,
            target_lng=75.5,
            target_radius_km=10,
        )
        self.assertEqual(pin_ok.status_code, 201)
        self.assertEqual(pin_ok.json['target_pincode'], '577139')
        self.assertIsNone(pin_ok.json['target_state'])
        self.assertIsNone(pin_ok.json['target_district'])
        self.assertIsNone(pin_ok.json['target_lat'])

        # DISTRICT mode requires both state and district.
        self.assertEqual(
            self.create(title='Missing Dist', location_targeting_enabled=True, location_targeting_mode='district', target_state='Karnataka').status_code,
            422,
        )
        self.assertEqual(
            self.create(title='Missing State', location_targeting_enabled=True, location_targeting_mode='district', target_district='Mysuru').status_code,
            422,
        )
        dist_ok = self.create(
            title='Valid Dist',
            location_targeting_enabled=True,
            location_targeting_mode='district',
            target_state='Karnataka',
            target_district='Chikkamagaluru',
            target_pincode='577139',
        )
        self.assertEqual(dist_ok.status_code, 201)
        self.assertIsNone(dist_ok.json['target_pincode'])

        # STATE mode requires state and clears district/pincode.
        self.assertEqual(
            self.create(title='No State', location_targeting_enabled=True, location_targeting_mode='state').status_code,
            422,
        )
        state_ok = self.create(
            title='Valid State',
            location_targeting_enabled=True,
            location_targeting_mode='state',
            target_state='Karnataka',
            target_district='Mysuru',
            target_pincode='577139',
        )
        self.assertEqual(state_ok.status_code, 201)
        self.assertIsNone(state_ok.json['target_district'])
        self.assertIsNone(state_ok.json['target_pincode'])

        # RADIUS mode requires lat, lng, and radius_km.
        self.assertEqual(
            self.create(title='Incomplete Radius', location_targeting_enabled=True, location_targeting_mode='radius', target_lat=13.5).status_code,
            422,
        )
        rad_ok = self.create(
            title='Valid Radius',
            location_targeting_enabled=True,
            location_targeting_mode='radius',
            target_lat=13.5,
            target_lng=75.5,
            target_radius_km=10,
            target_state='Karnataka',
            target_pincode='577139',
        )
        self.assertEqual(rad_ok.status_code, 201)
        self.assertIsNone(rad_ok.json['target_state'])
        self.assertIsNone(rad_ok.json['target_pincode'])

        # Disabled targeting clears all stale target_* fields.
        disabled = self.create(
            title='Disabled Clear',
            location_targeting_enabled=False,
            location_targeting_mode='none',
            target_pincode='577139',
            target_state='Karnataka',
            target_district='Mysuru',
            target_lat=13.5,
            target_lng=75.5,
            target_radius_km=10,
        )
        self.assertEqual(disabled.status_code, 201)
        self.assertIsNone(disabled.json['target_pincode'])
        self.assertIsNone(disabled.json['target_state'])
        self.assertIsNone(disabled.json['target_district'])
        self.assertIsNone(disabled.json['target_lat'])


if __name__ == '__main__':
    unittest.main()
