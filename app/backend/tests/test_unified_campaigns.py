"""End-to-end tests for the unified Advertising & Offers campaign workflow."""

from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import auth_utils
import db as storage
import main
from routes import availability, bookings, promotions
try:
    from test_core_routes import CoreStore
except ModuleNotFoundError:
    from tests.test_core_routes import CoreStore


class UnifiedCampaignTests(unittest.TestCase):
    def setUp(self):
        self.store = CoreStore()
        now = datetime.now(timezone.utc)
        self.now = now
        self.slot_date = (now + timedelta(days=2)).strftime("%Y-%m-%d")
        self.store.data = {
            (storage.USERS, "admin-1"): {
                "email": "admin@localshop.test",
                "full_name": "Main Admin",
                "role": "admin",
                "is_suspended": False,
            },
            (storage.USERS, "vendor-1"): {
                "email": "v1@localshop.test",
                "full_name": "Vendor One",
                "shop_name": "Fresh Mart",
                "city_id": "city-blr",
                "role": "vendor",
                "is_suspended": False,
            },
            (storage.USERS, "vendor-2"): {
                "email": "v2@localshop.test",
                "full_name": "Vendor Two",
                "shop_name": "Other Shop",
                "city_id": "city-blr",
                "role": "vendor",
                "is_suspended": False,
            },
            (storage.USERS, "service-1"): {
                "email": "s1@localshop.test",
                "full_name": "CleanPro Services",
                "city_id": "city-blr",
                "role": "service",
                "is_suspended": False,
            },
            (storage.USERS, "service-2"): {
                "email": "s2@localshop.test",
                "full_name": "Other Service",
                "city_id": "city-blr",
                "role": "service",
                "is_suspended": False,
            },
            (storage.USERS, "cust-1"): {
                "email": "c1@localshop.test",
                "full_name": "Customer One",
                "phone": "9999999999",
                "city_id": "city-blr",
                "role": "customer",
                "is_suspended": False,
                "notifications_enabled": True,
                "promotion_notifications_enabled": True,
            },
            (storage.USERS, "cust-2"): {
                "email": "c2@localshop.test",
                "full_name": "Customer Two",
                "phone": "8888888888",
                "city_id": "city-blr",
                "role": "customer",
                "is_suspended": False,
                "notifications_enabled": False,
            },
            ("provider_profiles", "service-1"): {
                "business_name": "CleanPro Services",
                "city_id": "city-blr",
                "is_active": True,
            },
            ("provider_profiles", "service-2"): {
                "business_name": "Other Service",
                "city_id": "city-blr",
                "is_active": True,
            },
            ("provider_services", "svc-1"): {
                "provider_id": "service-1",
                "title": "Deep Home Cleaning",
                "pricing_type": "fixed",
                "fixed_price": 1000.0,
                "is_active": True,
                "is_deleted": False,
            },
            ("provider_services", "svc-2"): {
                "provider_id": "service-2",
                "title": "Plumbing Repair",
                "pricing_type": "fixed",
                "fixed_price": 500.0,
                "is_active": True,
                "is_deleted": False,
            },
            (storage.SHOP_ITEMS, "item-1"): {
                "vendor_id": "vendor-1",
                "name": "Organic Apples",
                "price": 200.0,
                "stock_quantity": 50,
                "is_available": True,
                "city_id": "city-blr",
            },
            (storage.SHOP_ITEMS, "item-2"): {
                "vendor_id": "vendor-2",
                "name": "Vendor 2 Rice",
                "price": 300.0,
                "stock_quantity": 50,
                "is_available": True,
                "city_id": "city-blr",
            },
            ("provider_availability", f"service-1:{self.slot_date}"): {
                "provider_id": "service-1",
                "date": self.slot_date,
                "slots": [
                    {"time": "10:00", "status": "available"},
                    {"time": "10:30", "status": "available"},
                    {"time": "11:00", "status": "available"},
                    {"time": "11:30", "status": "available"},
                    {"time": "12:00", "status": "available"},
                    {"time": "12:30", "status": "available"},
                ],
            },
            ("subscriptions", "vendor-1"): {
                "plan_id": "plan-pro",
                "status": "active",
                "features": ["promotions"],
            },
            ("subscription_plans", "plan-pro"): {
                "code": "pro",
                "is_active": True,
                "features": ["promotions"],
            },
        }
        self.app = main.create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        def decode_test_token(token):
            user = self.store.data.get((storage.USERS, token)) or {}
            if not user:
                return auth_utils._orig_decode_token(token)
            return {"sub": token, "role": user.get("role", "customer")}

        auth_utils._orig_decode_token = getattr(
            auth_utils, "_orig_decode_token", auth_utils.decode_token
        )
        patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(storage, "col", self.store.col),
            patch.object(storage, "db", lambda: self.store),
            patch.object(auth_utils, "decode_token", decode_test_token),
            patch.object(promotions, "decode_token", decode_test_token),
            patch.object(auth_utils, "col", self.store.col),
            patch.object(promotions, "doc", self.store.doc),
            patch.object(promotions, "col", self.store.col),
            patch.object(promotions, "db", lambda: self.store),
            patch.object(promotions.firestore, "transactional", self.store.transactional),
            patch.object(bookings.firestore, "transactional", self.store.transactional),
            patch.object(promotions, "deliver_push", lambda *args, **kwargs: None),
            patch.object(bookings, "deliver_push", lambda *args, **kwargs: None),
            patch.object(availability, "doc", self.store.doc),
            patch.object(bookings, "doc", self.store.doc),
            patch.object(bookings, "col", self.store.col),
            patch.object(bookings, "db", lambda: self.store),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _headers(self, uid):
        return {"Authorization": f"Bearer {uid}"}

    def _window(self, start_offset_min=-5, end_offset_hours=24):
        return (
            (self.now + timedelta(minutes=start_offset_min)).isoformat(),
            (self.now + timedelta(hours=end_offset_hours)).isoformat(),
        )

    def test_owner_and_service_provider_campaign_ownership_draft_submit_and_lifecycle(self):
        starts_at, ends_at = self._window()

        # 1. Cross-owner shop/service rejection
        res_other_shop = self.client.post(
            "/campaigns",
            json={
                "target_type": "shop",
                "shop_id": "vendor-2",
                "title": "Hijack Shop",
                "discount_type": "none",
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("vendor-1"),
        )
        self.assertEqual(res_other_shop.status_code, 403)

        res_other_svc = self.client.post(
            "/campaigns",
            json={
                "target_type": "service",
                "service_id": "svc-2",
                "title": "Hijack Service",
                "discount_type": "none",
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("service-1"),
        )
        self.assertEqual(res_other_svc.status_code, 403)

        # 2. Service provider saves draft -> hidden from public & pending queue
        draft_res = self.client.post(
            "/campaigns",
            json={
                "target_type": "service",
                "service_id": "svc-1",
                "campaign_kind": "advertisement_with_promotion",
                "campaign_type": "service_booking_discount",
                "title": "CleanPro 20% Off",
                "body": "Sparkling home clean",
                "image_url": "https://example.com/clean.jpg",
                "discount_type": "percentage",
                "discount_value": 20,
                "maximum_discount_amount": 150,
                "minimum_order_amount": 500,
                "promo_code": "CLEAN20",
                "per_user_usage_limit": 1,
                "total_usage_limit": 100,
                "eligible_audience": "new_customers",
                "placement": "service_details",
                "is_draft": True,
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("service-1"),
        )
        self.assertEqual(draft_res.status_code, 201)
        cid = draft_res.json["uid"]
        self.assertEqual(draft_res.json["status"], "draft")
        self.assertEqual(self.client.get("/campaigns/available").json, [])

        # 3. Submit draft -> pending -> Admin approves
        sub_res = self.client.post(f"/campaigns/{cid}/submit", headers=self._headers("service-1"))
        self.assertEqual(sub_res.status_code, 200)
        self.assertEqual(sub_res.json["status"], "pending")

        # Non-admin cannot approve
        self.assertEqual(
            self.client.post(
                f"/admin/campaigns/{cid}/moderation",
                json={"decision": "approved", "revision": 1},
                headers=self._headers("service-1"),
            ).status_code,
            403,
        )

        # Admin approves
        app_res = self.client.post(
            f"/admin/campaigns/{cid}/moderation",
            json={"decision": "approved", "revision": 1},
            headers=self._headers("admin-1"),
        )
        self.assertEqual(app_res.status_code, 200)
        self.assertEqual(app_res.json["status"], "approved")

        # Available to customers
        avail = self.client.get("/campaigns/available?target_type=service").json
        self.assertEqual(len(avail), 1)
        self.assertEqual(avail[0]["uid"], cid)

        # Admin overview & analytics
        overview = self.client.get("/admin/campaigns/analytics", headers=self._headers("admin-1")).json
        self.assertEqual(overview["overview"]["active_campaigns"], 1)

        # Track deduplicated analytics & enforce owner/admin-only read
        self.assertEqual(
            self.client.post(
                f"/campaigns/{cid}/track",
                json={"event_type": "impression", "session_key": "s1"},
                headers=self._headers("cust-1"),
            ).json["recorded"],
            True,
        )
        self.assertEqual(
            self.client.post(
                f"/campaigns/{cid}/track",
                json={"event_type": "impression", "session_key": "s1"},
                headers=self._headers("cust-1"),
            ).json["recorded"],
            False,
        )
        self.assertEqual(
            self.client.get(f"/campaigns/{cid}/analytics", headers=self._headers("cust-1")).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/campaigns/{cid}/analytics", headers=self._headers("service-1")).json["impressions"],
            1,
        )

        # Admin pause / resume / disable
        paused = self.client.post(
            f"/admin/campaigns/{cid}/pause",
            json={"is_paused": True, "reason": "Reviewing banner"},
            headers=self._headers("admin-1"),
        )
        self.assertEqual(paused.status_code, 200)
        self.assertTrue(paused.json["is_paused"])
        self.assertEqual(self.client.get("/campaigns/available").json, [])

        resumed = self.client.post(
            f"/admin/campaigns/{cid}/pause",
            json={"is_paused": False},
            headers=self._headers("admin-1"),
        )
        self.assertEqual(resumed.status_code, 200)
        self.assertFalse(resumed.json["is_paused"])

        disabled = self.client.post(
            f"/admin/campaigns/{cid}/disable",
            json={"reason": "Policy violation"},
            headers=self._headers("admin-1"),
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertTrue(disabled.json["disabled_by_admin"])
        self.assertEqual(self.client.get("/campaigns/available").json, [])

    def test_service_booking_promotion_evaluate_confirm_redemption_and_cancel_reversal(self):
        starts_at, ends_at = self._window()
        c_res = self.client.post(
            "/campaigns",
            json={
                "target_type": "service",
                "service_id": "svc-1",
                "campaign_kind": "promotion_only",
                "campaign_type": "service_booking_discount",
                "title": "₹100 Off Cleaning",
                "discount_type": "fixed",
                "discount_value": 100,
                "minimum_order_amount": 500,
                "promo_code": "SVC100",
                "per_user_usage_limit": 1,
                "total_usage_limit": 10,
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("service-1"),
        )
        self.assertEqual(c_res.status_code, 201)
        cid = c_res.json["uid"]
        self.assertEqual(
            self.client.post(
                f"/admin/campaigns/{cid}/moderation",
                json={"decision": "approved", "revision": 1},
                headers=self._headers("admin-1"),
            ).status_code,
            200,
        )

        # Evaluate service offer
        eval_res = self.client.post(
            "/campaigns/evaluate",
            json={"service_id": "svc-1", "duration": 60, "promo_code": "SVC100"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(eval_res.status_code, 200)
        self.assertEqual(eval_res.json["discount_amount"], 100.0)
        self.assertEqual(eval_res.json["final_total"], 900.0)

        # Create pending booking with promo_code
        pend = self.client.post(
            "/bookings/create-pending",
            json={
                "provider_id": "service-1",
                "service_id": "svc-1",
                "slot_date": self.slot_date,
                "slot_time": "10:00",
                "duration": 60,
                "promo_code": "SVC100",
            },
            headers=self._headers("cust-1"),
        )
        self.assertEqual(pend.status_code, 201)
        bid = pend.json["id"]
        self.assertEqual(pend.json["discount_amount"], 100.0)
        self.assertEqual(pend.json["service_price"], 900.0)
        final_total = pend.json["final_total"]

        # Confirm booking -> atomically records redemption
        self.store.data[("payment_orders", "pay-intent-1")] = {
            "status": "paid",
            "purpose": "service",
            "user_id": "cust-1",
            "reference_id": bid,
            "settlement_status": "settled",
            "payment_id": "rzp_123",
            "amount": final_total,
        }
        conf = self.client.post(
            f"/bookings/{bid}/confirm",
            json={"payment_method": "razorpay", "payment_intent_id": "pay-intent-1"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(conf.status_code, 200)
        promo_doc = self.store.data[("promotions", cid)]
        self.assertEqual(promo_doc["total_used_count"], 1)

        # Second booking by same customer -> blocked by per_user_usage_limit=1
        pend2 = self.client.post(
            "/bookings/create-pending",
            json={
                "provider_id": "service-1",
                "service_id": "svc-1",
                "slot_date": self.slot_date,
                "slot_time": "11:00",
                "duration": 60,
                "promo_code": "SVC100",
            },
            headers=self._headers("cust-1"),
        )
        self.assertEqual(pend2.status_code, 409)

        # Cancel booking -> reverses redemption so customer can use it again
        with patch("routes.service_wallet.process_refund", return_value={"status": "refunded"}):
            canc = self.client.post(f"/bookings/{bid}/cancel", headers=self._headers("cust-1"))
        self.assertEqual(canc.status_code, 200)
        self.assertEqual(self.store.data[("promotions", cid)]["total_used_count"], 0)

        # Respects customer notification preferences (cust-1 opted in, cust-2 opted out)
        cust1_notifs = [
            v for (c, _), v in self.store.data.items()
            if c == storage.NOTIFICATIONS and v.get("user_id") == "cust-1" and v.get("type") == "promotion_offer"
        ]
        cust2_notifs = [
            v for (c, _), v in self.store.data.items()
            if c == storage.NOTIFICATIONS and v.get("user_id") == "cust-2" and v.get("type") == "promotion_offer"
        ]
        self.assertEqual(len(cust1_notifs), 1)
        self.assertEqual(len(cust2_notifs), 0)

    def test_concurrent_analytics_tracking_is_deduplicated(self):
        starts_at, ends_at = self._window()
        cid = self.client.post(
            "/campaigns",
            json={
                "target_type": "shop",
                "title": "Concurrent Ad",
                "discount_type": "none",
                "image_url": "https://example.com/ad.jpg",
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("vendor-1"),
        ).json["uid"]

        def track(_):
            with self.app.test_client() as client:
                return client.post(
                    f"/campaigns/{cid}/track",
                    json={"event_type": "click", "session_key": "same-sess"},
                    headers=self._headers("cust-1"),
                ).json["recorded"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(track, range(4)))
        self.assertEqual(sum(1 for r in results if r), 1)
        self.assertEqual(self.store.data[("promotions", cid)]["analytics"]["clicks"], 1)

    def test_admin_platform_festival_and_welcome_campaigns(self):
        starts_at, ends_at = self._window()
        # Vendor cannot call /admin/campaigns or set platform_funded
        self.assertEqual(
            self.client.post(
                "/admin/campaigns",
                json={"title": "Fake", "target_type": "platform", "discount_type": "percentage", "discount_value": 10, "starts_at": starts_at, "ends_at": ends_at},
                headers=self._headers("vendor-1"),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/campaigns",
                json={"title": "Fake", "target_type": "shop", "funding_source": "platform_funded", "discount_type": "percentage", "discount_value": 10, "starts_at": starts_at, "ends_at": ends_at},
                headers=self._headers("vendor-1"),
            ).status_code,
            403,
        )

        # Admin creates FESTIVE SALE (10%, min ₹500, cap ₹200, FESTIVE10)
        fest = self.client.post(
            "/admin/campaigns",
            json={
                "title": "FESTIVE SALE",
                "body": "Platform festival discount",
                "target_type": "platform",
                "campaign_category": "festival_campaign",
                "campaign_type": "platform_festival",
                "campaign_kind": "promotion_only",
                "funding_source": "platform_funded",
                "scope": "platform_wide",
                "discount_type": "percentage",
                "discount_value": 10,
                "minimum_order_amount": 500,
                "maximum_discount_amount": 200,
                "promo_code": "FESTIVE10",
                "per_user_usage_limit": 2,
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("admin-1"),
        )
        self.assertEqual(fest.status_code, 201)
        self.assertEqual(fest.json["status"], "approved")
        self.assertEqual(fest.json["funding_source"], "platform_funded")

        # Seed a shop item (₹1000) for vendor-1
        self.store.data[("shop_items", "item-1000")] = {
            "uid": "item-1000",
            "vendor_id": "vendor-1",
            "name": "Festival Pack",
            "price": 1000,
            "stock_quantity": 20,
            "is_available": True,
        }

        # ₹1,000 purchase -> ₹100 discount; ₹3,000 purchase -> ₹200 cap
        ev_1k = self.client.post(
            "/campaigns/evaluate",
            json={"items": [{"item_id": "item-1000", "quantity": 1}], "promo_code": "FESTIVE10"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(ev_1k.status_code, 200)
        self.assertEqual(ev_1k.json["discount_amount"], 100.0)
        self.assertEqual(ev_1k.json["final_total"], 900.0)

        ev_3k = self.client.post(
            "/campaigns/evaluate",
            json={"items": [{"item_id": "item-1000", "quantity": 3}], "promo_code": "FESTIVE10"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(ev_3k.status_code, 200)
        self.assertEqual(ev_3k.json["discount_amount"], 200.0)
        self.assertEqual(ev_3k.json["final_total"], 2800.0)

        # Admin creates WELCOME50 for new_customers only
        welcome = self.client.post(
            "/admin/campaigns",
            json={
                "title": "WELCOME50",
                "target_type": "platform",
                "campaign_category": "welcome_campaign",
                "campaign_type": "platform_welcome",
                "campaign_kind": "promotion_only",
                "funding_source": "platform_funded",
                "eligible_audience": "new_customers",
                "discount_type": "fixed",
                "discount_value": 50,
                "minimum_order_amount": 200,
                "promo_code": "WELCOME50",
                "per_user_usage_limit": 1,
                "starts_at": starts_at,
                "ends_at": ends_at,
            },
            headers=self._headers("admin-1"),
        )
        self.assertEqual(welcome.status_code, 201)

        # New customer gets ₹50 off; existing customer (with prior order) is rejected
        ev_new = self.client.post(
            "/campaigns/evaluate",
            json={"items": [{"item_id": "item-1000", "quantity": 1}], "promo_code": "WELCOME50"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(ev_new.json["discount_amount"], 50.0)

        self.store.data[("customer_orders", "ord-prior")] = {
            "uid": "ord-prior",
            "customer_id": "cust-1",
            "vendor_id": "vendor-other",
            "status": "delivered",
        }
        ev_existing = self.client.post(
            "/campaigns/evaluate",
            json={"items": [{"item_id": "item-1000", "quantity": 1}], "promo_code": "WELCOME50"},
            headers=self._headers("cust-1"),
        )
        self.assertEqual(ev_existing.json["discount_amount"], 0.0)
        self.assertIn("new customers", ev_existing.json["code_error"])


if __name__ == "__main__":
    unittest.main()
