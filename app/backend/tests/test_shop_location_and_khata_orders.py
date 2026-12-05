"""Tests for vendor shop location management and Khata order-level payment mapping/sorting."""
import copy
import threading
import unittest
from functools import wraps
from unittest.mock import patch

from flask import Flask
import auth_utils
import db as storage
from routes import khata, notifications, shops, vendors


class Snapshot:
    def __init__(self, ref, data):
        self.reference, self.id = ref, ref.id
        self.exists = data is not None
        self.data = copy.deepcopy(data)

    def to_dict(self):
        return copy.deepcopy(self.data)


class Ref:
    def __init__(self, store, collection, identifier):
        self.store, self.collection, self.id = store, collection, identifier

    @property
    def key(self):
        return self.collection, self.id

    def get(self, transaction=None):
        if transaction:
            transaction.read()
        return Snapshot(self, self.store.data.get(self.key))

    def set(self, data, merge=False):
        if merge and self.key in self.store.data:
            merged = copy.deepcopy(self.store.data[self.key])
            merged.update(copy.deepcopy(data))
            self.store.data[self.key] = merged
        else:
            self.store.data[self.key] = copy.deepcopy(data)


class Query:
    def __init__(self, store, collection, filters=()):
        self.store, self.collection, self.filters = store, collection, filters

    def where(self, *, filter):
        return Query(
            self.store,
            self.collection,
            self.filters + ((filter.field_path, filter.value),),
        )

    def stream(self):
        return [
            Snapshot(Ref(self.store, self.collection, identifier), value)
            for (collection, identifier), value in list(self.store.data.items())
            if collection == self.collection
            and all(value.get(field) == expected for field, expected in self.filters)
        ]


class Collection:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def document(self, identifier=None):
        if identifier is None:
            self.store.seq += 1
            identifier = f"doc_{self.store.seq}"
        return Ref(self.store, self.name, identifier)

    def where(self, *, filter):
        return Query(self.store, self.name).where(filter=filter)

    def stream(self):
        return Query(self.store, self.name).stream()


class Transaction:
    def __init__(self, store):
        self.store, self.writes, self.reads = store, [], 0
        self.version = store.version

    def read(self):
        self.reads += 1
        if self.store.version != self.version:
            raise RuntimeError("Concurrent write")

    def get(self, query):
        self.read()
        return query.stream()

    def _queue(self, op, ref, data, merge=False):
        self.writes.append((op, ref.key, copy.deepcopy(data), merge))

    def set(self, ref, data, merge=False):
        self._queue("set", ref, data, merge)

    def update(self, ref, data):
        self._queue("update", ref, data, True)

    def create(self, ref, data):
        self._queue("create", ref, data, False)

    def commit(self):
        with self.store.lock:
            if self.reads and self.store.version != self.version:
                raise RuntimeError("Concurrent write")
            for op, key, data, merge in self.writes:
                if op == "create" and key in self.store.data:
                    raise RuntimeError("Already exists")
                if op == "update" and key not in self.store.data:
                    raise RuntimeError("Missing document")
                if merge and key in self.store.data:
                    merged = copy.deepcopy(self.store.data[key])
                    merged.update(data)
                    self.store.data[key] = merged
                else:
                    self.store.data[key] = data
            self.store.version += 1


class Store:
    def __init__(self):
        self.data, self.seq, self.version, self.lock = {}, 0, 0, threading.Lock()

    def collection(self, name):
        return Collection(self, name)

    def transaction(self):
        return Transaction(self)


def transactional(fn):
    @wraps(fn)
    def runner(transaction, *args, **kwargs):
        result = fn(transaction, *args, **kwargs)
        transaction.commit()
        return result

    return runner


class ShopLocationAndKhataOrdersTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.data[(storage.USERS, "vendor1")] = {
            "role": "vendor",
            "full_name": "Ramesh",
            "shop_name": "Ramesh Kirana",
            "shop_address": "Old Market Road",
            "latitude": 12.9716,
            "longitude": 77.5946,
            "city_id": "blr",
        }
        self.store.data[(storage.USERS, "vendor2")] = {
            "role": "vendor",
            "full_name": "Suresh",
            "shop_name": "Suresh Mart",
        }
        self.store.data[(storage.USERS, "cust1")] = {
            "role": "customer",
            "full_name": "Asha",
        }
        self.store.data[(storage.SHOP_ITEMS, "item1")] = {
            "vendor_id": "vendor1",
            "name": "Rice 1kg",
            "price": 75.0,
            "stock_quantity": 20,
            "is_available": True,
            "city_id": "blr",
        }
        self.ledger_id = "vendor1_cust1"
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "vendor_name": "Ramesh Kirana",
            "customer_name": "Asha",
            "balance": 350.0,
            "status": "active",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord1")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-101",
            "item_name": "Atta 5kg",
            "total_price": 200.0,
            "partial_amount_paid": 0.0,
            "due_amount": 200.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-01T10:00:00Z",
            "updated_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord2")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-102",
            "item_name": "Oil 1L",
            "total_price": 150.0,
            "partial_amount_paid": 0.0,
            "due_amount": 150.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-03T10:00:00Z",
            "updated_at": "2026-12-04T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_other")] = {
            "vendor_id": "vendor2",
            "customer_id": "cust1",
            "khata_ledger_id": "vendor2_cust1",
            "order_reference": "ORD-999",
            "total_price": 500.0,
            "partial_amount_paid": 0.0,
            "due_amount": 500.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-02T10:00:00Z",
        }

        self.app = Flask(__name__)
        self.app.register_blueprint(khata.khata_bp)
        self.app.register_blueprint(vendors.vendors_bp)
        self.app.register_blueprint(shops.shops_bp)
        self.app.register_blueprint(notifications.notifications_bp)
        self.client = self.app.test_client()

        def decode_token(token):
            roles = {"vendor1": "vendor", "vendor2": "vendor", "cust1": "customer"}
            return {"sub": token, "role": roles[token]}

        self.patches = [
            patch.object(storage, "db", return_value=self.store),
            patch.object(storage, "col", self.store.collection),
            patch.object(storage, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(khata, "db", return_value=self.store),
            patch.object(khata, "col", self.store.collection),
            patch.object(khata, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(notifications, "col", self.store.collection),
            patch.object(notifications, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(vendors, "db", return_value=self.store),
            patch.object(vendors, "col", self.store.collection),
            patch.object(vendors, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(shops, "col", self.store.collection),
            patch.object(shops, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(khata.firestore, "transactional", transactional),
            patch.object(vendors.firestore, "transactional", transactional),
            patch.object(auth_utils, "decode_token", side_effect=decode_token),
            patch.object(khata, "deliver_push"),
            patch.object(vendors, "deliver_push"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _headers(self, uid):
        return {"Authorization": f"Bearer {uid}"}

    # ── Shop Location Tests ──────────────────────────────────────────────────

    def test_vendor_updates_location_with_gps_and_propagates_to_shop_items(self):
        resp = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("vendor1"),
            json={
                "house_number": "12A",
                "street": "MG Road",
                "area": "Indiranagar",
                "city": "Bengaluru",
                "district": "Bengaluru Urban",
                "state": "Karnataka",
                "pincode": "560038",
                "country": "India",
                "latitude": 12.9784,
                "longitude": 77.6408,
                "location_source": "gps",
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["latitude"], 12.9784)
        self.assertEqual(body["longitude"], 77.6408)
        self.assertEqual(body["location_source"], "gps")
        self.assertIn("MG Road", body["shop_address"])
        self.assertEqual(body["pincode"], "560038")

        get_resp = self.client.get("/vendors/shop-location", headers=self._headers("vendor1"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.get_json()["latitude"], 12.9784)

        shops_resp = self.client.get("/shops")
        self.assertEqual(shops_resp.status_code, 200)
        item = shops_resp.get_json()[0]
        self.assertEqual(item["vendor_latitude"], 12.9784)
        self.assertEqual(item["vendor_longitude"], 77.6408)
        self.assertIn("MG Road", item["vendor_shop_description"])

    def test_manual_address_preserves_existing_coordinates_and_rejects_invalid(self):
        resp = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("vendor1"),
            json={
                "shop_address": "44 Residency Road, Bengaluru",
                "city": "Bengaluru",
                "location_source": "manual",
            },
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["shop_address"], "44 Residency Road, Bengaluru")
        self.assertEqual(body["latitude"], 12.9716)
        self.assertEqual(body["longitude"], 77.5946)

        bad_zero = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("vendor1"),
            json={"shop_address": "Valid", "latitude": 0, "longitude": 0},
        )
        self.assertEqual(bad_zero.status_code, 422)

        bad_range = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("vendor1"),
            json={"shop_address": "Valid", "latitude": 95.0, "longitude": 77.0},
        )
        self.assertEqual(bad_range.status_code, 422)

    def test_shop_location_authorization_enforced(self):
        cust_resp = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("cust1"),
            json={"shop_address": "Hack", "latitude": 12.0, "longitude": 77.0},
        )
        self.assertEqual(cust_resp.status_code, 403)

        other_vendor = self.client.put(
            "/vendors/shop-location",
            headers=self._headers("vendor2"),
            json={"vendor_id": "vendor1", "shop_address": "Hijack"},
        )
        self.assertEqual(other_vendor.status_code, 403)

    # ── Khata Order Mapping, Cash & Sorting Tests ────────────────────────────

    def test_customer_cash_payment_linked_to_order_and_vendor_approval_settles(self):
        submit = self.client.post(
            "/khata/transactions",
            headers={**self._headers("cust1"), "Idempotency-Key": "cust-cash-ord1"},
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 100.0,
                "payment_method": "cash",
                "description": "Cash partial payment for ORD-101",
                "order_id": "ord1",
            },
        )
        self.assertEqual(submit.status_code, 201)
        txn = submit.get_json()
        self.assertEqual(txn["status"], "pending")
        self.assertEqual(txn["order_id"], "ord1")

        # Ledger balance & order must NOT be marked settled before vendor approval.
        self.assertEqual(
            self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"],
            350.0,
        )
        self.assertEqual(
            self.store.data[(storage.CUSTOMER_ORDERS, "ord1")]["payment_status"],
            "pending",
        )

        orders_before = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders",
            headers=self._headers("cust1"),
        ).get_json()
        ord1_before = next(o for o in orders_before if o["order_id"] == "ord1")
        self.assertEqual(ord1_before["khata_payment_status"], "awaiting_vendor_confirmation")
        self.assertEqual(ord1_before["pending_payment_amount"], 100.0)

        # Duplicate idempotency retry returns 200 without creating a second txn.
        retry = self.client.post(
            "/khata/transactions",
            headers={**self._headers("cust1"), "Idempotency-Key": "cust-cash-ord1"},
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 100.0,
                "payment_method": "cash",
                "description": "Cash partial payment for ORD-101",
                "order_id": "ord1",
            },
        )
        self.assertEqual(retry.status_code, 200)

        # Vendor approves payment -> ledger & order updated atomically.
        approve = self.client.post(
            f"/khata/transactions/{txn['uid']}/approve",
            headers=self._headers("vendor1"),
        )
        self.assertEqual(approve.status_code, 200)
        self.assertEqual(
            self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"],
            250.0,
        )
        ord1_after = self.store.data[(storage.CUSTOMER_ORDERS, "ord1")]
        self.assertEqual(ord1_after["partial_amount_paid"], 100.0)
        self.assertEqual(ord1_after["due_amount"], 100.0)
        self.assertEqual(ord1_after["payment_status"], "partially_paid")

    def test_vendor_receive_payment_multi_order_allocation_and_validation(self):
        # Reject unrelated order.
        bad_order = self.client.post(
            "/khata/transactions",
            headers=self._headers("vendor1"),
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 50.0,
                "payment_method": "cash",
                "description": "Wrong order",
                "order_id": "ord_other",
            },
        )
        self.assertEqual(bad_order.status_code, 403)

        # Reject allocation exceeding order outstanding.
        too_much = self.client.post(
            "/khata/transactions",
            headers=self._headers("vendor1"),
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 250.0,
                "payment_method": "cash",
                "description": "Overpay ord1",
                "order_id": "ord1",
            },
        )
        self.assertEqual(too_much.status_code, 409)

        # Multi-order allocation: settle ord1 (200) + partial ord2 (50).
        ok_resp = self.client.post(
            "/khata/transactions",
            headers=self._headers("vendor1"),
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 250.0,
                "payment_method": "cash",
                "description": "Cash received across ORD-101 and ORD-102",
                "order_allocations": {"ord1": 200.0, "ord2": 50.0},
            },
        )
        self.assertEqual(ok_resp.status_code, 201)
        self.assertEqual(
            self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"],
            100.0,
        )
        self.assertEqual(
            self.store.data[(storage.CUSTOMER_ORDERS, "ord1")]["payment_status"],
            "paid",
        )
        self.assertEqual(
            self.store.data[(storage.CUSTOMER_ORDERS, "ord2")]["payment_status"],
            "partially_paid",
        )
        self.assertEqual(
            self.store.data[(storage.CUSTOMER_ORDERS, "ord2")]["due_amount"],
            100.0,
        )

    def test_khata_orders_sorting_options(self):
        newest = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders?sort_by=newest",
            headers=self._headers("vendor1"),
        ).get_json()
        self.assertEqual([o["order_id"] for o in newest], ["ord2", "ord1"])

        oldest = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders?sort_by=oldest",
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual([o["order_id"] for o in oldest], ["ord1", "ord2"])

        price_asc = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders?sort_by=price_asc",
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual([o["order_id"] for o in price_asc], ["ord2", "ord1"])

        price_desc = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders?sort_by=price_desc",
            headers=self._headers("vendor1"),
        ).get_json()
        self.assertEqual([o["order_id"] for o in price_desc], ["ord1", "ord2"])

    def test_notifications_include_stable_order_id_for_owning_user_only(self):
        self.store.data[(storage.NOTIFICATIONS, "notif_cust")] = {
            "user_id": "cust1",
            "type": "order_status",
            "title": "Order delivered",
            "body": "Your order was delivered",
            "reference_id": "ord1",
            "is_read": False,
            "created_at": "2026-12-05T10:00:00Z",
        }
        self.store.data[(storage.NOTIFICATIONS, "notif_other")] = {
            "user_id": "vendor2",
            "type": "order_status",
            "title": "Other order",
            "body": "Other",
            "reference_id": "ord_other",
            "is_read": False,
            "created_at": "2026-12-05T10:00:00Z",
        }
        resp = self.client.get("/notifications", headers=self._headers("cust1"))
        self.assertEqual(resp.status_code, 200)
        items = resp.get_json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["order_id"], "ord1")
        self.assertEqual(items[0]["reference_id"], "ord1")
