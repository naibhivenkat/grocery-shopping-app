"""Regression tests for acceptance-gated Khata order requests and Khata limit-increase approvals."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import unittest

import db as storage
from routes import khata, vendors
import test_orders_api as fixture


class KhataApprovalWorkflowTests(unittest.TestCase):
    post = fixture.OrdersTests.post
    order = fixture.OrdersTests.order
    ledger = fixture.OrdersTests.ledger
    values = fixture.OrdersTests.values
    stock = fixture.OrdersTests.stock

    def setUp(self):
        fixture.OrdersTests.setUp(self)
        self.app.register_blueprint(khata.khata_bp)
        self.app.register_blueprint(vendors.vendors_bp)
        for module in (khata, vendors):
            for name, value in (("doc", self.store.doc), ("col", self.store.col), ("db", lambda: self.store)):
                p = patch.object(module, name, value)
                p.start()
                self.addCleanup(p.stop)
        self.store.data[(storage.USERS, "other_vendor")] = {
            "role": "vendor", "username": "other_vendor", "shop_name": "Other Shop",
        }

    def test_customer_khata_order_is_pending_until_vendor_accepts(self):
        self.ledger(balance=50.0)
        res = self.order(method="khata", quantity=2)
        self.assertEqual(res.status_code, 201, res.json)
        req_id = res.json["khata_request_id"]
        order_id = res.json["order_id"]

        # Pending request: visible in vendor orders for Order Details approval,
        # but Khata ledger balance/transactions remain unchanged until accepted.
        v_orders = self.client.get("/vendors/orders", headers={"Authorization": "Bearer vendor"})
        self.assertEqual(v_orders.status_code, 200)
        self.assertEqual([o["uid"] for o in v_orders.json], [order_id])
        self.assertEqual(v_orders.json[0]["khata_approval_status"], "pending")
        self.assertEqual(v_orders.json[0]["allowed_actions"], [])
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 50.0)
        self.assertEqual(self.values(storage.KHATA_TRANSACTIONS), [])

        # Vendor cannot bypass approval via normal status or cash/khata endpoints
        self.assertEqual(
            self.client.put(
                f"/vendors/orders/{order_id}/status",
                json={"status": "confirmed"},
                headers={"Authorization": "Bearer vendor"},
            ).status_code,
            409,
        )
        self.assertEqual(self.post(f"/vendors/orders/{order_id}/payment/confirm", user="vendor").status_code, 409)

        # Pending request appears in vendor's Khata order requests list
        reqs = self.client.get("/vendors/khata/order-requests?status=pending", headers={"Authorization": "Bearer vendor"})
        self.assertEqual(reqs.status_code, 200)
        self.assertEqual(len(reqs.json), 1)
        self.assertEqual(reqs.json[0]["request_id"], req_id)
        self.assertEqual(len(reqs.json[0]["orders"]), 1)
        self.assertEqual(reqs.json[0]["orders"][0]["item_name"], "Rice")
        self.assertEqual(reqs.json[0]["orders"][0]["quantity_label"], "2 piece")
        self.assertEqual(reqs.json[0]["orders"][0]["total_price"], 24.7)

        # Unauthorized vendor cannot accept
        self.assertEqual(
            self.post(f"/vendors/khata/order-requests/{req_id}/decision", {"decision": "accepted"}, user="other_vendor").status_code,
            403,
        )

        # Vendor accepts -> order appears in vendor orders as confirmed & single credit recorded
        acc = self.post(f"/vendors/khata/order-requests/{req_id}/decision", {"decision": "accepted"}, user="vendor")
        self.assertEqual(acc.status_code, 200, acc.json)
        self.assertEqual(acc.json["status"], "accepted")
        v_orders_after = self.client.get("/vendors/orders", headers={"Authorization": "Bearer vendor"})
        self.assertEqual(len(v_orders_after.json), 1)
        self.assertEqual(v_orders_after.json[0]["status"], "confirmed")
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 74.7)
        txns = self.values(storage.KHATA_TRANSACTIONS)
        self.assertEqual(len(txns), 1)
        self.assertEqual(txns[0]["amount"], 24.7)

        # Cannot reject after acceptance
        self.assertEqual(
            self.post(f"/vendors/khata/order-requests/{req_id}/decision", {"decision": "rejected"}, user="vendor").status_code,
            409,
        )

    def test_customer_khata_order_rejection_restores_stock_and_leaves_ledger_unchanged(self):
        self.ledger(balance=50.0)
        res = self.order(method="khata", quantity=2)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(self.stock(), 8)
        req_id = res.json["khata_request_id"]

        rej = self.post(
            f"/vendors/khata/order-requests/{req_id}/decision",
            {"decision": "rejected", "reason": "Insufficient credit trust"},
            user="vendor",
        )
        self.assertEqual(rej.status_code, 200, rej.json)
        self.assertEqual(rej.json["status"], "rejected")
        self.assertEqual(self.stock(), 10)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 50.0)
        self.assertEqual(self.values(storage.KHATA_TRANSACTIONS), [])
        v_orders = self.client.get("/vendors/orders", headers={"Authorization": "Bearer vendor"})
        self.assertEqual(len(v_orders.json), 1)
        self.assertEqual(v_orders.json[0]["status"], "rejected")
        self.assertEqual(v_orders.json[0]["khata_approval_status"], "rejected")
        self.assertEqual(v_orders.json[0]["due_amount"], 0.0)

        # Cannot accept after rejection
        self.assertEqual(
            self.post(f"/vendors/khata/order-requests/{req_id}/decision", {"decision": "accepted"}, user="vendor").status_code,
            409,
        )

    def test_concurrent_khata_order_accept_and_reject_cannot_duplicate_or_corrupt(self):
        self.ledger(balance=0.0)
        res = self.order(method="khata", quantity=2)
        req_id = res.json["khata_request_id"]

        def accept_call(_):
            with self.app.test_client() as c:
                return c.post(
                    f"/vendors/khata/order-requests/{req_id}/decision",
                    json={"decision": "accepted"},
                    headers={"Authorization": "Bearer vendor"},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(accept_call, range(2)))
        self.assertEqual(statuses, [200, 200])
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 24.7)
        self.assertEqual(len(self.values(storage.KHATA_TRANSACTIONS)), 1)

        # Concurrent accept vs reject on a fresh request: exactly one wins, other gets 409
        res2 = self.order(method="khata", quantity=1)
        req_id2 = res2.json["khata_request_id"]

        def race_call(decision):
            with self.app.test_client() as c:
                return c.post(
                    f"/vendors/khata/order-requests/{req_id2}/decision",
                    json={"decision": decision},
                    headers={"Authorization": "Bearer vendor"},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            race_statuses = sorted(list(pool.map(race_call, ["accepted", "rejected"])))
        self.assertEqual(race_statuses, [200, 409])

    def test_khata_limit_enforcement_and_approval_workflow(self):
        self.ledger(balance=50.0)
        # Vendor sets credit limit to 60.0 (10.0 available)
        lim = self.client.put(
            "/khata/ledgers/legacy/limit",
            json={"credit_limit": 60.0},
            headers={"Authorization": "Bearer vendor"},
        )
        self.assertEqual(lim.status_code, 200, lim.json)
        self.assertEqual(lim.json["credit_limit"], 60.0)

        # Customer cannot set limit directly
        self.assertEqual(
            self.client.put(
                "/khata/ledgers/legacy/limit",
                json={"credit_limit": 500.0},
                headers={"Authorization": "Bearer customer"},
            ).status_code,
            403,
        )

        # Order for 12.35 (would bring balance to 62.35 > 60.0) is blocked
        blocked_order = self.order(method="khata", quantity=1)
        self.assertEqual(blocked_order.status_code, 409)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 50.0)

        # Direct vendor credit exceeding limit is also blocked
        self.assertEqual(
            self.post("/khata/transactions", {"ledger_id": "legacy", "type": "credit", "amount": 10.01}, user="vendor").status_code,
            409,
        )

        # Invalid limit-increase requests rejected
        self.assertEqual(
            self.post("/khata/ledgers/legacy/limit-requests", {"requested_additional_amount": 0}, user="customer").status_code,
            422,
        )
        self.assertEqual(
            self.post("/khata/ledgers/legacy/limit-requests", {"requested_additional_amount": -5}, user="customer").status_code,
            422,
        )

        # Customer requests +50.0 limit (forged status/vendor_id ignored)
        req1 = self.post(
            "/khata/ledgers/legacy/limit-requests",
            {
                "requested_additional_amount": 50.0,
                "reason": "Monthly groceries",
                "status": "accepted",
                "vendor_id": "other_vendor",
            },
            user="customer",
            key="lim-req-1",
        )
        self.assertEqual(req1.status_code, 201, req1.json)
        self.assertEqual(req1.json["status"], "pending")
        self.assertEqual(req1.json["vendor_id"], "vendor")
        req1_id = req1.json["uid"]

        # Duplicate retry with same Idempotency-Key returns 200 without duplicating
        req1_retry = self.post(
            "/khata/ledgers/legacy/limit-requests",
            {"requested_additional_amount": 50.0, "reason": "Monthly groceries"},
            user="customer",
            key="lim-req-1",
        )
        self.assertEqual(req1_retry.status_code, 200)
        # Before approval: credit_limit and balance remain unchanged
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["credit_limit"], 60.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 50.0)

        # Unauthorized vendor cannot approve
        self.assertEqual(
            self.post(f"/vendors/khata/limit-requests/{req1_id}/decision", {"decision": "accepted"}, user="other_vendor").status_code,
            403,
        )

        # Vendor cannot approve more than requested
        self.assertEqual(
            self.post(
                f"/vendors/khata/limit-requests/{req1_id}/decision",
                {"decision": "accepted", "approved_additional_amount": 60.0},
                user="vendor",
            ).status_code,
            422,
        )

        # Vendor approves partial amount (20.0 of 50.0) -> limit becomes 80.0, balance unchanged (50.0)
        acc = self.post(
            f"/vendors/khata/limit-requests/{req1_id}/decision",
            {"decision": "accepted", "approved_additional_amount": 20.0},
            user="vendor",
        )
        self.assertEqual(acc.status_code, 200, acc.json)
        self.assertEqual(acc.json["new_limit"], 80.0)
        self.assertEqual(acc.json["approved_additional_amount"], 20.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["credit_limit"], 80.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 50.0)
        self.assertGreaterEqual(len(self.values(storage.AUDIT_LOGS)), 1)

        # Idempotent retry of same approval returns 200 without incrementing limit again
        acc_retry = self.post(
            f"/vendors/khata/limit-requests/{req1_id}/decision",
            {"decision": "accepted", "approved_additional_amount": 20.0},
            user="vendor",
        )
        self.assertEqual(acc_retry.status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["credit_limit"], 80.0)

        # Now order for 24.70 (50.0 + 24.70 = 74.70 <= 80.0) succeeds and awaits vendor order acceptance
        ok_order = self.order(method="khata", quantity=2)
        self.assertEqual(ok_order.status_code, 201, ok_order.json)
        self.assertEqual(
            self.post(
                f"/vendors/khata/order-requests/{ok_order.json['khata_request_id']}/decision",
                {"decision": "accepted"},
                user="vendor",
            ).status_code,
            200,
        )
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 74.7)

        # Rejection of a second limit request leaves limit & balance untouched
        req2 = self.post(
            "/khata/ledgers/legacy/limit-requests",
            {"requested_additional_amount": 100.0},
            user="customer",
            key="lim-req-2",
        )
        self.assertEqual(req2.status_code, 201)
        rej = self.post(
            f"/vendors/khata/limit-requests/{req2.json['uid']}/decision",
            {"decision": "rejected", "reason": "Not now"},
            user="vendor",
        )
        self.assertEqual(rej.status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["credit_limit"], 80.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 74.7)

    def test_concurrent_limit_accept_and_reject_only_apply_one_decision(self):
        self.ledger(balance=20.0)
        limit_response = self.client.put(
            "/khata/ledgers/legacy/limit",
            json={"credit_limit": 100.0},
            headers={"Authorization": "Bearer vendor"},
        )
        self.assertEqual(limit_response.status_code, 200, limit_response.json)

        request_response = self.post(
            "/khata/ledgers/legacy/limit-requests",
            {"requested_additional_amount": 40.0, "reason": "Temporary higher monthly spend"},
            user="customer",
            key="limit-race-request",
        )
        self.assertEqual(request_response.status_code, 201, request_response.json)
        request_id = request_response.json["uid"]

        def decide(decision):
            payload = {"decision": decision}
            if decision == "accepted":
                payload["approved_additional_amount"] = 25.0
            with self.app.test_client() as client:
                return client.post(
                    f"/vendors/khata/limit-requests/{request_id}/decision",
                    json=payload,
                    headers={"Authorization": "Bearer vendor"},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(decide, ("accepted", "rejected")))

        self.assertEqual(statuses, [200, 409])
        ledger = self.store.data[(storage.KHATA_LEDGERS, "legacy")]
        self.assertEqual(ledger["balance"], 20.0)
        requests = [row for row in self.values("khata_limit_requests") if row.get("request_id") == request_id]
        self.assertEqual(len(requests), 1)
        self.assertIn(requests[0]["status"], {"accepted", "rejected"})
        expected_limit = 125.0 if requests[0]["status"] == "accepted" else 100.0
        self.assertEqual(ledger["credit_limit"], expected_limit)
        self.assertEqual(
            requests[0].get("approved_additional_amount", 0.0),
            25.0 if requests[0]["status"] == "accepted" else 0.0,
        )

    def test_existing_cash_order_and_settlement_remain_intact(self):
        self.ledger(balance=50.0)
        cash_res = self.order(method="cash", quantity=1)
        self.assertEqual(cash_res.status_code, 201)
        cash_oid = cash_res.json["order_id"]
        v_orders = self.client.get("/vendors/orders", headers={"Authorization": "Bearer vendor"})
        self.assertEqual([o["uid"] for o in v_orders.json], [cash_oid])
        conf = self.post(f"/vendors/orders/{cash_oid}/payment/confirm", user="vendor")
        self.assertEqual(conf.status_code, 200)
        self.assertIsNotNone(conf.json["receipt_number"])

        # Khata settlement still works
        settle = self.post("/khata/ledgers/legacy/settle", user="vendor")
        self.assertEqual(settle.status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, "legacy")]["balance"], 0.0)


if __name__ == "__main__":
    unittest.main()
