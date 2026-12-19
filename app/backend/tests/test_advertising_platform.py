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


if __name__ == '__main__':
    unittest.main()
