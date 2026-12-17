"""Regression tests for Stage 1 user-bug remediation (A1, A2, A4, C1, D1, E1, F1, G1, H1, I1)."""
import io
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

import main
import db as storage
from auth_utils import create_token
from test_core_routes import CoreStore
from test_khata import Ref, Query
from routes.discounts import evaluate_promotion, rules as discount_rules
from notification_delivery import deliver_push, notification_data
import routes.auth as auth_route
import routes.billing as billing_route
import routes.chat as chat_route
import routes.vendors as vendors_route
import routes.shops as shops_route
import routes.media as media_route
import routes.admin as admin_route
import routes.advertisements as ads_route
import routes.inventory as inventory_route
import routes.razorpay_api as razorpay_route
import routes.product_import as import_route


def _make_png(width=120, height=120, color=(40, 120, 200)):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


class UserBugRemediationBackendTests(unittest.TestCase):
    def setUp(self):
        self.store = CoreStore()
        self.store.data = {
            (storage.USERS, "cust1"): {"role": "customer", "email": "cust1@example.com", "full_name": "Cust One", "is_suspended": False},
            (storage.USERS, "cust2"): {"role": "customer", "email": "cust2@example.com", "full_name": "Cust Two", "is_suspended": False},
            (storage.USERS, "vend1"): {
                "role": "vendor", "email": "vend1@example.com", "full_name": "Vend One",
                "shop_name": "Idly Express", "is_suspended": False,
            },
            (storage.USERS, "admin1"): {"role": "admin", "email": "admin1@example.com", "full_name": "Admin", "is_suspended": False},
            (storage.SHOP_ITEMS, "idly1"): {
                "vendor_id": "vend1", "name": "Idly", "price": 8.0, "stock_quantity": 50,
                "track_stock": True, "is_available": True, "category": "Food",
            },
        }
        import copy
        import auth_utils
        def _ref_update(ref, data):
            cur = dict(ref.store.data.get(ref.key) or {})
            cur.update(copy.deepcopy(data))
            ref.store.data[ref.key] = cur

        self.patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(storage, "col", self.store.col),
            patch.object(storage, "db", lambda: self.store),
            patch.object(auth_utils, "col", self.store.col),
            patch.object(Query, "limit", lambda q, n: q, create=True),
            patch.object(Ref, "set", lambda ref, data: ref.store.data.__setitem__(ref.key, copy.deepcopy(data)), create=True),
            patch.object(Ref, "update", _ref_update, create=True),
        ]
        for mod in (
            auth_route, billing_route, chat_route, vendors_route, shops_route,
            media_route, admin_route, ads_route, inventory_route, razorpay_route, import_route,
        ):
            for attr, val in (("doc", self.store.doc), ("col", self.store.col), ("db", lambda: self.store)):
                if hasattr(mod, attr):
                    self.patches.append(patch.object(mod, attr, val))
            if hasattr(mod, "firestore"):
                self.patches.append(patch.object(mod.firestore, "transactional", self.store.transactional))
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = main.app.test_client()

    def _seed(self, collection, doc_id, data):
        self.store.data[(collection, doc_id)] = data

    def tearDown(self):
        pass

    def _headers(self, uid, role):
        return {"Authorization": f"Bearer {create_token(uid, role)}"}

    def test_a1_bulk_lifecycle_actions_preserves_mixed_stages_and_is_atomic(self):
        self._seed(storage.CUSTOMER_ORDERS, "ord1", {
            "customer_id": "cust1", "vendor_id": "vend1", "item_id": "idly1",
            "quantity": 1, "total_price": 8.0, "status": "pending",
            "payment_method": "cash", "payment_status": "pending",
        })
        self._seed(storage.CUSTOMER_ORDERS, "ord2", {
            "customer_id": "cust1", "vendor_id": "vend1", "item_id": "idly1",
            "quantity": 1, "total_price": 8.0, "status": "confirmed",
            "lifecycle": {"stage": "accepted", "revision": 1, "actor_id": "vend1"},
            "payment_method": "cash", "payment_status": "pending",
        })
        res = self.client.post(
            "/vendors/orders/bulk-lifecycle-actions",
            json={"order_ids": ["ord1", "ord2"], "action": "advance", "request_id": "bulk-1"},
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["count"], 2)
        stages = {u["order_id"]: u["lifecycle"]["stage"] for u in body["updated"]}
        self.assertEqual(stages, {"ord1": "accepted", "ord2": "preparing"})
        # Idempotent replay
        replay = self.client.post(
            "/vendors/orders/bulk-lifecycle-actions",
            json={"order_ids": ["ord1", "ord2"], "action": "advance", "request_id": "bulk-1"},
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(replay.status_code, 200)

    def test_a2_customer_cancellation_blocked_after_start_preparing(self):
        self._seed(storage.CUSTOMER_ORDERS, "ord_prep", {
            "customer_id": "cust1", "vendor_id": "vend1", "item_id": "idly1",
            "quantity": 1, "total_price": 8.0, "status": "confirmed",
            "lifecycle": {"stage": "preparing", "revision": 2},
            "payment_method": "cash", "payment_status": "pending",
        })
        res = self.client.post("/orders/ord_prep/cancel", headers=self._headers("cust1", "customer"))
        self.assertEqual(res.status_code, 409)
        self.assertIn("preparation", res.get_json()["detail"].lower())

        # Before preparing (accepted) is still cancellable
        self._seed(storage.CUSTOMER_ORDERS, "ord_acc", {
            "customer_id": "cust1", "vendor_id": "vend1", "item_id": "idly1",
            "quantity": 1, "total_price": 8.0, "status": "confirmed",
            "lifecycle": {"stage": "accepted", "revision": 1},
            "payment_method": "cash", "payment_status": "pending",
        })
        ok = self.client.post("/orders/ord_acc/cancel", headers=self._headers("cust1", "customer"))
        self.assertEqual(ok.status_code, 200)
        # D1: vendor notification on customer cancellation has workspace_type='vendor'
        vendor_notifs = [v for (c, _), v in self.store.data.items() if c == storage.NOTIFICATIONS and v.get("user_id") == "vend1"]
        self.assertTrue(any(n.get("workspace_type") == "vendor" for n in vendor_notifs))

    def test_a4_walkin_bill_recalculates_totals_and_rejects_tampered_total(self):
        bad = self.client.post(
            "/bills",
            json={
                "customer_name": "Walk-in",
                "items": [{"name": "Idly", "quantity": 2, "rate": 8.0}],
                "grand_total": 1.0,
            },
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(bad.status_code, 422)

        ok = self.client.post(
            "/bills",
            json={
                "customer_name": "Walk-in",
                "items": [{"name": "Idly", "quantity": 2, "rate": 8.0}],
                "tax": 1.0,
                "delivery_charge": 2.0,
                "discount": 3.0,
            },
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.get_json()["subtotal"], 16.0)
        self.assertEqual(ok.get_json()["grand_total"], 16.0)

    def test_c1_google_login_distinguishes_revoked_and_prevents_escalation(self):
        class FakeRevokedError(Exception):
            pass
        with patch.object(auth_route.firebase_auth, "RevokedIdTokenError", FakeRevokedError, create=True), \
             patch.object(auth_route.firebase_auth, "verify_id_token", side_effect=FakeRevokedError("revoked")):
            res = self.client.post("/auth/google", json={"id_token": "tok"})
            self.assertEqual(res.status_code, 401)
            self.assertIn("revoked", res.get_json()["detail"].lower())

        # Existing vendor signing in via LoginScreen (hardcoding role='customer') keeps vendor role
        with patch.object(auth_route.firebase_auth, "verify_id_token", return_value={
            "email": "VEND1@EXAMPLE.COM", "email_verified": True, "uid": "fb_vend1", "name": "Vend One",
        }):
            res = self.client.post("/auth/google", json={"id_token": "tok", "role": "customer"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.get_json()["user"]["role"], "vendor")

    def test_d1_fcm_data_includes_workspace_type_for_non_order_vendor_notifications(self):
        self._seed(storage.USERS, "vend1", {
            "role": "vendor", "email": "vend1@example.com", "is_suspended": False,
            "fcm_tokens": ["tok_v1"],
        })
        from notification_delivery import device_token_id
        self._seed("device_tokens", device_token_id("tok_v1"), {"user_id": "vend1"})
        evt = notification_data("vend1", "subscription_expiring", "Sub", "Renew", "sub_1", workspace_type="vendor")
        with patch("notification_delivery.messaging.send", return_value="msg-1") as send_mock:
            deliver_push(evt, lookup=self.store.doc)
            self.assertEqual(send_mock.call_args.args[0].data["workspace_type"], "vendor")

    def test_e1_order_scoped_chat_quota_read_and_soft_delete(self):
        self._seed(storage.CUSTOMER_ORDERS, "ord_chat_1", {
            "customer_id": "cust1", "vendor_id": "vend1", "item_id": "idly1",
            "order_reference": "IDLY-261217-ABCD",
        })
        # Unauthorized customer cannot create/join cust1's order chat
        unauth = self.client.post("/chat/rooms", json={"order_id": "ord_chat_1"}, headers=self._headers("cust2", "customer"))
        self.assertEqual(unauth.status_code, 403)

        room_res = self.client.post("/chat/rooms", json={"order_id": "ord_chat_1"}, headers=self._headers("cust1", "customer"))
        self.assertEqual(room_res.status_code, 200)
        room_id = room_res.get_json()["uid"]
        self.assertEqual(room_id, "cust1__vend1__ord_chat_1")

        # Send 4 messages in order-scoped room (not blocked by legacy 3/day global cap)
        last_msg_id = None
        for i in range(4):
            m = self.client.post(
                f"/chat/rooms/{room_id}/messages",
                json={"text": f"Hello {i}"},
                headers=self._headers("cust1", "customer"),
            )
            self.assertEqual(m.status_code, 201)
            last_msg_id = m.get_json()["uid"]

        # Vendor marks room read
        rd = self.client.post(f"/chat/rooms/{room_id}/read", headers=self._headers("vend1", "vendor"))
        self.assertEqual(rd.status_code, 200)
        self.assertEqual(rd.get_json()["marked_read"], 4)

        # Customer soft-deletes last message; hidden for cust1, preserved for vend1
        d = self.client.delete(f"/chat/rooms/{room_id}/messages/{last_msg_id}", headers=self._headers("cust1", "customer"))
        self.assertEqual(d.status_code, 200)
        c_msgs = self.client.get(f"/chat/rooms/{room_id}/messages", headers=self._headers("cust1", "customer")).get_json()
        v_msgs = self.client.get(f"/chat/rooms/{room_id}/messages", headers=self._headers("vend1", "vendor")).get_json()
        self.assertEqual(len(c_msgs), 3)
        self.assertEqual(len(v_msgs), 4)

    def test_f1_bundle_quantity_price_idly_example(self):
        now = datetime.now(timezone.utc)
        promo = {
            "vendor_id": "vend1", "shop_id": "vend1", "target_type": "product",
            "product_id": "idly1", "status": "approved", "is_paused": False,
            "revision": 1, "approved_revision": 1,
            "starts_at": (now - timedelta(days=1)).isoformat(),
            "ends_at": (now + timedelta(days=1)).isoformat(),
            "discount_type": "bundle_quantity_price",
            "bundle_quantity": 2,
            "bundle_price": 10.0,
            "max_bundles_per_order": 1,
            "per_user_usage_limit": 1,
        }
        self.assertEqual(discount_rules(promo)["discount_type"], "bundle_quantity_price")
        # 1 Idly -> not eligible (₹8)
        ok1, d1, _, _, _ = evaluate_promotion("p1", promo, "vend1", [("idly1", 800)], now=now, line_quantities={"idly1": 1})
        self.assertFalse(ok1)
        self.assertEqual(d1, 0)
        # 2 Idly -> ₹10 (discount ₹6 = 600 paise)
        ok2, d2, _, _, _ = evaluate_promotion("p1", promo, "vend1", [("idly1", 1600)], now=now, line_quantities={"idly1": 2})
        self.assertTrue(ok2)
        self.assertEqual(d2, 600)
        # 3 Idly -> ₹18 (discount ₹6 = 600 paise)
        ok3, d3, _, _, _ = evaluate_promotion("p1", promo, "vend1", [("idly1", 2400)], now=now, line_quantities={"idly1": 3})
        self.assertTrue(ok3)
        self.assertEqual(d3, 600)
        # 4 Idly -> ₹26 (capped at 1 bundle, discount ₹6 = 600 paise)
        ok4, d4, _, _, _ = evaluate_promotion("p1", promo, "vend1", [("idly1", 3200)], now=now, line_quantities={"idly1": 4})
        self.assertTrue(ok4)
        self.assertEqual(d4, 600)
        # Already redeemed once -> blocked
        ok_used, d_used, _, _, _ = evaluate_promotion("p1", promo, "vend1", [("idly1", 1600)], now=now, customer_redemptions=1, line_quantities={"idly1": 2})
        self.assertFalse(ok_used)
        self.assertEqual(d_used, 0)

    def test_g1_optional_stock_tracking_create_and_update(self):
        res = self.client.post(
            "/vendors/items",
            json={"name": "Fresh Juice", "price": 30.0, "category": "Drinks", "track_stock": False, "is_available": True},
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(res.status_code, 201)
        body = res.get_json()
        self.assertFalse(body["track_stock"])
        self.assertIsNone(body["stock_quantity"])
        self.assertTrue(body["is_available"])

        inv = self.client.put(
            f"/inventory/{body['uid']}/stock",
            json={"track_stock": False},
            headers=self._headers("vend1", "vendor"),
        )
        self.assertEqual(inv.status_code, 200)

    def test_h1_admin_product_create_idempotency(self):
        headers = {**self._headers("admin1", "admin"), "Idempotency-Key": "prod-req-1"}
        payload = {"vendor_id": "vend1", "name": "Dosa", "price": 25.0, "category": "Food", "track_stock": False}
        r1 = self.client.post("/admin/products", json=payload, headers=headers)
        r2 = self.client.post("/admin/products", json=payload, headers=headers)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.get_json()["uid"], r2.get_json()["uid"])
        self.assertFalse(r1.get_json()["already_exists"])
        self.assertTrue(r2.get_json()["already_exists"])

    def test_i1_customer_thumbnail_compression_under_5kb_and_catalog_blocked(self):
        png = _make_png(240, 240)
        with patch.dict(os.environ, {"FIREBASE_STORAGE_BUCKET": "test-bucket"}), \
             patch("routes.media.storage.bucket") as mock_bucket:
            mock_blob = mock_bucket.return_value.blob.return_value
            res_thumb = self.client.post(
                "/media/images?purpose=thumbnail",
                data={"file": (io.BytesIO(png), "avatar.png", "image/png")},
                content_type="multipart/form-data",
                headers=self._headers("cust1", "customer"),
            )
            self.assertEqual(res_thumb.status_code, 201)
            self.assertLessEqual(res_thumb.get_json()["size_bytes"], 5120)
            mock_blob.upload_from_string.assert_called_once()

            res_cat = self.client.post(
                "/media/images?purpose=catalog",
                data={"file": (io.BytesIO(png), "cat.png", "image/png")},
                content_type="multipart/form-data",
                headers=self._headers("cust1", "customer"),
            )
            self.assertEqual(res_cat.status_code, 403)


if __name__ == "__main__":
    unittest.main()
