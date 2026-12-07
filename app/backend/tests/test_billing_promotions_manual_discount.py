"""Regression tests for customer-to-order billing, promotions city_id/validation, and fixed/percentage manual discounts."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from flask import Flask
import auth_utils
import db as storage
from routes import billing, promotions, shops
from test_orders_api import OrderStore


class BillingPromotionsManualDiscountTests(unittest.TestCase):
    def setUp(self):
        self.store = OrderStore()
        self.store.data = {
            (storage.USERS, "vendor-1"): {
                "role": "vendor",
                "shop_name": "Fresh Mart",
                "phone": "9876543210",
                "shop_address": "12 Market Road",
            },
            (storage.USERS, "vendor-2"): {
                "role": "vendor",
                "shop_name": "Other Shop",
            },
            (storage.USERS, "cust-1"): {
                "role": "customer",
                "full_name": "Ravi Kumar",
                "phone": "9988776655",
                "email": "ravi1@example.com",
                "addresses": [{"address": "101 MG Road"}],
            },
            (storage.USERS, "cust-2"): {
                "role": "customer",
                "full_name": "Ravi Kumar",
                "phone": "9112233445",
                "email": "ravi2@example.com",
            },
            (storage.SHOP_ITEMS, "item-1"): {
                "vendor_id": "vendor-1",
                "name": "Organic Rice",
                "price": 100,
                "is_available": True,
            },
            (storage.CUSTOMER_ORDERS, "ord-1"): {
                "vendor_id": "vendor-1",
                "customer_id": "cust-1",
                "vendor_name": "Fresh Mart",
                "customer_name": "Ravi Kumar",
                "customer_phone": "9988776655",
                "batch_id": "batch-1",
                "order_reference": "LS-BATCH1",
                "item_id": "item-1",
                "item_name": "Organic Rice",
                "quantity": 2,
                "item_unit_price": 100,
                "subtotal": 200,
                "discount_amount": 20,
                "total_price": 180,
                "due_amount": 180,
                "promotion_id": "promo-prod",
                "promotion_rules": {"target_type": "product", "discount_type": "fixed", "discount_value": 20},
                "status": "confirmed",
                "payment_status": "pending",
                "payment_method": "cash",
                "created_at": "2026-10-10T10:00:00Z",
            },
            (storage.CUSTOMER_ORDERS, "ord-2"): {
                "vendor_id": "vendor-1",
                "customer_id": "cust-2",
                "vendor_name": "Fresh Mart",
                "customer_name": "Ravi Kumar",
                "customer_phone": "9112233445",
                "batch_id": "batch-2",
                "order_reference": "LS-BATCH2",
                "item_id": "item-1",
                "item_name": "Organic Rice",
                "quantity": 1,
                "item_unit_price": 100,
                "subtotal": 100,
                "discount_amount": 0,
                "total_price": 100,
                "due_amount": 100,
                "status": "cancelled",
                "payment_status": "pending",
                "payment_method": "cash",
                "created_at": "2026-10-10T11:00:00Z",
            },
        }
        patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(auth_utils, "decode_token", lambda token: {"sub": token, "role": "vendor" if token.startswith("vendor") else "customer"}),
        ]
        for module in (billing, promotions, shops):
            patches.extend([
                patch.object(module, "doc", self.store.doc),
                patch.object(module, "col", self.store.col),
                patch.object(module, "db", lambda: self.store),
                patch.object(module.firestore, "transactional", self.store.transactional),
            ])
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.register_blueprint(billing.billing_bp)
        app.register_blueprint(promotions.promotions_bp)
        self.client = app.test_client()

    def headers(self, user="vendor-1"):
        return {"Authorization": f"Bearer {user}"}

    def test_customer_search_and_eligible_orders_exclude_cancelled(self):
        res = self.client.get("/vendors/customers/search?q=Ravi", headers=self.headers())
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json), 2)
        phones = {c["customer_phone"] for c in res.json}
        self.assertEqual(phones, {"9988776655", "9112233445"})

        by_phone = self.client.get("/vendors/customers/search?q=998877", headers=self.headers())
        self.assertEqual(len(by_phone.json), 1)
        self.assertEqual(by_phone.json[0]["customer_id"], "cust-1")

        # Cancelled order excluded from eligible orders
        orders_c2 = self.client.get("/vendors/customers/cust-2/orders", headers=self.headers())
        self.assertEqual(orders_c2.status_code, 200)
        self.assertEqual(orders_c2.json, [])

        orders_c1 = self.client.get("/vendors/customers/cust-1/orders", headers=self.headers())
        self.assertEqual(len(orders_c1.json), 1)
        self.assertEqual(orders_c1.json[0]["product_promotion_discount"], 20.0)

    def test_idempotent_bill_generation_from_order(self):
        first = self.client.post(
            "/vendors/bills/from-order",
            json={"order_id": "ord-1", "notes": "Deliver by evening"},
            headers=self.headers(),
        )
        self.assertEqual(first.status_code, 201)
        self.assertFalse(first.json["already_exists"])
        self.assertEqual(first.json["subtotal"], 200.0)
        self.assertEqual(first.json["product_promotion_discount"], 20.0)
        self.assertEqual(first.json["grand_total"], 180.0)
        self.assertEqual(first.json["customer_phone"], "9988776655")

        # Second call returns existing bill idempotently
        second = self.client.post(
            "/bills",
            json={"order_id": "ord-1"},
            headers=self.headers(),
        )
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json["already_exists"])
        self.assertEqual(second.json["id"], first.json["id"])

        # Cancelled order rejected
        cancelled = self.client.post(
            "/vendors/bills/from-order",
            json={"order_id": "ord-2"},
            headers=self.headers(),
        )
        self.assertEqual(cancelled.status_code, 409)

    def test_manual_discount_percentage_and_fixed_sync_bill_and_invoice(self):
        bill = self.client.post(
            "/vendors/bills/from-order",
            json={"order_id": "ord-1"},
            headers=self.headers(),
        ).json

        # Apply 15% manual discount on original subtotal 200 -> 30 off, total 170
        pct = self.client.put(
            "/vendors/orders/ord-1/discount",
            json={"discount_type": "percentage", "discount_value": 15, "reason": "Loyalty"},
            headers=self.headers(),
        )
        self.assertEqual(pct.status_code, 200)
        self.assertEqual(pct.json["subtotal"], 200.0)
        self.assertEqual(pct.json["manual_discount"], 30.0)
        self.assertEqual(pct.json["manual_discount_type"], "percentage")
        self.assertEqual(pct.json["manual_discount_value"], 15.0)
        self.assertEqual(pct.json["manual_discount_reason"], "Loyalty")
        self.assertEqual(pct.json["total"], 170.0)

        # Edit to fixed ₹50 -> recalculates from original subtotal 200 -> 150 (never double-subtracted!)
        fixed = self.client.put(
            "/vendors/orders/ord-1/discount",
            json={"discount_type": "fixed", "discount_value": 50, "reason": "Festival"},
            headers=self.headers(),
        )
        self.assertEqual(fixed.status_code, 200)
        self.assertEqual(fixed.json["manual_discount"], 50.0)
        self.assertEqual(fixed.json["total"], 150.0)

        # Linked bill was synced
        bill_detail = self.client.get(f"/bills/{bill['id']}", headers=self.headers()).json
        self.assertEqual(bill_detail["manual_discount"], 50.0)
        self.assertEqual(bill_detail["grand_total"], 150.0)

        # Audit records created
        audits = [v for (c, _), v in self.store.data.items() if c == "order_discount_changes"]
        self.assertEqual(len(audits), 2)

        # Invalid percentage > 100
        bad_pct = self.client.put(
            "/vendors/orders/ord-1/discount",
            json={"discount_type": "percentage", "discount_value": 105},
            headers=self.headers(),
        )
        self.assertEqual(bad_pct.status_code, 422)

    def test_promotions_succeed_without_city_id_and_give_distinct_errors(self):
        now = datetime.now(timezone.utc)
        starts = (now + timedelta(minutes=5)).isoformat()
        ends = (now + timedelta(days=5)).isoformat()

        # Shop promotion without vendor.city_id
        shop_promo = self.client.post(
            "/promotions",
            json={
                "target_type": "shop",
                "title": "Weekend Offer",
                "discount_type": "percentage",
                "discount_value": 10,
                "starts_at": starts,
                "ends_at": ends,
            },
            headers=self.headers(),
        )
        self.assertEqual(shop_promo.status_code, 201)

        # Product promotion without product.city_id
        prod_promo = self.client.post(
            "/promotions",
            json={
                "target_type": "product",
                "product_id": "item-1",
                "title": "Rice Deal",
                "discount_type": "fixed",
                "discount_value": 15,
                "starts_at": starts,
                "ends_at": ends,
            },
            headers=self.headers(),
        )
        self.assertEqual(prod_promo.status_code, 201)

        # Missing product_id gives actionable message (not document ID error)
        missing_prod = self.client.post(
            "/promotions",
            json={
                "target_type": "product",
                "title": "Missing Product",
                "discount_type": "fixed",
                "discount_value": 10,
                "starts_at": starts,
                "ends_at": ends,
            },
            headers=self.headers(),
        )
        self.assertEqual(missing_prod.status_code, 422)
        self.assertIn("Select a product", missing_prod.json["detail"])
