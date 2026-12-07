"""End-to-end regression tests for promotions discovery, promo codes (OFF100), cart evaluation, payment options, pending bill manual discount, and AI Budget Planner GPS/shop fallback."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask
import auth_utils
import db as storage
from routes import ai, advertisements, billing, khata, promotions, shops
from test_orders_api import OrderStore


class _WritableOrderStore(OrderStore):
    def doc(self, collection, identifier):
        ref = super().doc(collection, identifier)
        store = self

        def _set(data, merge=False):
            key = (collection, identifier)
            if merge and key in store.data:
                store.data[key].update(data)
            else:
                store.data[key] = dict(data)

        ref.set = _set
        return ref


class CheckoutPromosBillingAiE2ETests(unittest.TestCase):
    def setUp(self):
        self.store = _WritableOrderStore()
        now = datetime.now(timezone.utc)
        starts = (now - timedelta(hours=1)).isoformat()
        ends = (now + timedelta(days=5)).isoformat()
        expired_ends = (now - timedelta(minutes=5)).isoformat()

        self.store.data = {
            (storage.USERS, "vendor-1"): {
                "role": "vendor",
                "shop_name": "Fresh Mart",
                "phone": "9876543210",
                "latitude": 12.9716,
                "longitude": 77.5946,
                "accepts_cash": True,
                "accepts_online": True,
                "accepts_khata": True,
            },
            (storage.USERS, "vendor-no-cash"): {
                "role": "vendor",
                "shop_name": "Online Only",
                "accepts_cash": False,
                "accepts_online": True,
                "accepts_khata": False,
            },
            (storage.USERS, "cust-1"): {
                "role": "customer",
                "full_name": "Asha",
                "phone": "9988776655",
            },
            (storage.SHOP_ITEMS, "item-rice"): {
                "vendor_id": "vendor-1",
                "vendor_name": "Fresh Mart",
                "name": "Organic Rice",
                "category": "Groceries",
                "price": 150,
                "stock_quantity": 20,
                "is_available": True,
            },
            (storage.SHOP_ITEMS, "item-dal"): {
                "vendor_id": "vendor-1",
                "vendor_name": "Fresh Mart",
                "name": "Toor Dal",
                "category": "Groceries",
                "price": 100,
                "stock_quantity": 20,
                "is_available": True,
            },
            ("promotions", "promo-off100"): {
                "vendor_id": "vendor-1",
                "shop_id": "vendor-1",
                "target_type": "shop",
                "target_name": "Fresh Mart",
                "title": "Flat ₹100 Off",
                "promo_code": "OFF100",
                "discount_type": "fixed",
                "discount_value": 100,
                "minimum_order_amount": 250,
                "maximum_discount_amount": None,
                "usage_limit": 2,
                "used_count": 0,
                "status": "approved",
                "is_paused": False,
                "revision": 1,
                "approved_revision": 1,
                "starts_at": starts,
                "ends_at": ends,
            },
            ("promotions", "promo-auto"): {
                "vendor_id": "vendor-1",
                "shop_id": "vendor-1",
                "target_type": "product",
                "product_id": "item-rice",
                "target_name": "Organic Rice",
                "title": "10% Off Rice",
                "promo_code": None,
                "discount_type": "percentage",
                "discount_value": 10,
                "minimum_order_amount": 0,
                "maximum_discount_amount": None,
                "status": "approved",
                "is_paused": False,
                "revision": 1,
                "approved_revision": 1,
                "starts_at": starts,
                "ends_at": ends,
            },
            ("promotions", "promo-expired"): {
                "vendor_id": "vendor-1",
                "shop_id": "vendor-1",
                "target_type": "shop",
                "title": "Expired Code",
                "promo_code": "OLD50",
                "discount_type": "fixed",
                "discount_value": 50,
                "minimum_order_amount": 0,
                "status": "approved",
                "is_paused": False,
                "revision": 1,
                "approved_revision": 1,
                "starts_at": starts,
                "ends_at": expired_ends,
            },
            ("vendor_bills", "bill-standalone"): {
                "bill_number": "BILL-20261207-STAND",
                "vendor_id": "vendor-1",
                "vendor_name": "Fresh Mart",
                "customer_id": "cust-1",
                "customer_name": "Asha",
                "items": [{"name": "Rice", "quantity": 1, "rate": 200.0, "total": 200.0}],
                "subtotal": 200.0,
                "tax": 0.0,
                "delivery_charge": 0.0,
                "discount": 0.0,
                "grand_total": 200.0,
                "paid_amount": 0.0,
                "status": "Issued",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            },
            ("vendor_bills", "bill-paid"): {
                "bill_number": "BILL-20261207-PAID",
                "vendor_id": "vendor-1",
                "vendor_name": "Fresh Mart",
                "customer_id": "cust-1",
                "customer_name": "Asha",
                "subtotal": 200.0,
                "grand_total": 200.0,
                "paid_amount": 200.0,
                "status": "Paid",
            },
        }

        patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(auth_utils, "decode_token", lambda token: {"sub": token, "role": "vendor" if token.startswith("vendor") else "customer"}),
        ]
        for module in (ai, advertisements, billing, promotions, shops):
            patches.extend([
                patch.object(module, "doc", self.store.doc),
                patch.object(module, "col", self.store.col),
            ])
            if hasattr(module, "db"):
                patches.append(patch.object(module, "db", lambda: self.store))
            if hasattr(module, "firestore"):
                patches.append(patch.object(module.firestore, "transactional", self.store.transactional))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.register_blueprint(ai.ai_bp)
        app.register_blueprint(advertisements.advertisements_bp)
        app.register_blueprint(billing.billing_bp)
        app.register_blueprint(promotions.promotions_bp)
        app.register_blueprint(shops.shops_bp)
        self.client = app.test_client()

    def headers(self, user="cust-1"):
        return {"Authorization": f"Bearer {user}"}

    def test_customer_promotion_discovery_and_cart_evaluation(self):
        avail = self.client.get("/promotions/available")
        self.assertEqual(avail.status_code, 200)
        ids = {p["uid"] for p in avail.json}
        self.assertEqual(ids, {"promo-off100", "promo-auto"})

        # Cart with only Rice (150) -> OFF100 needs 250, so ineligible with clear reason
        eval_low = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-rice", "quantity": 1}], "promo_code": "OFF100"},
        )
        self.assertEqual(eval_low.status_code, 200)
        self.assertIn("Add ₹100.00 more", eval_low.json["code_error"])
        self.assertEqual(self.store.data[("promotions", "promo-off100")]["used_count"], 0)

        # Cart with Rice + Dal (250) -> OFF100 applies cleanly without consuming used_count
        eval_ok = self.client.post(
            "/promotions/evaluate",
            json={
                "items": [
                    {"item_id": "item-rice", "quantity": 1},
                    {"item_id": "item-dal", "quantity": 1},
                ],
                "promo_code": "off100",
            },
        )
        self.assertEqual(eval_ok.status_code, 200)
        self.assertIsNone(eval_ok.json["code_error"])
        self.assertEqual(eval_ok.json["discount_amount"], 100.0)
        self.assertEqual(eval_ok.json["final_total"], 150.0)
        self.assertEqual(eval_ok.json["applied_promotion"]["promo_code"], "OFF100")
        self.assertEqual(self.store.data[("promotions", "promo-off100")]["used_count"], 0)

    def test_checkout_promo_code_redemption_usage_limit_and_cash_not_forced_khata(self):
        # Customer even has an approved khata ledger, Cash & Razorpay must remain selectable
        self.store.data[(storage.KHATA_LEDGERS, khata._ledger_id("vendor-1", "cust-1"))] = {
            "vendor_id": "vendor-1",
            "customer_id": "cust-1",
            "status": "active",
            "balance": 0.0,
            "credit_limit": 5000.0,
        }
        with patch.object(shops, "get_razorpay_key_id", return_value="rzp_test_123"):
            opts = self.client.get("/shops/vendor-1/payment-options", headers=self.headers())
            self.assertEqual(opts.status_code, 200)
            self.assertTrue(opts.json["cash"]["available"])
            self.assertTrue(opts.json["razorpay"]["available"])
            self.assertTrue(opts.json["khata"]["available"])

        no_cash = self.client.get("/shops/vendor-no-cash/payment-options", headers=self.headers())
        self.assertFalse(no_cash.json["cash"]["available"])
        self.assertFalse(no_cash.json["khata"]["available"])

        # Place Cash order with OFF100 -> server recalculates 250 - 100 = 150, increments used_count
        order_res = self.client.post(
            "/orders/batch",
            json={
                "payment_method": "cash",
                "promo_code": "OFF100",
                "items": [
                    {"item_id": "item-rice", "quantity": 1},
                    {"item_id": "item-dal", "quantity": 1},
                ],
            },
            headers={**self.headers(), "Idempotency-Key": "checkout-key-001"},
        )
        self.assertEqual(order_res.status_code, 201)
        self.assertEqual(order_res.json["subtotal"], 250.0)
        self.assertEqual(order_res.json["discount_amount"], 100.0)
        self.assertEqual(order_res.json["total_price"], 150.0)
        self.assertEqual(order_res.json["promo_code"], "OFF100")
        self.assertEqual(self.store.data[("promotions", "promo-off100")]["used_count"], 1)

        # Second redemption succeeds (used_count -> 2)
        order_res2 = self.client.post(
            "/orders/batch",
            json={
                "payment_method": "cash",
                "promo_code": "OFF100",
                "items": [
                    {"item_id": "item-rice", "quantity": 1},
                    {"item_id": "item-dal", "quantity": 1},
                ],
            },
            headers={**self.headers(), "Idempotency-Key": "checkout-key-002"},
        )
        self.assertEqual(order_res2.status_code, 201)
        self.assertEqual(self.store.data[("promotions", "promo-off100")]["used_count"], 2)

        # Third redemption rejected (usage_limit = 2 exhausted)
        order_res3 = self.client.post(
            "/orders/batch",
            json={
                "payment_method": "cash",
                "promo_code": "OFF100",
                "items": [
                    {"item_id": "item-rice", "quantity": 1},
                    {"item_id": "item-dal", "quantity": 1},
                ],
            },
            headers={**self.headers(), "Idempotency-Key": "checkout-key-003"},
        )
        self.assertEqual(order_res3.status_code, 422)
        self.assertIn("usage limit", order_res3.json["detail"])

    def test_pending_bill_manual_discount_and_paid_bill_rejection(self):
        # Percentage discount on standalone pending bill
        res = self.client.put(
            "/bills/bill-standalone/discount",
            json={"discount_type": "percentage", "discount_value": 15, "reason": "Festive"},
            headers=self.headers("vendor-1"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json["manual_discount"], 30.0)
        self.assertEqual(res.json["grand_total"], 170.0)

        # Updating to fixed ₹40 recalculates from original subtotal 200 -> 160 (not double-subtracted)
        res2 = self.client.put(
            "/bills/bill-standalone/discount",
            json={"discount_type": "fixed", "discount_value": 40, "reason": "Loyalty"},
            headers=self.headers("vendor-1"),
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json["manual_discount"], 40.0)
        self.assertEqual(res2.json["grand_total"], 160.0)

        # Paid bill cannot be discounted
        paid_res = self.client.put(
            "/bills/bill-paid/discount",
            json={"discount_type": "fixed", "discount_value": 10},
            headers=self.headers("vendor-1"),
        )
        self.assertEqual(paid_res.status_code, 409)

    def test_ai_budget_planner_works_with_gps_and_shop_without_city_id(self):
        gps_res = self.client.post(
            "/ai/budget-plan",
            json={"budget": 200, "latitude": 12.9716, "longitude": 77.5946},
            headers=self.headers("cust-1"),
        )
        self.assertEqual(gps_res.status_code, 200)
        self.assertEqual(gps_res.json["location_mode"], "gps")
        self.assertTrue(gps_res.json["is_estimate"])
        self.assertLessEqual(gps_res.json["total_cost"], 200)
        self.assertGreaterEqual(len(gps_res.json["suggested_items"]), 1)

        shop_res = self.client.post(
            "/ai/budget-plan",
            json={"budget": 300, "shop_id": "vendor-1"},
            headers=self.headers("cust-1"),
        )
        self.assertEqual(shop_res.status_code, 200)
        self.assertEqual(shop_res.json["location_mode"], "shop")
        self.assertEqual(len(shop_res.json["suggested_items"]), 2)

        # Far away GPS returns empty list cleanly without inventing items
        far_res = self.client.post(
            "/ai/budget-plan",
            json={"budget": 300, "latitude": 28.6139, "longitude": 77.2090, "radius_km": 10},
            headers=self.headers("cust-1"),
        )
        self.assertEqual(far_res.status_code, 200)
        self.assertEqual(far_res.json["suggested_items"], [])

    def test_percentage_discount_table_and_quantity_reduction_revalidation(self):
        now = datetime.now(timezone.utc)
        self.store.data[("promotions", "promo-10pct-cap200")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "target_name": "Fresh Mart",
            "title": "10% Off Up To ₹200",
            "promo_code": "SUMMER10",
            "discount_type": "percentage",
            "discount_value": 10,
            "minimum_order_amount": 500,
            "maximum_discount_amount": 200,
            "status": "approved",
            "is_paused": False,
            "revision": 1,
            "approved_revision": 1,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
        }
        self.store.data[(storage.SHOP_ITEMS, "item-mango")] = {
            "vendor_id": "vendor-1",
            "vendor_name": "Fresh Mart",
            "name": "Mango",
            "category": "Fruits",
            "price": 150,
            "stock_quantity": 5,
            "is_available": True,
        }
        self.store.data[(storage.SHOP_ITEMS, "item-unit50")] = {
            "vendor_id": "vendor-1",
            "vendor_name": "Fresh Mart",
            "name": "Unit50",
            "category": "Groceries",
            "price": 50,
            "stock_quantity": 100,
            "is_available": True,
        }

        expected_table = [
            (9, 450.0, 0.0, 450.0),     # ₹450 -> ineligible
            (10, 500.0, 50.0, 450.0),   # ₹500 -> ₹50
            (20, 1000.0, 100.0, 900.0), # ₹1,000 -> ₹100
            (22, 1100.0, 110.0, 990.0), # ₹1,100 -> ₹110
            (40, 2000.0, 200.0, 1800.0),# ₹2,000 -> ₹200
            (60, 3000.0, 200.0, 2800.0),# ₹3,000 -> ₹200 (capped)
        ]
        for qty, exp_sub, exp_disc, exp_final in expected_table:
            res = self.client.post(
                "/promotions/evaluate",
                json={"items": [{"item_id": "item-unit50", "quantity": qty}], "promo_code": "SUMMER10"},
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json["subtotal"], exp_sub)
            self.assertEqual(res.json["discount_amount"], exp_disc)
            self.assertEqual(res.json["final_total"], exp_final)

        # Mango 4 kg = ₹600 -> eligible, then reduce to 3 kg = ₹450 -> invalidated
        self.store.data[("promotions", "promo-mango100")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "title": "₹100 Off Min 500",
            "promo_code": "MANGO100",
            "discount_type": "fixed",
            "discount_value": 100,
            "minimum_order_amount": 500,
            "status": "approved",
            "is_paused": False,
            "revision": 1,
            "approved_revision": 1,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
        }
        q4 = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-mango", "quantity": 4}], "promo_code": "MANGO100"},
        )
        self.assertEqual(q4.json["discount_amount"], 100.0)
        q3 = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-mango", "quantity": 3}], "promo_code": "MANGO100"},
        )
        self.assertEqual(q3.json["discount_amount"], 0.0)
        self.assertEqual(q3.json["final_total"], 450.0)
        self.assertIsNotNone(q3.json["code_error"])

        # Stock boundary & idempotency: 6 kg fails, 5 kg succeeds and decrements stock once
        over_stock = self.client.post(
            "/orders/batch",
            json={"payment_method": "cash", "items": [{"item_id": "item-mango", "quantity": 6}]},
            headers={**self.headers(), "Idempotency-Key": "mango-over-001"},
        )
        self.assertEqual(over_stock.status_code, 422)
        self.assertIn("Insufficient stock", over_stock.json["detail"])

        ok_stock = self.client.post(
            "/orders/batch",
            json={"payment_method": "cash", "items": [{"item_id": "item-mango", "quantity": 5}]},
            headers={**self.headers(), "Idempotency-Key": "mango-ok-001"},
        )
        self.assertEqual(ok_stock.status_code, 201)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, "item-mango")]["stock_quantity"], 0)
        # Retry with same idempotency key does not fail or decrement twice
        retry_ok = self.client.post(
            "/orders/batch",
            json={"payment_method": "cash", "items": [{"item_id": "item-mango", "quantity": 5}]},
            headers={**self.headers(), "Idempotency-Key": "mango-ok-001"},
        )
        self.assertEqual(retry_ok.status_code, 201)

    def test_customer_notifications_for_approved_promotion_and_advertisement_deduplicated(self):
        now = datetime.now(timezone.utc)
        self.store.data[(storage.USERS, "admin-1")] = {"role": "admin"}
        self.store.data[(storage.CUSTOMER_ORDERS, "past-ord")] = {
            "vendor_id": "vendor-1",
            "customer_id": "cust-1",
            "status": "delivered",
        }
        self.store.data[("promotions", "promo-pending")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "target_name": "Fresh Mart",
            "title": "Diwali 10% Off",
            "promo_code": "DIWALI10",
            "discount_type": "percentage",
            "discount_value": 10,
            "minimum_order_amount": 500,
            "status": "pending",
            "is_paused": False,
            "revision": 1,
            "approved_revision": None,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
        }
        with patch.object(promotions, "deliver_push"), \
             patch.object(advertisements, "deliver_push"):
            mod = self.client.post(
                "/promotions/promo-pending/moderation",
                json={"decision": "approved", "revision": 1},
                headers={"Authorization": "Bearer admin-1"},
            )
            self.assertEqual(mod.status_code, 200)
            # Customer notification created for cust-1
            cust_notif = self.store.data.get((storage.NOTIFICATIONS, "cust_promo_promo-pending_1_cust-1"))
            self.assertIsNotNone(cust_notif)
            self.assertEqual(cust_notif["type"], "promotion_offer")
            self.assertEqual(cust_notif["promo_code"], "DIWALI10")

            # Calling _notify_customers_for_promotion again does not duplicate
            dups = promotions._notify_customers_for_promotion(
                "promo-pending",
                self.store.data[("promotions", "promo-pending")],
                1,
            )
            self.assertEqual(dups, [])

            # Creating active advertisement notifies cust-1
            ad_res = self.client.post(
                "/admin/advertisements",
                json={
                    "title": "Mega Grocery Week",
                    "body": "Save big across local shops",
                    "image_url": "https://example.com/ad.png",
                    "starts_at": (now - timedelta(hours=1)).isoformat(),
                    "ends_at": (now + timedelta(days=3)).isoformat(),
                    "is_active": True,
                    "priority": 10,
                },
                headers={"Authorization": "Bearer admin-1"},
            )
            self.assertEqual(ad_res.status_code, 201)
            ad_id = ad_res.json["uid"]
            ad_notif = self.store.data.get((storage.NOTIFICATIONS, f"cust_ad_{ad_id}_1_cust-1"))
            self.assertIsNotNone(ad_notif)
            self.assertEqual(ad_notif["type"], "advertisement")

    def test_per_user_usage_limit_allows_multiple_customers_and_blocks_repeat_user(self):
        now = datetime.now(timezone.utc)
        for cid in ("cust-2", "cust-3", "cust-4"):
            self.store.data[(storage.USERS, cid)] = {
                "email": f"{cid}@example.com",
                "role": "customer",
                "full_name": f"Customer {cid}",
                "is_active": True,
            }
        self.store.data[("promotions", "promo-per-user")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "target_name": "Fresh Mart",
            "title": "Welcome ₹50 Off",
            "body": "Once per customer",
            "promo_code": "WELCOME50",
            "per_user_usage_limit": 1,
            "total_usage_limit": 3,
            "usage_limit": 3,
            "used_count": 0,
            "total_used_count": 0,
            "discount_type": "fixed",
            "discount_value": 50,
            "minimum_order_amount": 100,
            "maximum_discount_amount": None,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
            "status": "approved",
            "is_paused": False,
            "revision": 1,
            "approved_revision": 1,
        }

        for idx, cid in enumerate(("cust-1", "cust-2", "cust-3"), start=1):
            res = self.client.post(
                "/orders",
                json={
                    "item_id": "item-rice",
                    "quantity": 1,
                    "payment_method": "cash",
                    "promo_code": "WELCOME50",
                    "idempotency_key": f"per-user-{cid}-1",
                },
                headers={"Authorization": f"Bearer {cid}"},
            )
            self.assertEqual(res.status_code, 201, res.get_json())
            self.assertEqual(res.json["discount_amount"], 50.0)
            self.assertEqual(self.store.data[("promotions", "promo-per-user")]["total_used_count"], idx)

        # Idempotent retry for cust-1 does not double count
        retry = self.client.post(
            "/orders",
            json={
                "item_id": "item-rice",
                "quantity": 1,
                "payment_method": "cash",
                "promo_code": "WELCOME50",
                "idempotency_key": "per-user-cust-1-1",
            },
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(retry.status_code, 201)
        self.assertEqual(self.store.data[("promotions", "promo-per-user")]["total_used_count"], 3)

        # cust-1 cannot reuse per_user_usage_limit=1
        ev_repeat = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-rice", "quantity": 1}], "promo_code": "WELCOME50"},
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(ev_repeat.status_code, 200)
        self.assertIsNotNone(ev_repeat.json["code_error"])
        self.assertIn("usage limit", ev_repeat.json["code_error"].lower())

        # cust-4 blocked by total_usage_limit=3
        res_4 = self.client.post(
            "/orders",
            json={
                "item_id": "item-rice",
                "quantity": 1,
                "payment_method": "cash",
                "promo_code": "WELCOME50",
                "idempotency_key": "per-user-cust-4-1",
            },
            headers={"Authorization": "Bearer cust-4"},
        )
        self.assertEqual(res_4.status_code, 422)

    def test_percentage_cap_and_fixed_discount_breakdown_across_evaluate_order_bill_invoice(self):
        now = datetime.now(timezone.utc)
        self.store.data[(storage.SHOP_ITEMS, "item-bulk")] = {
            "vendor_id": "vendor-1",
            "name": "Bulk Grain",
            "price": 1100.0,
            "stock_quantity": 20,
            "is_available": True,
        }
        self.store.data[("promotions", "promo-pct-cap")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "target_name": "Fresh Mart",
            "title": "10% Mega Sale",
            "body": "10% off up to Rs 200",
            "promo_code": "MEGA10",
            "per_user_usage_limit": 5,
            "total_usage_limit": None,
            "usage_limit": None,
            "used_count": 0,
            "total_used_count": 0,
            "discount_type": "percentage",
            "discount_value": 10,
            "minimum_order_amount": 500,
            "maximum_discount_amount": 200,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
            "status": "approved",
            "is_paused": False,
            "revision": 1,
            "approved_revision": 1,
        }

        # Case A: 10% of 1100 = 110 (cap not reached)
        ev_uncapped = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-bulk", "quantity": 1}], "promo_code": "MEGA10"},
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(ev_uncapped.status_code, 200)
        self.assertEqual(ev_uncapped.json["eligible_amount"], 1100.0)
        self.assertEqual(ev_uncapped.json["calculated_before_cap"], 110.0)
        self.assertFalse(ev_uncapped.json["cap_applied"])
        self.assertEqual(ev_uncapped.json["discount_amount"], 110.0)

        # Case B: 10% of 3300 = 330 -> capped at 200
        ev_capped = self.client.post(
            "/promotions/evaluate",
            json={"items": [{"item_id": "item-bulk", "quantity": 3}], "promo_code": "MEGA10"},
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(ev_capped.status_code, 200)
        self.assertEqual(ev_capped.json["eligible_amount"], 3300.0)
        self.assertEqual(ev_capped.json["calculated_before_cap"], 330.0)
        self.assertEqual(ev_capped.json["maximum_discount_amount"], 200.0)
        self.assertTrue(ev_capped.json["cap_applied"])
        self.assertEqual(ev_capped.json["discount_amount"], 200.0)

        order_res = self.client.post(
            "/orders",
            json={
                "item_id": "item-bulk",
                "quantity": 3,
                "payment_method": "cash",
                "promo_code": "MEGA10",
                "idempotency_key": "pct-cap-order-1",
            },
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(order_res.status_code, 201)
        self.assertTrue(order_res.json["cap_applied"])
        self.assertEqual(order_res.json["calculated_before_cap"], 330.0)
        self.assertEqual(order_res.json["discount_amount"], 200.0)
        oid = order_res.json["order_id"]

        inv = self.client.get(f"/orders/{oid}/invoice", headers={"Authorization": "Bearer cust-1"})
        self.assertEqual(inv.status_code, 200)
        self.assertTrue(inv.json["cap_applied"])
        self.assertEqual(inv.json["promotion_discount_type"], "percentage")
        self.assertEqual(inv.json["promotion_discount_value"], 10)
        self.assertEqual(inv.json["maximum_discount_amount"], 200)

        bill = self.client.post(
            "/vendors/bills/from-order",
            json={"order_id": oid},
            headers={"Authorization": "Bearer vendor-1"},
        )
        self.assertEqual(bill.status_code, 201)
        self.assertTrue(bill.json["cap_applied"])
        self.assertEqual(bill.json["calculated_before_cap"], 330.0)
        self.assertEqual(bill.json["maximum_discount_amount"], 200)
