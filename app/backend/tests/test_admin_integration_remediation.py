"""Integration tests for admin vendor listing, service providers, Khata monitoring and recent orders."""
import copy
import unittest
from unittest.mock import patch
from flask import Flask

import auth_utils
import db as storage
from routes import admin, khata, shop_applications
from test_khata import Ref, Query
from test_core_routes import CoreStore


class AdminIntegrationRemediationTests(unittest.TestCase):
    def setUp(self):
        self.store = CoreStore()
        self.store.data = {
            (storage.USERS, "admin"): {
                "role": "admin",
                "email": "admin@example.test",
                "full_name": "Admin User",
            },
            (storage.USERS, "customer_1"): {
                "role": "customer",
                "email": "cust1@example.test",
                "full_name": "Ravi Kumar",
                "phone": "+919876543210",
            },
            (storage.USERS, "vendor_1"): {
                "role": "vendor",
                "email": "vendor1@example.test",
                "phone": "+919123456780",
                "full_name": "Suresh Raina",
                "shop_name": "Raina Supermarket",
                "shop_address": "123 Market Rd",
                "city": "Bengaluru",
                "state": "Karnataka",
                "country": "India",
                "postal_code": "560001",
                "latitude": 12.9716,
                "longitude": 77.5946,
                "coverage_status": "covered",
                "is_suspended": False,
            },
            (storage.USERS, "vendor_legacy"): {
                "role": "shop_owner",
                "email": "legacy@example.test",
                "phone": "+919123456781",
                "full_name": "Legacy Merchant",
                "shop_name": "Old Corner Store",
                "is_suspended": True,
            },
            (storage.USERS, "service_1"): {
                "role": "service",
                "email": "service1@example.test",
                "phone": "+919988776655",
                "full_name": "Anil Plumber",
                "city_id": "bengaluru",
                "is_suspended": False,
            },
            ("provider_profiles", "service_1"): {
                "service_category_ids": ["plumbing", "repairs"],
                "location": "Bengaluru South",
                "is_active": True,
            },
            (storage.CUSTOMER_ORDERS, "order_1"): {
                "customer_id": "customer_1",
                "vendor_id": "vendor_1",
                "vendor_name": "Raina Supermarket",
                "item_name": "Rice 5kg",
                "quantity": 1,
                "total_price": 250,
                "status": "delivered",
                "payment_method": "upi",
                "created_at": "2026-11-26T10:00:00Z",
            },
            (storage.KHATA_LEDGERS, "ledger_1"): {
                "vendor_id": "vendor_1",
                "customer_id": "customer_1",
                "balance": 150.0,
                "total_credit": 500.0,
                "total_debit": 350.0,
                "status": "active",
                "created_at": "2026-11-20T10:00:00Z",
                "updated_at": "2026-11-26T10:00:00Z",
            },
            (storage.KHATA_TRANSACTIONS, "txn_1"): {
                "ledger_id": "ledger_1",
                "vendor_id": "vendor_1",
                "customer_id": "customer_1",
                "type": "credit",
                "amount": 150.0,
                "balance_after": 150.0,
                "description": "Weekly milk & bread",
                "status": "confirmed",
                "recorded_by": "vendor_1",
                "receipt_number": "REC-202611-0001",
                "created_at": "2026-11-26T10:05:00Z",
            },
        }

        self.app = Flask(__name__)
        self.app.config["TESTING"] = True
        self.app.register_blueprint(admin.admin_bp)
        self.app.register_blueprint(khata.khata_bp)
        self.app.register_blueprint(shop_applications.shop_applications_bp)

        def set_ref(ref, data, merge=False):
            ref.store.data[ref.key] = {
                **ref.store.data.get(ref.key, {}),
                **copy.deepcopy(data),
            } if merge else copy.deepcopy(data)

        patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(auth_utils, "decode_token", lambda token: {"sub": token, "role": "admin" if token == "admin" else "customer"}),
            patch.object(admin, "log_admin_action", lambda *args, **kwargs: None),
            patch.object(Ref, "set", set_ref, create=True),
            patch.object(Ref, "update", lambda ref, data: set_ref(ref, data, True), create=True),
            patch.object(Query, "_client", property(lambda query: query.store), create=True),
            patch.object(CoreStore, "batch", lambda store: store.transaction(), create=True),
        ]
        for module in (admin, khata, shop_applications):
            patches += [
                patch.object(module, "col", self.store.col),
                patch.object(module, "doc", self.store.doc),
                patch.object(module, "db", lambda: self.store),
                patch.object(module.firestore, "transactional", self.store.transactional),
            ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        self.client = self.app.test_client()

    def call(self, path, body=None, method="GET", user="admin"):
        return self.client.open(
            path,
            json=body,
            method=method,
            headers={"Authorization": f"Bearer {user}"},
        )

    # 1. Vendors listing and search
    def test_vendor_listing_returns_all_vendors_and_legacy_roles(self):
        res = self.call("/admin/vendors")
        self.assertEqual(res.status_code, 200)
        vendors = res.json
        uids = [v["uid"] for v in vendors]
        self.assertIn("vendor_1", uids)
        self.assertIn("vendor_legacy", uids)

    def test_vendor_search_by_name_phone_shop_name(self):
        # Search by shop name
        res = self.call("/admin/vendors?search=Raina")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json), 1)
        self.assertEqual(res.json[0]["uid"], "vendor_1")

        # Search by phone
        res = self.call("/admin/vendors?search=9123456780")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json), 1)
        self.assertEqual(res.json[0]["uid"], "vendor_1")

        # Search by full name
        res = self.call("/admin/vendors?search=Suresh")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json), 1)
        self.assertEqual(res.json[0]["uid"], "vendor_1")

    def test_vendor_status_filtering(self):
        # Active only
        res = self.call("/admin/vendors?status=active")
        self.assertEqual(res.status_code, 200)
        uids = [v["uid"] for v in res.json]
        self.assertIn("vendor_1", uids)
        self.assertNotIn("vendor_legacy", uids)

        # Suspended only
        res = self.call("/admin/vendors?status=suspended")
        self.assertEqual(res.status_code, 200)
        uids = [v["uid"] for v in res.json]
        self.assertIn("vendor_legacy", uids)
        self.assertNotIn("vendor_1", uids)

    def test_vendor_detail_returns_complete_fields(self):
        res = self.call("/admin/vendors/vendor_1")
        self.assertEqual(res.status_code, 200)
        v = res.json
        self.assertEqual(v["uid"], "vendor_1")
        self.assertEqual(v["shop_name"], "Raina Supermarket")
        self.assertEqual(v["city"], "Bengaluru")
        self.assertEqual(v["state"], "Karnataka")
        self.assertEqual(v["country"], "India")
        self.assertEqual(v["postal_code"], "560001")
        self.assertEqual(v["latitude"], 12.9716)
        self.assertEqual(v["coverage_status"], "covered")

    # 2. Recent orders customer name
    def test_recent_orders_includes_customer_name(self):
        res = self.call("/admin/recent-orders")
        self.assertEqual(res.status_code, 200)
        orders = res.json
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["customer_id"], "customer_1")
        self.assertEqual(orders[0]["customer_name"], "Ravi Kumar")

    # 3. Service provider management
    def test_service_provider_list_and_detail(self):
        res = self.call("/admin/service-providers")
        self.assertEqual(res.status_code, 200)
        providers = res.json
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0]["uid"], "service_1")
        self.assertEqual(providers[0]["full_name"], "Anil Plumber")
        self.assertIn("plumbing", providers[0]["service_category_ids"])

        detail = self.call("/admin/service-providers/service_1")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json["full_name"], "Anil Plumber")

    def test_service_provider_status_toggle(self):
        res = self.call("/admin/service-providers/service_1/status", {"is_suspended": True}, method="PUT")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(self.store.data[(storage.USERS, "service_1")]["is_suspended"])

    # 4. Khata admin monitoring
    def test_khata_admin_ledgers_and_transactions(self):
        res = self.call("/admin/khata/ledgers")
        self.assertEqual(res.status_code, 200)
        ledgers = res.json
        self.assertEqual(len(ledgers), 1)
        self.assertEqual(ledgers[0]["id"], "ledger_1")
        self.assertEqual(ledgers[0]["vendor_name"], "Raina Supermarket")
        self.assertEqual(ledgers[0]["customer_name"], "Ravi Kumar")
        self.assertEqual(ledgers[0]["balance"], 150.0)

        txns = self.call("/admin/khata/ledgers/ledger_1/transactions")
        self.assertEqual(txns.status_code, 200)
        self.assertEqual(len(txns.json), 1)
        self.assertEqual(txns.json[0]["receipt_number"], "REC-202611-0001")
        self.assertEqual(txns.json[0]["amount"], 150.0)

    # 5. Notifications targeting service role
    def test_notification_targeting_service(self):
        res = self.call(
            "/admin/notifications/send",
            {"title": "Tools Safety Notice", "message": "Important safety update", "target": "service"},
            method="POST",
        )
        self.assertEqual(res.status_code, 200)
        notifs = [val for (col, _), val in self.store.data.items() if col == storage.NOTIFICATIONS]
        self.assertEqual(len(notifs), 1)
        self.assertEqual(notifs[0]["user_id"], "service_1")

    # 6. Unauthorized non-admin access rejection
    def test_non_admin_cannot_access_admin_endpoints(self):
        for path in (
            "/admin/vendors",
            "/admin/service-providers",
            "/admin/khata/ledgers",
            "/admin/recent-orders",
        ):
            res = self.call(path, user="customer_1")
            self.assertEqual(res.status_code, 403)


if __name__ == "__main__":
    unittest.main()
