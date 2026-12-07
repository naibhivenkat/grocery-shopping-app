"""Regression tests for Khata multi-order equal allocation, reconciliation, and workspace notifications."""
import copy
import threading
import unittest
from functools import wraps
from unittest.mock import patch

from flask import Flask
import auth_utils
import db as storage
from routes import khata, notifications, vendors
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

    def create(self, ref, data):
        self._queue("set", ref, data, False)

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
        self.app.register_blueprint(vendors.vendors_bp)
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
            patch.object(vendors, "db", return_value=self.store),
            patch.object(vendors, "col", self.store.collection),
            patch.object(vendors, "doc", lambda c, i: Ref(self.store, c, i)),
            patch.object(notifications, "col", self.store.collection),
            patch.object(notifications, "doc", lambda c, i: Ref(self.store, c, i)),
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


    def _seed_khata_order_request(self, req_id="req_k1", order_id="ord_k1", vendor_id="vendor1", customer_id="cust1", amount=400.0):
        self.store.data[(storage.SHOP_ITEMS, "item_k1")] = {
            "vendor_id": vendor_id,
            "name": "Atta 10kg",
            "price": amount,
            "stock_quantity": 5,
            "is_available": True,
        }
        self.store.data[(storage.CUSTOMER_ORDERS, order_id)] = {
            "vendor_id": vendor_id,
            "customer_id": customer_id,
            "customer_name": "Customer One",
            "shop_name": "Vendor Shop",
            "item_id": "item_k1",
            "item_name": "Atta 10kg",
            "quantity": 1,
            "total_price": amount,
            "partial_amount_paid": 0.0,
            "due_amount": amount,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "pending",
            "khata_approval_status": "pending",
            "khata_request_id": req_id,
            "order_reference": f"ORD-{order_id}",
            "created_at": "2026-12-05T10:00:00Z",
        }
        self.store.data[("khata_order_requests", req_id)] = {
            "request_id": req_id,
            "batch_id": req_id,
            "order_ids": [order_id],
            "order_reference": f"ORD-{order_id}",
            "vendor_id": vendor_id,
            "customer_id": customer_id,
            "customer_name": "Customer One",
            "amount": amount,
            "amount_paise": int(round(amount * 100)),
            "status": "pending",
            "created_at": "2026-12-05T10:00:00Z",
        }

    def test_khata_order_notification_has_order_id_and_vendor_accept_reject_rbac_and_idempotency(self):
        from notification_delivery import notification_data

        # 1. Order-related notification includes stable order_id and workspace_type
        notif = notification_data(
            "vendor1",
            "khata_order_request",
            "New Khata order request",
            "Requested Khata order",
            "ord_k1",
        )
        self.assertEqual(notif["order_id"], "ord_k1")
        self.assertEqual(notif["reference_id"], "ord_k1")
        self.assertEqual(notif["workspace_type"], "vendor")

        # 2. Seed pending Khata order request
        self._seed_khata_order_request(req_id="req_accept", order_id="ord_accept")

        # Customer cannot perform vendor-only approval
        cust_resp = self.client.post(
            "/vendors/khata/order-requests/req_accept/decision",
            json={"decision": "accepted"},
            headers=self._headers("cust1"),
        )
        self.assertEqual(cust_resp.status_code, 403)

        # Unrelated vendor cannot access/approve another shop's request
        self.store.data[(storage.USERS, "vendor2")] = {
            "uid": "vendor2",
            "role": "vendor",
            "full_name": "Other Vendor",
        }
        other_resp = self.client.post(
            "/vendors/khata/order-requests/req_accept/decision",
            json={"decision": "accepted"},
            headers=self._headers("vendor2"),
        )
        self.assertEqual(other_resp.status_code, 403)

        # Non-existent request returns 404
        missing_resp = self.client.post(
            "/vendors/khata/order-requests/nonexistent_req/decision",
            json={"decision": "accepted"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(missing_resp.status_code, 404)

        # Authorized vendor accepts request -> order & Khata updated, customer notified with order_id
        acc = self.client.post(
            "/vendors/khata/order-requests/req_accept/decision",
            json={"decision": "accepted"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(acc.status_code, 200)
        order = self.store.data[(storage.CUSTOMER_ORDERS, "ord_accept")]
        self.assertEqual(order["khata_approval_status"], "accepted")
        self.assertEqual(order["status"], "confirmed")
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 1400.0)

        cust_notifs = self.client.get(
            "/notifications?workspace_type=customer",
            headers=self._headers("cust1"),
        ).get_json()
        acc_notif = next(n for n in cust_notifs if n["type"] == "khata_order_accepted")
        self.assertEqual(acc_notif["order_id"], "ord_accept")

        # Duplicate acceptance is idempotent (200) and does not double-charge Khata
        dup_acc = self.client.post(
            "/vendors/khata/order-requests/req_accept/decision",
            json={"decision": "accepted"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(dup_acc.status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 1400.0)

        # Conflicting rejection after acceptance returns 409
        conflict_rej = self.client.post(
            "/vendors/khata/order-requests/req_accept/decision",
            json={"decision": "rejected"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(conflict_rej.status_code, 409)

        # 3. Rejection flow restores stock, marks order rejected with 0 due, leaves ledger unchanged
        self._seed_khata_order_request(req_id="req_reject", order_id="ord_reject")
        rej = self.client.post(
            "/vendors/khata/order-requests/req_reject/decision",
            json={"decision": "rejected", "reason": "Out of credit"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(rej.status_code, 200)
        rej_order = self.store.data[(storage.CUSTOMER_ORDERS, "ord_reject")]
        self.assertEqual(rej_order["khata_approval_status"], "rejected")
        self.assertEqual(rej_order["status"], "rejected")
        self.assertEqual(rej_order["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, "item_k1")]["stock_quantity"], 6)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 1400.0)

        cust_notifs_after = self.client.get(
            "/notifications?workspace_type=customer",
            headers=self._headers("cust1"),
        ).get_json()
        rej_notif = next(n for n in cust_notifs_after if n["type"] == "khata_order_rejected")
        self.assertEqual(rej_notif["order_id"], "ord_reject")

    def test_sequential_400_then_150_payment_allocation_and_duplicate_guard(self):
        # Initial state: Order A = ₹400, Order B = ₹400, Ledger balance = ₹800.
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 800.0
        for oid in ("ord_a", "ord_b"):
            self.store.data[(storage.CUSTOMER_ORDERS, oid)] = {
                "vendor_id": "vendor1",
                "customer_id": "cust1",
                "khata_ledger_id": self.ledger_id,
                "order_reference": f"ORD-{oid.upper()}",
                "total_price": 400.0,
                "partial_amount_paid": 0.0,
                "due_amount": 400.0,
                "payment_method": "khata",
                "payment_status": "pending",
                "status": "confirmed",
                "created_at": "2026-12-01T10:00:00Z",
            }

        # Payment 1: Vendor records ₹400 cash against Order A (default sequential single-order)
        p1 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 400.0,
                "payment_method": "cash",
                "description": "Cash ₹400",
                "order_id": "ord_a",
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "seq-p1"},
        )
        self.assertEqual(p1.status_code, 201)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_a")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_a")]["payment_status"], "paid")
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_b")]["due_amount"], 400.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 400.0)

        # Payment 2: Customer submits ₹150 cash payment against remaining Order B, vendor approves
        p2 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 150.0,
                "payment_method": "cash",
                "description": "Cash ₹150",
                "order_id": "ord_b",
            },
            headers={**self._headers("cust1"), "Idempotency-Key": "seq-p2"},
        )
        self.assertEqual(p2.status_code, 201)
        txn2_id = p2.get_json()["uid"]

        # Duplicate customer submission with same Idempotency-Key does not create a second pending txn
        p2_dup = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 150.0,
                "payment_method": "cash",
                "description": "Cash ₹150",
                "order_id": "ord_b",
            },
            headers={**self._headers("cust1"), "Idempotency-Key": "seq-p2"},
        )
        self.assertEqual(p2_dup.status_code, 200)

        # Vendor approves the ₹150 payment
        approve = self.client.post(
            f"/khata/transactions/{txn2_id}/approve",
            json={},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(approve.status_code, 200)
        # Duplicate approval does not allocate twice
        approve_dup = self.client.post(
            f"/khata/transactions/{txn2_id}/approve",
            json={},
            headers=self._headers("vendor1"),
        )
        self.assertIn(approve_dup.status_code, (200, 409))

        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_b")]["due_amount"], 250.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_b")]["payment_status"], "partially_paid")
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 250.0)

        # Customer and vendor see the exact same balance (₹250.0)
        cust_ledgers = self.client.get("/khata/ledgers", headers=self._headers("cust1")).get_json()
        vend_ledgers = self.client.get("/khata/ledgers", headers=self._headers("vendor1")).get_json()
        self.assertEqual(cust_ledgers[0]["balance"], 250.0)
        self.assertEqual(vend_ledgers[0]["balance"], 250.0)

    def test_khata_order_appears_in_vendor_orders_and_fcm_matches_inbox(self):
        from notification_delivery import notification_data, deliver_push

        self._seed_khata_order_request(req_id="req_vis", order_id="ord_vis")
        self.store.data[(storage.USERS, "vendor1")]["fcm_tokens"] = ["tok_v1"]
        self.store.data[("device_tokens", __import__("hashlib").sha256(b"tok_v1").hexdigest())] = {
            "user_id": "vendor1",
        }

        event = notification_data(
            "vendor1",
            "khata_order_request",
            "New Khata order request",
            "Customer requested Khata order",
            "ord_vis",
        )
        self.store.data[(storage.NOTIFICATIONS, "n_vis")] = event

        with patch("notification_delivery.messaging.send") as mock_send:
            deliver_push(event, lookup=lambda c, i: Ref(self.store, c, i))
            self.assertEqual(mock_send.call_count, 1)
            msg = mock_send.call_args.args[0]
            self.assertEqual(msg.data["order_id"], "ord_vis")
            self.assertEqual(msg.data["workspace_type"], "vendor")

        # Vendor inbox notification survives refresh and includes order_id
        vend_notifs = self.client.get(
            "/notifications?workspace_type=vendor",
            headers=self._headers("vendor1"),
        ).get_json()
        target_notif = next(n for n in vend_notifs if n["uid"] == "n_vis")
        self.assertEqual(target_notif["order_id"], "ord_vis")
        self.assertEqual(target_notif["workspace_type"], "vendor")

        # Vendor Orders list includes pending Khata order with allowed_actions=[]
        v_orders = self.client.get("/vendors/orders", headers=self._headers("vendor1")).get_json()
        vis_order = next(o for o in v_orders if o["uid"] == "ord_vis")
        self.assertEqual(vis_order["khata_approval_status"], "pending")
        self.assertEqual(vis_order["allowed_actions"], [])

    def test_shop_discovery_enrichment_coordinates_address_and_ratings(self):
        from routes import shops as shops_route

        self.app.register_blueprint(shops_route.shops_bp)
        with (
            patch.object(shops_route, "col", self.store.collection),
            patch.object(shops_route, "doc", lambda c, i: Ref(self.store, c, i)),
        ):
            self.store.data[(storage.USERS, "v_good")] = {
                "role": "vendor",
                "shop_name": "Fresh Mart",
                "latitude": 12.9716,
                "longitude": 77.5946,
                "rating": 4.6,
                "review_count": 24,
                "shop_address_details": {
                    "house_building": "12",
                    "street_area": "MG Road",
                    "city": "Bengaluru",
                    "state": "Bengaluru",
                    "pincode": "560001",
                },
            }
            self.store.data[(storage.USERS, "v_bad")] = {
                "role": "vendor",
                "shop_name": "NoCoord Shop",
                "latitude": 999.0,
                "longitude": -500.0,
                "shop_address": "Main Bazaar, , null, Main Bazaar",
            }
            self.store.data[(storage.SHOP_ITEMS, "i_good")] = {
                "vendor_id": "v_good",
                "name": "Rice",
                "price": 60.0,
                "stock_quantity": 5,
                "is_available": True,
            }
            self.store.data[(storage.SHOP_ITEMS, "i_bad")] = {
                "vendor_id": "v_bad",
                "name": "Dal",
                "price": 80.0,
                "stock_quantity": 5,
                "is_available": True,
            }

            resp = self.client.get("/shops")
            self.assertEqual(resp.status_code, 200)
            rows = {r["uid"]: r for r in resp.get_json()}

            good = rows["i_good"]
            self.assertEqual(good["vendor_latitude"], 12.9716)
            self.assertEqual(good["vendor_longitude"], 77.5946)
            self.assertEqual(good["vendor_rating"], 4.6)
            self.assertEqual(good["vendor_review_count"], 24)
            self.assertEqual(good["vendor_formatted_address"], "12, MG Road, Bengaluru - 560001")

            bad = rows["i_bad"]
            self.assertNotIn("vendor_latitude", bad)
            self.assertNotIn("vendor_longitude", bad)
            self.assertNotIn("vendor_rating", bad)
            self.assertEqual(bad["vendor_formatted_address"], "Main Bazaar")

    def test_fifo_allocation_settles_oldest_order_then_partially_pays_next(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 800.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_1")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-FIFO-1",
            "item_name": "Rice 10kg",
            "total_price": 400.0,
            "partial_amount_paid": 0.0,
            "due_amount": 400.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_2")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-FIFO-2",
            "item_name": "Oil 2L",
            "total_price": 400.0,
            "partial_amount_paid": 0.0,
            "due_amount": 400.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-02T10:00:00Z",
        }

        # Payment 1: 400 via FIFO settles oldest order ord_fifo_1 completely.
        r1 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 400.0,
                "description": "Cash payment 1",
                "payment_method": "cash",
                "allocation_mode": "fifo",
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "fifo-1"},
        )
        self.assertEqual(r1.status_code, 201)
        b1 = r1.get_json()
        self.assertEqual(b1["order_allocations"], {"ord_fifo_1": 400.0})
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_1")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_1")]["payment_status"], "paid")
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_2")]["due_amount"], 400.0)

        # Payment 2: 150 via FIFO partially pays ord_fifo_2 leaving 250 due.
        r2 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 150.0,
                "description": "Cash payment 2",
                "payment_method": "cash",
                "allocation_mode": "fifo",
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "fifo-2"},
        )
        self.assertEqual(r2.status_code, 201)
        b2 = r2.get_json()
        self.assertEqual(b2["order_allocations"], {"ord_fifo_2": 150.0})
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_2")]["partial_amount_paid"], 150.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_fifo_2")]["due_amount"], 250.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 250.0)

    def test_ledger_reconciliation_summary_exposes_unlinked_payments(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 37.50
        for oid, amt in [("ord_a", 800.0), ("ord_b", 70.0), ("ord_c", 117.45)]:
            self.store.data[(storage.CUSTOMER_ORDERS, oid)] = {
                "vendor_id": "vendor1",
                "customer_id": "cust1",
                "khata_ledger_id": self.ledger_id,
                "order_reference": oid.upper(),
                "total_price": amt,
                "partial_amount_paid": 0.0,
                "due_amount": amt,
                "payment_method": "khata",
                "payment_status": "pending",
                "status": "delivered",
                "created_at": "2026-12-01T10:00:00Z",
            }
        self.store.data[(storage.KHATA_TRANSACTIONS, "unlinked_949")] = {
            "ledger_id": self.ledger_id,
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "type": "debit",
            "amount": 949.95,
            "payment_method": "cash",
            "status": "confirmed",
            "description": "Legacy cash payment",
            "created_at": "2026-12-02T10:00:00Z",
        }

        res = self.client.get(
            f"/khata/ledgers/{self.ledger_id}",
            headers=self._headers("vendor1"),
        )
        self.assertEqual(res.status_code, 200)
        summary = res.get_json()["reconciliation_summary"]
        self.assertEqual(summary["orders_outstanding_total"], 987.45)
        self.assertEqual(summary["unallocated_payments_total"], 949.95)
        self.assertEqual(summary["ledger_balance"], 37.5)
        self.assertEqual(summary["reconciled_payable_total"], 37.5)
        self.assertEqual(summary["balance_discrepancy"], 0.0)
        self.assertTrue(summary["reconciliation_required"])
        self.assertEqual(summary["unlinked_payment_count"], 1)

        # Ambiguous mismatch must not guess order allocations during reconcile.
        rec = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/reconcile",
            headers=self._headers("vendor1"),
        )
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.get_json()["ambiguous_unlinked_transactions"], ["unlinked_949"])

    def test_excess_payment_1300_against_1237_due_and_subsequent_order_application(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 1237.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_1000")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-1000",
            "item_name": "Bulk Staples",
            "total_price": 1000.0,
            "partial_amount_paid": 0.0,
            "due_amount": 1000.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_237")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-237",
            "item_name": "Spices",
            "total_price": 237.0,
            "partial_amount_paid": 0.0,
            "due_amount": 237.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-02T10:00:00Z",
        }

        res = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 1300.0,
                "description": "Excess cash payment",
                "payment_method": "cash",
                "allocation_mode": "fifo",
                "allow_excess": True,
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "excess-1300"},
        )
        self.assertEqual(res.status_code, 201)
        body = res.get_json()
        self.assertEqual(body["order_allocations"], {"ord_1000": 1000.0, "ord_237": 237.0})
        self.assertEqual(body["allocated_amount"], 1237.0)
        self.assertEqual(body["excess_amount"], 63.0)
        self.assertEqual(body["allocation_status"], "allocated_with_advance")
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_1000")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_237")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], -63.0)

        # Both customer and vendor ledger views agree on reconciliation summary.
        for actor in ("vendor1", "cust1"):
            l_res = self.client.get(f"/khata/ledgers/{self.ledger_id}", headers=self._headers(actor))
            self.assertEqual(l_res.status_code, 200)
            summary = l_res.get_json()["reconciliation_summary"]
            self.assertEqual(summary["orders_outstanding_total"], 0.0)
            self.assertEqual(summary["valid_allocated_payments_total"], 1237.0)
            self.assertEqual(summary["excess_advance_payments_total"], 63.0)
            self.assertEqual(summary["advance_credit_total"], 63.0)
            self.assertEqual(summary["net_payable"], 0.0)
            self.assertEqual(summary["balance_discrepancy"], 0.0)
            self.assertFalse(summary["reconciliation_required"])

        # Subsequent ₹100 Khata order automatically consumes the ₹63 advance credit -> ₹37 due.
        self._seed_khata_order_request(req_id="req_adv_100", order_id="ord_adv_100", amount=100.0)
        acc = self.client.post(
            "/vendors/khata/order-requests/req_adv_100/decision",
            json={"decision": "accepted"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(acc.status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 37.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_adv_100")]["partial_amount_paid"], 63.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_adv_100")]["due_amount"], 37.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_adv_100")]["payment_status"], "partially_paid")

    def test_full_settlement_1200_order_clears_due_and_reconciles(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 1200.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_1200")] = {
            "vendor_id": "vendor1",
            "customer_id": "cust1",
            "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-1200",
            "item_name": "Monthly Groceries",
            "total_price": 1200.0,
            "partial_amount_paid": 0.0,
            "due_amount": 1200.0,
            "payment_method": "khata",
            "payment_status": "pending",
            "status": "delivered",
            "created_at": "2026-12-01T10:00:00Z",
        }
        r = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id,
                "type": "debit",
                "amount": 1200.0,
                "description": "Full payment",
                "payment_method": "upi",
                "allocation_mode": "fifo",
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "full-1200"},
        )
        self.assertEqual(r.status_code, 201)
        orders = self.client.get(
            f"/khata/ledgers/{self.ledger_id}/orders?sort_by=newest",
            headers=self._headers("cust1"),
        ).get_json()
        o = next(item for item in orders if item["order_id"] == "ord_1200")
        self.assertEqual(o["total_price"], 1200.0)
        self.assertEqual(o["partial_amount_paid"], 1200.0)
        self.assertEqual(o["due_amount"], 0.0)
        self.assertEqual(o["khata_payment_status"], "fully_settled")

        summary = self.client.get(
            f"/khata/ledgers/{self.ledger_id}",
            headers=self._headers("cust1"),
        ).get_json()["reconciliation_summary"]
        self.assertEqual(summary["orders_outstanding_total"], 0.0)
        self.assertEqual(summary["unallocated_payments_total"], 0.0)
        self.assertEqual(summary["ledger_balance"], 0.0)
        self.assertEqual(summary["balance_discrepancy"], 0.0)

    def test_2107_50_and_2500_preview_and_submission_parity_all_orders_and_mixed_dues(self):
        # Case A: All 2107.50 in eligible orders -> 2107.50 payment has 0 advance, 2500 has 392.50 advance.
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 2107.50
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_p1")] = {
            "vendor_id": "vendor1", "customer_id": "cust1", "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-P1", "item_name": "Item 1", "total_price": 1006.50,
            "partial_amount_paid": 0.0, "due_amount": 1006.50, "payment_method": "khata",
            "payment_status": "pending", "status": "delivered", "created_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_p2")] = {
            "vendor_id": "vendor1", "customer_id": "cust1", "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-P2", "item_name": "Item 2", "total_price": 1101.00,
            "partial_amount_paid": 0.0, "due_amount": 1101.00, "payment_method": "khata",
            "payment_status": "pending", "status": "delivered", "created_at": "2026-12-02T10:00:00Z",
        }
        p_exact = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/preview-allocation",
            json={"amount": 2107.50, "allocation_mode": "fifo"},
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual(p_exact["allocated_to_orders_total"], 2107.50)
        self.assertEqual(p_exact["new_advance_credit"], 0.0)
        self.assertEqual(p_exact["remaining_order_dues_total"], 0.0)

        p_excess = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/preview-allocation",
            json={"amount": 2500.00, "allocation_mode": "fifo"},
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual(p_excess["allocated_to_orders_total"], 2107.50)
        self.assertEqual(p_excess["new_advance_credit"], 392.50)
        self.assertEqual(p_excess["remaining_order_dues_total"], 0.0)

        sub = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id, "type": "debit", "amount": 2500.00,
                "description": "Excess payment", "payment_method": "cash",
                "allocation_mode": "fifo", "allow_excess": True,
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "excess-2500"},
        )
        self.assertEqual(sub.status_code, 201)
        b = sub.get_json()
        self.assertEqual(b["allocated_amount"], 2107.50)
        self.assertEqual(b["excess_amount"], 392.50)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], -392.50)

        # Case B: Mixed dues (1006.50 order + 1101.00 manual credit = 2107.50 payable).
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_p2")]["status"] = "cancelled"
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_p1")].update({"partial_amount_paid": 0.0, "due_amount": 1006.50, "payment_status": "pending"})
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 2107.50
        self.store.data[(storage.KHATA_TRANSACTIONS, "manual_1101")] = {
            "ledger_id": self.ledger_id, "vendor_id": "vendor1", "customer_id": "cust1",
            "type": "credit", "amount": 1101.00, "status": "confirmed",
            "description": "Manual credit", "created_at": "2026-12-02T11:00:00Z",
        }
        p_mixed_exact = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/preview-allocation",
            json={"amount": 2107.50, "allocation_mode": "fifo"},
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual(p_mixed_exact["allocated_to_orders_total"], 1006.50)
        self.assertEqual(p_mixed_exact["applied_to_non_order_dues_total"], 1101.00)
        self.assertEqual(p_mixed_exact["new_advance_credit"], 0.0)

        p_mixed_2500 = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/preview-allocation",
            json={"amount": 2500.00, "allocation_mode": "fifo"},
            headers=self._headers("cust1"),
        ).get_json()
        self.assertEqual(p_mixed_2500["allocated_to_orders_total"], 1006.50)
        self.assertEqual(p_mixed_2500["applied_to_non_order_dues_total"], 1101.00)
        self.assertEqual(p_mixed_2500["new_advance_credit"], 392.50)

    def test_defect_c_unallocated_credit_does_not_settle_1200_order_and_manual_reconcile_avoids_double_count(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 0.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_1200_u")] = {
            "vendor_id": "vendor1", "customer_id": "cust1", "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-1200-U", "item_name": "Bulk Order", "total_price": 1200.0,
            "partial_amount_paid": 0.0, "due_amount": 1200.0, "payment_method": "khata",
            "payment_status": "pending", "status": "delivered", "created_at": "2026-12-01T10:00:00Z",
        }
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_1267_u")] = {
            "vendor_id": "vendor1", "customer_id": "cust1", "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-1267-U", "item_name": "Oil", "total_price": 1267.50,
            "partial_amount_paid": 0.0, "due_amount": 1267.50, "payment_method": "khata",
            "payment_status": "pending", "status": "delivered", "created_at": "2026-12-02T10:00:00Z",
        }
        self.store.data[(storage.KHATA_TRANSACTIONS, "unlinked_1200")] = {
            "ledger_id": self.ledger_id, "vendor_id": "vendor1", "customer_id": "cust1",
            "type": "debit", "amount": 1200.0, "payment_method": "cash",
            "status": "confirmed", "description": "Unlinked cash", "created_at": "2026-12-03T10:00:00Z",
        }
        self.store.data[(storage.KHATA_TRANSACTIONS, "unlinked_1267")] = {
            "ledger_id": self.ledger_id, "vendor_id": "vendor1", "customer_id": "cust1",
            "type": "debit", "amount": 1267.50, "payment_method": "upi",
            "status": "confirmed", "description": "Unlinked upi", "created_at": "2026-12-04T10:00:00Z",
        }

        summary = self.client.get(
            f"/khata/ledgers/{self.ledger_id}",
            headers=self._headers("cust1"),
        ).get_json()["reconciliation_summary"]
        self.assertEqual(summary["orders_outstanding_total"], 2467.50)
        self.assertEqual(summary["unallocated_payments_total"], 2467.50)
        self.assertEqual(summary["net_payable"], 0.0)
        self.assertTrue(summary["reconciliation_required"])

        # Order must remain unpaid until explicitly reconciled.
        orders = self.client.get(f"/khata/ledgers/{self.ledger_id}/orders", headers=self._headers("cust1")).get_json()
        o1200 = next(o for o in orders if o["order_id"] == "ord_1200_u")
        self.assertEqual(o1200["due_amount"], 1200.0)
        self.assertEqual(o1200["khata_payment_status"], "unpaid")

        # Manual reconciliation links unlinked_1200 -> ord_1200_u without changing ledger.balance.
        rec = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/transactions/unlinked_1200/reconcile",
            json={"order_id": "ord_1200_u"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(rec.status_code, 200)
        self.assertFalse(rec.get_json()["already_reconciled"])
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_1200_u")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_1200_u")]["payment_status"], "paid")
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"], 0.0)

        # Idempotent replay does not double-reconcile.
        rec_again = self.client.post(
            f"/khata/ledgers/{self.ledger_id}/transactions/unlinked_1200/reconcile",
            json={"order_id": "ord_1200_u"},
            headers=self._headers("vendor1"),
        )
        self.assertEqual(rec_again.status_code, 200)
        self.assertTrue(rec_again.get_json()["already_reconciled"])

    def test_partial_settlement_and_pending_approval_lifecycle(self):
        self.store.data[(storage.KHATA_LEDGERS, self.ledger_id)]["balance"] = 1200.0
        self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")] = {
            "vendor_id": "vendor1", "customer_id": "cust1", "khata_ledger_id": self.ledger_id,
            "order_reference": "ORD-P1200", "item_name": "Groceries", "total_price": 1200.0,
            "partial_amount_paid": 0.0, "due_amount": 1200.0, "payment_method": "khata",
            "payment_status": "pending", "status": "delivered", "created_at": "2026-12-01T10:00:00Z",
        }

        # Customer submits ₹500 pending request -> order due stays 1200 until vendor approves.
        req1 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id, "type": "debit", "amount": 500.0,
                "description": "Part 1", "payment_method": "cash", "allocation_mode": "fifo",
            },
            headers={**self._headers("cust1"), "Idempotency-Key": "cust-part-1"},
        )
        self.assertEqual(req1.status_code, 201)
        tx1_id = req1.get_json()["uid"]
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["due_amount"], 1200.0)

        # Vendor approves -> paid 500, due 700. Duplicate approve is idempotent.
        app1 = self.client.post(f"/khata/transactions/{tx1_id}/approve", headers=self._headers("vendor1"))
        self.assertEqual(app1.status_code, 200)
        app1_dup = self.client.post(f"/khata/transactions/{tx1_id}/approve", headers=self._headers("vendor1"))
        self.assertEqual(app1_dup.status_code, 200)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["partial_amount_paid"], 500.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["due_amount"], 700.0)

        # Remaining ₹700 confirmed -> paid 1200, due 0.
        r2 = self.client.post(
            "/khata/transactions",
            json={
                "ledger_id": self.ledger_id, "type": "debit", "amount": 700.0,
                "description": "Part 2", "payment_method": "upi", "allocation_mode": "fifo",
            },
            headers={**self._headers("vendor1"), "Idempotency-Key": "vend-part-2"},
        )
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["partial_amount_paid"], 1200.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["due_amount"], 0.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, "ord_part_1200")]["payment_status"], "paid")
