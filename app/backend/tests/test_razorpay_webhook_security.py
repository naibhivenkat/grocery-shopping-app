"""Regression tests for secondary Razorpay webhook settlement (SEC-03).

All Firestore and Razorpay interactions are strictly mocked — zero network or
production calls.
"""

import json
import unittest
from unittest.mock import patch

from flask import Flask

import razorpay_webhook as wh


class FakeSnap:
    def __init__(self, doc_id, data, ref):
        self.id = doc_id
        self._data = dict(data) if data is not None else None
        self.reference = ref

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeRef:
    def __init__(self, col_dict, doc_id):
        self._col = col_dict
        self.id = doc_id

    def get(self, transaction=None):
        if transaction is not None:
            transaction.assert_can_read()
        return FakeSnap(self.id, self._col.get(self.id), self)

    def update(self, fields):
        if self.id in self._col:
            self._col[self.id].update(fields)


class FakeTransaction:
    def __init__(self):
        self._has_written = False

    def assert_can_read(self):
        if self._has_written:
            raise ValueError("Read after write in Firestore transaction")

    def update(self, ref, fields):
        self._has_written = True
        ref.update(fields)


class FakeQuery:
    def __init__(self, col_dict, field, value):
        self._col = col_dict
        self._field = field
        self._value = value

    def limit(self, _n):
        return self

    def get(self):
        return [
            FakeSnap(doc_id, data, FakeRef(self._col, doc_id))
            for doc_id, data in self._col.items()
            if data.get(self._field) == self._value
        ]


class FakeCollection:
    def __init__(self, backing):
        self._backing = backing

    def where(self, field, op, value):
        assert op == "=="
        return FakeQuery(self._backing, field, value)

    def document(self, doc_id):
        return FakeRef(self._backing, doc_id)


class FakeBase:
    def __init__(self, collections):
        self._collections = collections

    def collection(self, name):
        return FakeCollection(self._collections.setdefault(name, {}))


class FakeFirestore:
    def __init__(self, collections):
        self._base = FakeBase(collections)

    def collection(self, name):
        assert name == "localshop"
        return self

    def document(self, name):
        assert name == "v1"
        return self._base

    def transaction(self):
        return FakeTransaction()


def _passthrough_transactional(fn):
    def wrapped(transaction):
        return fn(transaction)
    return wrapped


class RazorpayWebhookSecondarySecurityTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.register_blueprint(wh.razorpay_webhook_bp)
        self.client = self.app.test_client()
        self.collections = {
            "service_payment_orders": {
                "svc_1": {
                    "user_id": "u1",
                    "amount": 250.0,
                    "razorpay_order_id": "order_sec_1",
                    "booking_id": "bk_1",
                    "status": "created",
                }
            },
            "khata_pay_orders": {
                "kh_1": {
                    "customer_id": "c1",
                    "shop_id": "s1",
                    "amount": 100.5,
                    "razorpay_order_id": "order_kh_1",
                    "status": "pending",
                }
            },
            "service_bookings": {
                "bk_1": {
                    "status": "payment_pending",
                    "payment_status": "pending",
                }
            },
        }
        self.fake_db = FakeFirestore(self.collections)

    def _post(self, payload, valid_sig=True, event_id="evt_1"):
        headers = {"Content-Type": "application/json", "X-Razorpay-Signature": "sig"}
        if event_id is not None:
            headers["X-Razorpay-Event-Id"] = event_id
        with (
            patch.object(wh, "verify_webhook_signature", return_value=valid_sig),
            patch.object(wh, "get_db", return_value=self.fake_db),
            patch.object(wh.firestore, "transactional", _passthrough_transactional),
        ):
            return self.client.post("/webhooks/razorpay", data=json.dumps(payload), headers=headers)

    def _captured_payload(self, order_id="order_sec_1", payment_id="pay_1", amount=25000, currency="INR", status="captured", captured=True, event="payment.captured"):
        return {
            "event": event,
            "payload": {
                "payment": {
                    "entity": {
                        "id": payment_id,
                        "order_id": order_id,
                        "amount": amount,
                        "currency": currency,
                        "status": status,
                        "captured": captured,
                    }
                }
            },
        }

    def test_valid_captured_service_payment_settles_and_confirms_booking(self):
        resp = self._post(self._captured_payload())
        self.assertEqual(resp.status_code, 200)
        order = self.collections["service_payment_orders"]["svc_1"]
        booking = self.collections["service_bookings"]["bk_1"]
        self.assertEqual(order["status"], "paid")
        self.assertEqual(order["payment_id"], "pay_1")
        self.assertIn("evt_1", order["webhook_event_ids"])
        self.assertEqual(booking["status"], "confirmed")
        self.assertEqual(booking["payment_status"], "paid")

    def test_valid_captured_khata_decimal_rupee_amount_settles(self):
        resp = self._post(self._captured_payload(order_id="order_kh_1", payment_id="pay_kh", amount=10050), event_id="evt_kh")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.collections["khata_pay_orders"]["kh_1"]["status"], "paid")

    def test_incorrect_amount_fails_closed(self):
        resp = self._post(self._captured_payload(amount=24999))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")
        self.assertEqual(self.collections["service_bookings"]["bk_1"]["status"], "payment_pending")

    def test_incorrect_currency_fails_closed(self):
        resp = self._post(self._captured_payload(currency="USD"))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_incorrect_razorpay_order_id_in_payment_entity_fails_closed(self):
        payload = self._captured_payload(order_id="order_sec_1")
        payload["payload"]["payment"]["entity"]["order_id"] = "order_other"
        payload["payload"]["order"] = {"entity": {"id": "order_sec_1"}}
        resp = self._post(payload)
        self.assertEqual(resp.status_code, 200)  # order_other not found -> ignored safely
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_missing_payment_id_fails_closed(self):
        resp = self._post(self._captured_payload(payment_id=""))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_uncaptured_payment_fails_closed(self):
        resp = self._post(self._captured_payload(status="authorized", captured=False))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_duplicate_webhook_event_is_idempotent(self):
        first = self._post(self._captured_payload(), event_id="evt_dup")
        paid_at_1 = self.collections["service_payment_orders"]["svc_1"]["paid_at"]
        second = self._post(self._captured_payload(), event_id="evt_dup")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["paid_at"], paid_at_1)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["webhook_event_ids"], ["evt_dup"])

    def test_already_paid_with_different_payment_id_is_idempotent_noop(self):
        self._post(self._captured_payload(payment_id="pay_first"), event_id="evt_a")
        resp = self._post(self._captured_payload(payment_id="pay_second"), event_id="evt_b")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["payment_id"], "pay_first")

    def test_missing_order_returns_200_without_mutation(self):
        resp = self._post(self._captured_payload(order_id="order_nonexistent"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_invalid_signature_returns_401_without_mutation(self):
        resp = self._post(self._captured_payload(), valid_sig=False)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_failed_event_does_not_overwrite_paid_order(self):
        self._post(self._captured_payload(), event_id="evt_paid")
        fail_payload = {
            "event": "payment.failed",
            "payload": {"payment": {"entity": {"order_id": "order_sec_1", "error_description": "declined"}}},
        }
        resp = self._post(fail_payload, event_id="evt_fail")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "paid")

    def test_order_paid_without_payment_id_fetches_matching_capture(self):
        payload = {"event": "order.paid", "payload": {"order": {"entity": {"id": "order_sec_1"}}}}
        fake_client = type("C", (), {"order": type("O", (), {"payments": lambda self, oid: {
            "items": [{
                "id": "pay_fetched",
                "order_id": oid,
                "amount": 25000,
                "currency": "INR",
                "status": "captured",
                "captured": True,
            }]
        }})()})()
        with patch.object(wh, "get_razorpay_client", return_value=fake_client):
            resp = self._post(payload, event_id="evt_order_paid")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "paid")
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["payment_id"], "pay_fetched")
        self.assertEqual(self.collections["service_bookings"]["bk_1"]["status"], "confirmed")

    def test_order_paid_without_payment_id_returns_503_on_api_failure(self):
        payload = {"event": "order.paid", "payload": {"order": {"entity": {"id": "order_sec_1"}}}}
        fake_client = type("C", (), {"order": type("O", (), {"payments": lambda self, oid: (_ for _ in ()).throw(RuntimeError("boom"))})()})()
        with patch.object(wh, "get_razorpay_client", return_value=fake_client):
            resp = self._post(payload, event_id="evt_order_paid_err")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")

    def test_unpaid_order_with_conflicting_payment_id_returns_409(self):
        self.collections["service_payment_orders"]["svc_1"]["payment_id"] = "pay_existing"
        resp = self._post(self._captured_payload(payment_id="pay_conflict"), event_id="evt_conflict")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["payment_id"], "pay_existing")

    def test_mismatched_order_id_reaches_captured_payment_matches_and_fails_closed(self):
        payload = {"event": "order.paid", "payload": {"order": {"entity": {"id": "order_sec_1"}}}}
        fake_client = type("C", (), {"order": type("O", (), {"payments": lambda self, oid: {
            "items": [{
                "id": "pay_wrong_order",
                "order_id": "order_other",
                "amount": 25000,
                "currency": "INR",
                "status": "captured",
                "captured": True,
            }]
        }})()})()
        with patch.object(wh, "get_razorpay_client", return_value=fake_client):
            resp = self._post(payload, event_id="evt_wrong_order")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.collections["service_payment_orders"]["svc_1"]["status"], "created")


if __name__ == "__main__":
    unittest.main()
