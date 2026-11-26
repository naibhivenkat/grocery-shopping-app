"""Shop approvals against strict transaction mocks, without live mutations."""
import copy
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from flask import Flask

import auth_utils
import db as storage
from routes import shop_applications as apps
from test_khata import Store
from scripts.migrate_global_shop_schema import migrate_global_shop_schema


class ShopApplicationsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.data = {
            (storage.USERS, 'customer'): {'role': 'customer', 'full_name': 'Customer'},
            (storage.USERS, 'other'): {'role': 'customer'},
            (storage.USERS, 'vendor'): {'role': 'vendor', 'shop_name': 'Existing'},
            (storage.USERS, 'admin'): {'role': 'admin'},
            (storage.USERS, 'super'): {'role': 'super_admin'},
            (storage.CITIES, 'city'): {'name': 'City', 'is_active': True},
        }
        self.app = Flask(__name__)
        self.app.config['TESTING'] = True
        self.app.register_blueprint(apps.shop_applications_bp)
        for item in (patch.object(storage, 'doc', self.store.doc),
                     patch.object(apps, 'doc', self.store.doc), patch.object(apps, 'col', self.store.col),
                     patch.object(apps, 'db', lambda: self.store),
                     patch.object(apps.firestore, 'transactional', self.store.transactional),
                     patch.object(auth_utils, 'decode_token', lambda token: {'sub': token, 'role': 'admin'})):
            item.start()
            self.addCleanup(item.stop)
        self.client = self.app.test_client()
        self.content = {'shop_name': 'New Shop', 'address': 'Street', 'phone': '1234567890', 'city_id': 'city'}

    def request(self, method, path, body=None, user='customer'):
        return self.client.open(path, method=method, json=body,
                                headers={'Authorization': 'Bearer ' + user} if user else {})

    def apply(self, content=None, user='customer'):
        return self.request('POST', '/shop-applications', self.content if content is None else content, user)

    def decide(self, decision='approved', revision=1, reason=None, user='admin'):
        return self.request('POST', '/admin/shop-applications/customer/decision',
                            {'decision': decision, 'revision': revision, 'reason': reason}, user)

    def count(self, collection):
        return sum(name == collection for name, _ in self.store.data)

    def test_submission_pending_replay_and_private_read(self):
        self.assertIsNone(self.request('GET', '/shop-applications/mine').json)
        self.assertEqual(self.apply().status_code, 201)
        self.assertEqual(self.apply().status_code, 200)
        self.assertEqual(self.count(apps.APPLICATIONS), 1)
        self.assertEqual(self.count(storage.AUDIT_LOGS), 1)
        self.assertEqual(self.store.data[(storage.USERS, 'customer')]['role'], 'customer')
        self.assertEqual(self.request('GET', '/shop-applications/mine').json['status'], 'pending')
        self.assertIsNone(self.request('GET', '/shop-applications/mine', user='other').json)
        before = copy.deepcopy(self.store.data)
        self.assertEqual(self.apply({**self.content, 'shop_name': 'Changed'}).status_code, 409)
        self.assertEqual(self.store.data, before)

    def test_approval_preserves_account_and_is_idempotent(self):
        self.apply()
        with patch.object(apps, 'deliver_push') as push:
            response = self.decide()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.decide().json, response.json)
            self.assertEqual(push.call_args_list[0].args[0]['type'], 'shop_application_approved')
            self.assertIsNone(push.call_args_list[1].args[0])
        user = self.store.data[(storage.USERS, 'customer')]
        self.assertEqual(user['role'], 'vendor')
        self.assertEqual(user['shop_address'], 'Street')
        self.assertEqual(user['full_name'], 'Customer')
        self.assertEqual(user['shop_approval_status'], 'approved')
        self.assertEqual(self.count(storage.NOTIFICATIONS), 1)
        self.assertEqual(self.apply().json['status'], 'approved')
        self.assertEqual(self.count(storage.AUDIT_LOGS), 2)

    def test_rejection_resubmission_and_stale_revision(self):
        self.apply()
        self.assertEqual(self.decide('rejected').status_code, 422)
        self.assertEqual(self.decide('rejected', reason='Missing details').status_code, 200)
        self.assertEqual(self.store.data[(storage.USERS, 'customer')]['role'], 'customer')
        self.assertEqual(self.decide('rejected', reason='Missing details').status_code, 200)
        self.assertEqual(self.decide().status_code, 409)
        response = self.apply({**self.content, 'address': 'New Street'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json['revision'], 2)
        before = copy.deepcopy(self.store.data)
        self.assertEqual(self.decide(revision=1).status_code, 409)
        self.assertEqual(self.store.data, before)
        self.assertEqual(self.decide(revision=2, user='super').status_code, 200)

    def test_roles_suspension_and_existing_vendors(self):
        self.assertEqual(self.apply(user=None).status_code, 401)
        self.assertEqual(self.apply(user='admin').status_code, 403)
        before = copy.deepcopy(self.store.data[(storage.USERS, 'vendor')])
        self.assertEqual(self.apply(user='vendor').status_code, 409)
        self.assertEqual(self.store.data[(storage.USERS, 'vendor')], before)
        self.store.data[(storage.USERS, 'customer')]['is_suspended'] = True
        self.assertEqual(self.apply().status_code, 403)
        self.store.data[(storage.USERS, 'customer')]['is_suspended'] = False
        self.apply()
        self.store.data[(storage.USERS, 'customer')]['role'] = 'vendor'
        self.assertEqual(self.decide().status_code, 409)

    def test_concurrent_approval_is_single_effect(self):
        self.apply()
        def approve(_):
            with self.app.test_client() as client:
                return client.post('/admin/shop-applications/customer/decision',
                                   json={'decision': 'approved', 'revision': 1},
                                   headers={'Authorization': 'Bearer admin'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(approve, range(2))), [200, 200])
        self.assertEqual(self.count(storage.NOTIFICATIONS), 1)
        self.assertEqual(self.count(storage.AUDIT_LOGS), 2)

    def test_gps_submission_inside_service_area_covered(self):
        self.store.data[(storage.CITIES, 'bengaluru')] = {
            'name': 'Bengaluru',
            'latitude': 12.9716,
            'longitude': 77.5946,
            'radius_km': 50.0,
            'is_active': True,
        }
        gps_payload = {
            'shop_name': 'Indiranagar Fruits',
            'address': '100ft Road, Indiranagar',
            'phone': '9876543210',
            'latitude': 12.9783,
            'longitude': 77.6408,
            'locality': 'Indiranagar, Bengaluru',
        }
        response = self.apply(gps_payload)
        self.assertEqual(response.status_code, 201)
        data = response.json
        self.assertEqual(data['status'], 'pending')
        self.assertEqual(data['coverage_status'], 'covered')
        self.assertEqual(data['city_id'], 'bengaluru')
        self.assertEqual(data['service_area_name'], 'Bengaluru')
        self.assertEqual(data['latitude'], 12.9783)
        self.assertEqual(data['longitude'], 77.6408)

        # Approve and verify coordinates propagated to vendor profile
        approval_res = self.decide('approved', revision=1)
        self.assertEqual(approval_res.status_code, 200)
        vendor_user = self.store.data[(storage.USERS, 'customer')]
        self.assertEqual(vendor_user['role'], 'vendor')
        self.assertEqual(vendor_user['coverage_status'], 'covered')
        self.assertEqual(vendor_user['latitude'], 12.9783)
        self.assertEqual(vendor_user['longitude'], 77.6408)

    def test_gps_outside_service_area_accepted_with_coverage_pending(self):
        # Global Registration Principle: Accept registration outside coverage with 'coverage_pending'
        self.store.data[(storage.CITIES, 'bengaluru')] = {
            'name': 'Bengaluru',
            'latitude': 12.9716,
            'longitude': 77.5946,
            'radius_km': 30.0,
            'is_active': True,
        }
        delhi_payload = {
            'shop_name': 'Delhi Spices',
            'address': 'Connaught Place',
            'phone': '9876543210',
            'latitude': 28.6139,
            'longitude': 77.2090,
            'locality': 'New Delhi',
            'country': 'India',
            'country_iso': 'IN',
        }
        response = self.apply(delhi_payload)
        self.assertEqual(response.status_code, 201)
        data = response.json
        self.assertEqual(data['status'], 'pending')
        self.assertEqual(data['coverage_status'], 'coverage_pending')
        self.assertIsNone(data.get('service_area_name'))

        # Admin approval should succeed even for coverage_pending
        approval_res = self.decide('approved', revision=1)
        self.assertEqual(approval_res.status_code, 200)
        vendor_user = self.store.data[(storage.USERS, 'customer')]
        self.assertEqual(vendor_user['role'], 'vendor')
        self.assertEqual(vendor_user['coverage_status'], 'coverage_pending')

    def test_valid_indian_shop_application_full_hierarchy(self):
        payload = {
            'shop_name': 'Mysore Silk & Sarees',
            'category': 'clothing',
            'business_type': 'retail',
            'description': 'Traditional silk sarees and fabrics',
            'owner_name': 'Ramesh Kumar',
            'phone': '+91 9876543210',
            'country_code': '+91',
            'email': 'ramesh@example.com',
            'country': 'India',
            'country_iso': 'IN',
            'state': 'Karnataka',
            'district': 'Mysuru',
            'taluk': 'Mysuru Taluk',
            'city': 'Mysuru',
            'locality': 'Devaraja Market',
            'street': 'Sayyaji Rao Road',
            'building': 'Shop #42',
            'landmark': 'Near Dufferin Clock Tower',
            'postal_code': '570001',
            'address': 'Shop #42, Sayyaji Rao Road, Devaraja Market, Mysuru, Karnataka 570001',
            'gstin': '29ABCDE1234F1Z5',
            'latitude': 12.3052,
            'longitude': 76.6552,
            'location_source': 'map_pin_confirmed',
            'location_confirmed': True,
            'accuracy': 12.5,
            'opening_time': '09:30',
            'closing_time': '21:00',
            'working_days': ['mon', 'tue', 'wed', 'thu', 'fri', 'sat'],
            'delivery_available': True,
            'pickup_available': True,
            'delivery_radius_km': 10.0,
        }
        res = self.apply(payload)
        self.assertEqual(res.status_code, 201)
        data = res.json
        self.assertEqual(data['shop_name'], 'Mysore Silk & Sarees')
        self.assertEqual(data['country_iso'], 'IN')
        self.assertEqual(data['district'], 'Mysuru')
        self.assertEqual(data['taluk'], 'Mysuru Taluk')
        self.assertEqual(data['gstin'], '29ABCDE1234F1Z5')
        self.assertEqual(data['delivery_available'], True)
        self.assertEqual(data['coverage_status'], 'coverage_pending')

    def test_valid_international_shop_no_district(self):
        payload = {
            'shop_name': 'Dubai Gold & Perfumes',
            'category': 'cosmetics',
            'business_type': 'retail',
            'owner_name': 'Tariq Al-Mansoor',
            'phone': '+971 50 1234567',
            'country_code': '+971',
            'email': 'tariq@dubaiperfumes.ae',
            'country': 'United Arab Emirates',
            'country_iso': 'AE',
            'state': 'Dubai',
            'city': 'Dubai',
            'locality': 'Deira',
            'street': 'Al Sabkha Road',
            'building': 'Gold Souk Bldg 12',
            'address': 'Gold Souk Bldg 12, Al Sabkha Road, Deira, Dubai, UAE',
            'latitude': 25.2697,
            'longitude': 55.3005,
            'location_source': 'gps_device',
            'location_confirmed': True,
        }
        res = self.apply(payload)
        self.assertEqual(res.status_code, 201)
        data = res.json
        self.assertEqual(data['country_iso'], 'AE')
        self.assertNotIn('district', data)
        self.assertEqual(data['coverage_status'], 'coverage_pending')

    def test_country_without_postal_code(self):
        payload = {
            'shop_name': 'Accra Artisans',
            'address': 'High Street, Central Accra, Ghana',
            'phone': '+233 24 1234567',
            'country': 'Ghana',
            'country_iso': 'GH',
            'city': 'Accra',
            'latitude': 5.5560,
            'longitude': -0.1969,
        }
        res = self.apply(payload)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json['country_iso'], 'GH')

    def test_invalid_country_iso_rejected(self):
        bad_iso = {
            'shop_name': 'Bad ISO Shop',
            'address': 'Some Street',
            'phone': '9876543210',
            'latitude': 12.97,
            'longitude': 77.59,
            'country_iso': 'IND',  # 3 letters invalid
        }
        self.assertEqual(self.apply(bad_iso).status_code, 422)

    def test_invalid_phone_format_rejected(self):
        bad_phone = {
            'shop_name': 'Bad Phone Shop',
            'address': 'Some Street',
            'phone': '123',  # too short
            'latitude': 12.97,
            'longitude': 77.59,
        }
        self.assertEqual(self.apply(bad_phone).status_code, 422)

    def test_invalid_email_format_rejected(self):
        bad_email = {
            'shop_name': 'Bad Email Shop',
            'address': 'Some Street',
            'phone': '9876543210',
            'email': 'not-an-email',
            'latitude': 12.97,
            'longitude': 77.59,
        }
        self.assertEqual(self.apply(bad_email).status_code, 422)

    def test_unconfirmed_location_rejected(self):
        unconfirmed = {
            'shop_name': 'Unconfirmed Shop',
            'address': 'Some Street',
            'phone': '9876543210',
            'latitude': 12.97,
            'longitude': 77.59,
            'location_confirmed': False,
        }
        self.assertEqual(self.apply(unconfirmed).status_code, 422)

    def test_invalid_location_source_rejected(self):
        bad_source = {
            'shop_name': 'Bad Source Shop',
            'address': 'Some Street',
            'phone': '9876543210',
            'latitude': 12.97,
            'longitude': 77.59,
            'location_source': 'untrusted_hack',
        }
        self.assertEqual(self.apply(bad_source).status_code, 422)

    def test_gps_coordinate_bounds_validation(self):
        bad_lat = {
            'shop_name': 'Bad Lat Shop',
            'address': 'Some Road',
            'phone': '9876543210',
            'latitude': 95.0,
            'longitude': 77.59,
        }
        self.assertEqual(self.apply(bad_lat).status_code, 422)

        bad_lng = {
            'shop_name': 'Bad Lng Shop',
            'address': 'Some Road',
            'phone': '9876543210',
            'latitude': 12.97,
            'longitude': 195.0,
        }
        self.assertEqual(self.apply(bad_lng).status_code, 422)

        missing_coords_and_city = {
            'shop_name': 'No Location Shop',
            'address': 'Some Road',
            'phone': '9876543210',
        }
        self.assertEqual(self.apply(missing_coords_and_city).status_code, 422)

    def test_migration_schema_backfill_idempotent(self):
        # Prepopulate old application and old vendor lacking global fields
        self.store.data[(apps.APPLICATIONS, 'legacy_app')] = {
            'shop_name': 'Legacy Shop',
            'address': 'Old Address',
            'phone': '9876543210',
            'city_id': 'city',
        }
        self.store.data[(storage.USERS, 'legacy_vendor')] = {
            'role': 'vendor',
            'shop_name': 'Legacy Vendor',
            'address': 'Old Address',
            'city_id': 'city',
        }
        stats = migrate_global_shop_schema(
            dry_run=False,
            col_fn=self.store.col,
            doc_fn=self.store.doc,
        )
        self.assertEqual(stats['applications_updated'], 1)
        self.assertEqual(stats['vendors_updated'], 2)

        migrated_app = self.store.data[(apps.APPLICATIONS, 'legacy_app')]
        self.assertEqual(migrated_app['coverage_status'], 'covered')
        self.assertEqual(migrated_app['country_iso'], 'IN')
        self.assertEqual(migrated_app['country'], 'India')

        migrated_vendor = self.store.data[(storage.USERS, 'legacy_vendor')]
        self.assertEqual(migrated_vendor['coverage_status'], 'covered')
        self.assertEqual(migrated_vendor['country_iso'], 'IN')

        # Running again is idempotent (0 updates)
        stats2 = migrate_global_shop_schema(
            dry_run=False,
            col_fn=self.store.col,
            doc_fn=self.store.doc,
        )
        self.assertEqual(stats2['applications_updated'], 0)
        self.assertEqual(stats2['vendors_updated'], 0)


if __name__ == '__main__':
    unittest.main()
