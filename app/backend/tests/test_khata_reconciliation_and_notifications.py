"""Regression tests for Khata multi-order equal allocation, reconciliation, and workspace notifications."""
import copy
import threading
import unittest
from functools import wraps
from unittest.mock import patch

from flask import Flask
import auth_utils
import db as storage
from routes import khata, notifications
from services.khata_allocation import allocate_equal_paise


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

    def commit(self):
        with self.store.lock:
            if self.reads and self.store.version != self.version:
                raise RuntimeError("Concurrent write")
            for op, key, data, merge in self.writes:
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


class KhataReconciliationAndNotificationsTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.data[(storage.USERS, "vendor1")] = {
            "role": "vendor",
            "full_name": "Ramesh",
            "shop_name": "Ramesh Kirana",
        }
        self.store.data[(storage.USERS, "cust1")] = {
            "role": "customer",
            "full_name": "Asha",
        }
        self.ledger_id = "vendor1_cust1"
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "vendor_name": "Ramesh Kirana",
            "customer_name": "Asha",
            "balance": 1000.0,
            "status": "active",
        }

        self.app = Flask(__name__)
        self.app.register_blueprint(khata.khata_bp)
        self.app.register_blueprint(notifications.notifications_bp)
        self.client = self.app.test_client()

        def decode_token(token):
            roles = {"vendor1": "vendor", "cust1": "customer"}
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
            patch.object(khata.firestore, "transactional", transactional),
            patch.object(auth_utils, "decode_token", side_effect=decode_token),
            patch.object(khata, "deliver_push"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _headers(self, uid):
        return {"Authorization": f"Bearer {uid}"}

    def test_600_across_3_pending_orders_of_10_allocates_200_each(self):
        # 7 already paid orders + 3 pending orders totaling ₹1,000 (400 + 300 + 300).
        for idx in range(1, 8):
            self.store.data[(storage.CUSTOMER_ORDERS, f"paid_{idx}")] = {
                "vendor_id": "vendor1",
                "customer_id": "cust1",
                "khata_ledger_id": self.ledger_id,
                "order_reference": f"ORD-P{idx}",
                "total_price": 100.0,
                "partial_amount_paid": 100.0,
                "due_amount": 0.0,
                "payment_method": "khata",
                "payment_status": "paid",
                "status": "delivered",
                "created_at": f"2026-12-0{idx}T10:00:00Z",
            }
        dues = {"pend_1": 400.0, "pend_2": 300.0, "pend_3": 300.0}
        for oid, due in dues.items():
            self.store.data[(storage.CUSTOMER_ORDERS, oid)] = {
                "vendor_id": "vendor1",
                "customer_id": "cust1",
                "khata_ledger_id": self.ledger_id,
                "order_reference": oid.upper(),
                "item_name": f"Item {oid}",
                "total_price": due,
                "partial_amount_paid": 0.0,
                "due_amount": due,
                "payment_method": "khata",
                "payment_status": "pending",
                "status": "delivered",
                "created_at": "2026-12-04T10:00:00Z",
            }

        resp = self.client.post(
            "/khata/transactions",
            headers={**self._headers("vendor1"), "Idempotency-Key": "pay-600"},
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 600.0,
                "payment_method": "cash",
                "description": "Cash ₹600 across 3 pending orders",
                "order_ids": ["pend_1", "pend_2", "pend_3"],
            },
        )
        self.assertEqual(resp.status_code, 201)
        body = resp.get_json()
        self.assertEqual(body["allocation_status"], "multi_order")
        self.assertEqual(
            body["order_allocations"],
            {"pend_1": 200.0, "pend_2": 200.0, "pend_3": 200.0},
        )
        self.assertEqual(
            self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"],
            400.0,
        )
        for oid, orig_due in dues.items():
            order = self.store.data[(storage.CUSTOMER_ORDERS, oid)]
            self.assertEqual(order["partial_amount_paid"], 200.0)
            self.assertEqual(order["due_amount"], orig_due - 200.0)
            self.assertEqual(order["payment_status"], "partially_paid")

        # Other 7 orders untouched.
        for idx in range(1, 8):
            self.assertEqual(
                self.store.data[(storage.CUSTOMER_ORDERS, f"paid_{idx}")]["partial_amount_paid"],
                100.0,
            )

        # Idempotent retry returns 200 without double-applying.
        retry = self.client.post(
            "/khata/transactions",
            headers={**self._headers("vendor1"), "Idempotency-Key": "pay-600"},
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 600.0,
                "payment_method": "cash",
                "description": "Cash ₹600 across 3 pending orders",
                "order_ids": ["pend_1", "pend_2", "pend_3"],
            },
        )
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(
            self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"],
            400.0,
        )

        # Enriched transaction history includes order_summaries for all 3 orders.
        txns = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/transactions",
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual(len(txns[0]["order_summaries"]), 3)

    def test_equal_allocation_caps_and_redistributes_with_paise_precision(self):
        # Total 500 paise (₹5.00) across 3 orders: 100 paise due, 250 paise due, 300 paise due.
        # Ord1 capped at 100 -> remaining 400 split across Ord2 & Ord3 -> 200 each.
        alloc = allocate_equal_paise(
            500,
            [("ord1", 100), ("ord2", 250), ("ord3", 300)],
        )
        self.assertEqual(alloc, {"ord1": 100, "ord2": 200, "ord3": 200})

    def test_reconcile_unambiguous_zero_balance_with_unpaid_order_and_preserve_ambiguous(self):
        # Screenshot 2 scenario: ledger balance 0.0, unlinked cash payment 259.0, 1 unpaid order 259.0.
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 0.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_259")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-259",
            "total_price": 259.0,
            "partial_amount_paid": 0.0,
            "due_amount": 259.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.KHATA_TRANSACTIONS, "legacy_cash_259")] = {
            "ledger_id": self.ledger_id,
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "type": "debit",
            "amount": 259.0,
            "payment_method": "cash",
            "status": "confirmed",
            "description": "Cash received",
            "created_at": "2026-12-02T10:00:00Z",
        }

        rec = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/reconcile",
            headers=self._headers("cust1"),
        )
        self.assertEqual(rec.status_code, 200)
        body = rec.get_json()
        self.assertEqual(body["orders_outstanding_total"], 0.0)
        self.assertEqual(body["ambiguous_unlinked_transactions"], [])
        self.assertEqual(
            self.store.data[(storage.CUSTOMER_ORDERS, "ord_259")]["payment_status"],
            "paid",
        )
        self.assertEqual(
            self.store.data[(storage.KHATA_TRANSACTIONS, "legacy_cash_259")]["allocation_status"],
            "linked",
        )

    def test_workspace_notifications_filtering_and_validation(self):
        self.store.data[(storage.NOTIFICATIONS, "n_cust")] = {
            "user_id": "cust1",
            "type": "order_status",
            "workspace_type": "customer",
            "title": "Delivered",
            "body": "Order delivered",
            "reference_id": "ord1",
            "is_read": False,
            "created_at": "2026-12-05T10:00:00Z",
        }
        self.store.data[(storage.NOTIFICATIONS, "n_vend")] = {
            "user_id": "cust1",
            "type": "new_order",
            "workspace_type": "vendor",
            "title": "New order",
            "body": "New shop order",
            "reference_id": "ord2",
            "is_read": False,
            "created_at": "2026-12-05T11:00:00Z",
        }
        cust_only = self.client.get(
            "/notifications?workspace_type=customer",
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual([n["uid"] for n in cust_only], ["n_cust"])

        vend_only = self.client.get(
            "/notifications?workspace_type=vendor",
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual([n["uid"] for n in vend_only], ["n_vend"])

        invalid = self.client.get(
            "/notifications?workspace_type=admin",
            headers=self._headers("cust1"),
        )
        self.assertEqual(invalid.status_code, 422)
