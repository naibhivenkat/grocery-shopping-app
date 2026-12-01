import unittest

from services.order_lifecycle import action_for, legacy_patch, native_lifecycle, normalize_financials, project, transition


class LifecycleFoundationTests(unittest.TestCase):
    def test_sequence_and_truthful_legacy_projection(self):
        legacy = {"status": "confirmed"}
        projected = project(legacy)
        self.assertEqual(projected, {"version": 2, "stage": "accepted", "revision": 0,
                                     "provenance": "legacy_unknown"})
        self.assertNotIn("lifecycle", legacy)
        state = native_lifecycle()
        for action, stage, status in [("accept", "accepted", "confirmed"),
                                      ("start_preparing", "preparing", "confirmed"),
                                      ("mark_ready", "ready", "packed")]:
            self.assertEqual(action_for({"lifecycle": state}), action)
            state, actual_status = transition(state, action)
            self.assertEqual((state["stage"], actual_status), (stage, status))
        self.assertEqual(state["revision"], 3)
        with self.assertRaises(ValueError):
            transition(state, "accept")

    def test_legacy_reconciliation_preserves_intermediate_and_receipts(self):
        order = {"lifecycle": {"version": 2, "stage": "preparing", "revision": 4,
                               "provenance": "native", "extra": "preserved"},
                 "lifecycle_receipts": {"key": {"result": "original"}}}
        patch = legacy_patch(order, {"status": "confirmed"})
        self.assertEqual(patch["lifecycle"]["stage"], "preparing")
        self.assertEqual(patch["lifecycle"]["revision"], 5)
        self.assertEqual(patch["lifecycle"]["extra"], "preserved")
        self.assertNotIn("lifecycle_receipts", patch)
        self.assertEqual(order["lifecycle"]["revision"], 4)
        self.assertEqual(legacy_patch({"status": "pending"}, {"status": "cancelled"}),
                         {"status": "cancelled"})
        self.assertEqual(legacy_patch(order, {"status": "cancelled"})["lifecycle"]["stage"], "cancelled")


class LifecycleRouteTests(unittest.TestCase):
    def setUp(self):
        from test_order_amendments import AmendmentTests
        self.harness = AmendmentTests('test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock')
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.harness.place()

    def test_route_sequence_replay_guard_and_legacy_write(self):
        import copy
        h = self.harness
        path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        def act(action, revision, key, user='vendor'):
            return h.post(path, {'action': action, 'expected_revision': revision, 'request_id': key}, user=user)
        before = copy.deepcopy(h.store.data)
        self.assertEqual(act('accept', 0, 'foreign', user='other_vendor').status_code, 403)
        self.assertEqual(h.store.data, before)
        self.assertEqual(act('mark_ready', 0, 'skip').status_code, 409)
        self.assertEqual(h.store.data, before)
        first = act('accept', 0, 'one')
        self.assertEqual(first.status_code, 200, first.json)
        self.assertEqual(first.json['lifecycle']['revision'], 1)
        after = copy.deepcopy(h.store.data)
        self.assertEqual(act('accept', 0, 'one').json, first.json)
        self.assertEqual(h.store.data, after)
        h.row()['refund_status'] = 'processing'
        locked = copy.deepcopy(h.store.data)
        self.assertEqual(act('accept', 0, 'one').status_code, 409)
        self.assertEqual(h.store.data, locked)
        del h.row()['refund_status']
        self.assertEqual(act('start_preparing', 1, 'one').status_code, 409)
        self.assertEqual(act('start_preparing', 0, 'two').status_code, 409)
        second = act('start_preparing', 1, 'two')
        self.assertEqual(second.status_code, 200, second.json)
        third = act('mark_ready', 2, 'three')
        self.assertEqual(third.status_code, 200, third.json)
        self.assertEqual((third.json['status'], third.json['lifecycle']['revision']), ('packed', 3))
        self.assertEqual(h.stock(), 0)
        self.assertEqual(h.row()['total_price'], 123.5)

    def test_amendment_keeps_current_receipts_and_revision(self):
        h = self.harness
        path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        first = h.post(path, {'action': 'accept', 'expected_revision': 0, 'request_id': 'one'}, user='vendor')
        self.assertEqual(first.status_code, 200, first.json)
        proposal = h.propose()
        self.assertEqual(proposal.status_code, 201, proposal.json)
        self.assertEqual(h.row()['lifecycle']['revision'], 2)
        receipts = dict(h.row()['lifecycle_receipts'])
        decision = h.decide(proposal)
        self.assertEqual(decision.status_code, 200, decision.json)
        self.assertEqual(h.row()['lifecycle']['revision'], 3)
        self.assertEqual(h.row()['lifecycle_receipts'], receipts)

    def test_guards_and_projections(self):
        import copy
        h = self.harness
        path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        headers = {'Authorization': 'Bearer vendor'}
        listing = h.client.get('/vendors/orders', headers=headers)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json[0]['allowed_actions'], ['accept'])
        customer = h.client.get('/orders', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(customer.json[0]['allowed_actions'], [])
        self.assertNotIn('lifecycle_receipts', listing.json[0])
        h.row().update(payment_method='razorpay', payment_status='pending')
        before = copy.deepcopy(h.store.data)
        request = {'action': 'accept', 'expected_revision': 0, 'request_id': 'unpaid'}
        self.assertEqual(h.post(path, request, user='vendor').status_code, 409)
        self.assertEqual(h.store.data, before)
        self.assertEqual(h.client.get('/vendors/orders', headers=headers).json[0]['allowed_actions'], [])
        self.assertEqual(h.post('/vendors/orders/missing/lifecycle-actions', request, user='vendor').status_code, 404)
        self.assertEqual(h.post(path, {'action': 'accept'}, user='vendor').status_code, 422)
        h.row().update(payment_method='cash', payment_status='pending')
        proposal = h.propose()
        self.assertEqual(proposal.status_code, 201)
        before = copy.deepcopy(h.store.data)
        self.assertEqual(h.post(path, request, user='vendor').status_code, 409)
        self.assertEqual(h.store.data, before)

    def test_group_cancel_increments_once_and_preserves_receipts(self):
        h = self.harness
        path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        first = h.post(path, {'action': 'accept', 'expected_revision': 0, 'request_id': 'one'}, user='vendor')
        self.assertEqual(first.status_code, 200)
        receipts = dict(h.row()['lifecycle_receipts'])
        from routes.order_amendments import cancel_group_with_refunds
        with h.app.test_request_context():
            result = cancel_group_with_refunds(h.anchor, 'vendor')
        self.assertEqual(h.row()['status'], 'cancelled')
        self.assertEqual(h.row()['lifecycle']['stage'], 'cancelled')
        self.assertEqual(h.row()['lifecycle']['revision'], 2)
        self.assertEqual(h.row()['lifecycle_receipts'], receipts)

    def test_controlled_status_correction_and_restrictions(self):
        h = self.harness
        lifecycle_path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        corr_path = f'/vendors/orders/{h.anchor}/status-correction'
        for step, action in enumerate(('accept', 'start_preparing', 'mark_ready')):
            res = h.post(
                lifecycle_path,
                {'action': action, 'expected_revision': step, 'request_id': f'step-{step}'},
                user='vendor',
            )
            self.assertEqual(res.status_code, 200)
        self.assertEqual(h.row()['status'], 'packed')

        # Missing/short reason rejected
        self.assertEqual(h.post(corr_path, {'status': 'confirmed', 'reason': 'no'}, user='vendor').status_code, 422)
        # Other vendor rejected
        self.assertEqual(h.post(corr_path, {'status': 'confirmed', 'reason': 'Wrong item packed'}, user='other_vendor').status_code, 403)
        # Forbidden jump packed -> pending rejected
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Jump back'}, user='vendor').status_code, 409)
        # Permitted packed -> confirmed with idempotency and revision check
        self.assertEqual(
            h.post(corr_path, {'status': 'confirmed', 'reason': 'Stale rev', 'expected_revision': 0}, user='vendor').status_code,
            409,
        )
        res = h.post(
            corr_path,
            {'status': 'confirmed', 'reason': 'Need to verify packing', 'expected_revision': 3, 'request_id': 'corr-1'},
            user='vendor',
        )
        self.assertEqual(res.status_code, 200)
        # Duplicate request_id replay is idempotent; mismatched input with same request_id is rejected
        replay = h.post(
            corr_path,
            {'status': 'confirmed', 'reason': 'Need to verify packing', 'expected_revision': 3, 'request_id': 'corr-1'},
            user='vendor',
        )
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(
            h.post(
                corr_path,
                {'status': 'pending', 'reason': 'Different target', 'expected_revision': 3, 'request_id': 'corr-1'},
                user='vendor',
            ).status_code,
            409,
        )
        self.assertEqual(h.row()['status'], 'confirmed')
        self.assertEqual(h.row()['lifecycle']['stage'], 'accepted')
        self.assertEqual(len(h.row()['status_corrections']), 1)
        self.assertEqual(h.row()['status_corrections'][0]['from_status'], 'packed')
        self.assertEqual(h.row()['status_corrections'][0]['to_status'], 'confirmed')

        # Paid or preparing orders cannot be reverted confirmed -> pending
        h.row()['payment_status'] = 'paid'
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Paid order'}, user='vendor').status_code, 409)
        h.row()['payment_status'] = 'pending'
        h.row()['partial_amount_paid'] = 50.0
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Partial paid'}, user='vendor').status_code, 409)
        h.row()['partial_amount_paid'] = 0.0
        h.row()['lifecycle']['stage'] = 'preparing'
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Preparing'}, user='vendor').status_code, 409)
        h.row()['lifecycle']['stage'] = 'accepted'

        # Permitted confirmed -> pending when unpaid and not yet preparing
        res2 = h.post(corr_path, {'status': 'pending', 'reason': 'Recheck stock'}, user='vendor')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(h.row()['status'], 'pending')
        self.assertEqual(h.row()['lifecycle']['stage'], 'placed')

        # Terminal delivered order cannot be corrected
        h.row()['status'] = 'delivered'
        self.assertEqual(h.post(corr_path, {'status': 'confirmed', 'reason': 'Reopen'}, user='vendor').status_code, 409)


class LifecycleFinancialWriterTests(unittest.TestCase):
    def test_settlement_bumps_only_effective_writes_and_keeps_receipts(self):
        from test_payment_security import PaymentSecurityTests
        from routes.razorpay_api import settle_payment_order
        h = PaymentSecurityTests('test_batch_paid_atomically_and_replay_no_duplicate_changes')
        h.setUp()
        self.addCleanup(h.doCleanups)
        for identifier in ('a', 'b'):
            h.store.data['customer_orders', identifier].update(
                lifecycle=native_lifecycle(), lifecycle_receipts={'existing': {'actor_id': 'vendor'}})
        self.assertEqual(settle_payment_order('i', 'pay_1')['settlement_status'], 'settled')
        for identifier in ('a', 'b'):
            row = h.store.data['customer_orders', identifier]
            self.assertEqual(row['lifecycle']['revision'], 1)
            self.assertEqual(row['lifecycle_receipts'], {'existing': {'actor_id': 'vendor'}})
        settle_payment_order('i', 'pay_1')
        self.assertEqual(h.store.data['customer_orders', 'a']['lifecycle']['revision'], 1)

    def test_refund_retry_uses_current_snapshot_and_preserves_stock(self):
        from test_order_refunds import OrderRefundTests
        from routes.order_refunds import refund_order
        h = OrderRefundTests('test_ambiguous_timeout_retries_exact_persisted_body_and_key_without_stock_changes')
        h.setUp()
        self.addCleanup(h.doCleanups)
        row = h.store.data['customer_orders', 'a']
        row.update(lifecycle=native_lifecycle(), lifecycle_receipts={'existing': {'actor_id': 'vendor'}})
        h.provider.payment.refund.side_effect = TimeoutError('lost response')
        self.assertEqual(refund_order('a', 'vendor')['status'], 'retryable')
        row = h.store.data['customer_orders', 'a']
        self.assertEqual(row['lifecycle']['revision'], 2)
        self.assertEqual(row['lifecycle_receipts'], {'existing': {'actor_id': 'vendor'}})
        self.assertEqual(h.store.data['shop_items', 'item']['stock_quantity'], 8)

    def test_discount_reconciles_each_order_once(self):
        from test_billing_import import BillingImportTests
        h = BillingImportTests('test_discount_is_replacement_atomic_and_updates_payable')
        h.setUp()
        self.addCleanup(h.doCleanups)
        for identifier in ('rice', 'milk'):
            h.store.data['customer_orders', identifier].update(lifecycle=native_lifecycle(), lifecycle_receipts={'x': {'result': 'saved'}})
        self.assertEqual(h.discount(10).status_code, 200)
        for identifier in ('rice', 'milk'):
            row = h.store.data['customer_orders', identifier]
            self.assertEqual(row['lifecycle']['revision'], 1)
            self.assertEqual(row['lifecycle_receipts'], {'x': {'result': 'saved'}})

    def test_checkout_abandon_reconciles_once_on_replay(self):
        from test_checkout_abandon import CheckoutAbandonTests
        h = CheckoutAbandonTests('test_created_first_missing_second_tombstone_replay_and_late_creation')
        h.setUp()
        self.addCleanup(h.doCleanups)
        identifier = h.create().json['order_id']
        self.assertEqual(h.call().status_code, 200)
        row = h.store.data['customer_orders', identifier]
        self.assertEqual((row['lifecycle']['stage'], row['lifecycle']['revision']), ('cancelled', 1))
        self.assertEqual(h.call().status_code, 200)
        self.assertEqual(h.store.data['customer_orders', identifier]['lifecycle']['revision'], 1)

    def test_failed_payment_reservation_release_uses_new_revision(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from flask import g
        from test_payment_security import PaymentSecurityTests
        import routes.razorpay_api as api
        h = PaymentSecurityTests('test_server_checkout_and_reopen_reuse_same_provider_order')
        h.setUp()
        self.addCleanup(h.doCleanups)
        row = h.store.data['customer_orders', 'a']
        row.update(payment_method='razorpay', lifecycle=native_lifecycle(), lifecycle_receipts={'x': {'result': 'saved'}})
        provider = MagicMock()
        provider.order.create.side_effect = RuntimeError('provider unavailable')
        collection = SimpleNamespace(document=lambda: h.store.doc('payment_orders', 'new_i'))
        with patch.object(api, 'get_razorpay_client', return_value=provider), patch.object(api, 'col', return_value=collection):
            with h._app().test_request_context('/razorpayApi/orders', json={'purpose': 'order', 'reference_id': 'a'}):
                g.user_id = 'u'
                response = api.create_razorpay_order.__wrapped__()
        self.assertEqual(response[1], 503)
        row = h.store.data['customer_orders', 'a']
        self.assertEqual(row['lifecycle']['revision'], 2)
        self.assertIsNone(row['payment_intent_id'])
        self.assertEqual(row['lifecycle_receipts'], {'x': {'result': 'saved'}})

    def test_legacy_status_cash_and_cancel_reconcile_once(self):
        from test_core_routes import CoreRoutesTests
        h = CoreRoutesTests('test_order_transitions_aliases_and_cash_delivery_confirmation')
        h.setUp()
        self.addCleanup(h.doCleanups)
        row = h.store.data['customer_orders', 'order']
        row.update(lifecycle=native_lifecycle(), lifecycle_receipts={'x': {'result': 'saved'}})
        path = '/vendors/orders/order/status'
        for expected, status in enumerate(('accepted', 'packed', 'completed'), 1):
            self.assertEqual(h.call(path, {'status': status}, 'PUT').status_code, 200)
            row = h.store.data['customer_orders', 'order']
            self.assertEqual(row['lifecycle']['revision'], expected)
            self.assertEqual(row['lifecycle_receipts'], {'x': {'result': 'saved'}})
        self.assertEqual(row['payment_status'], 'paid')
        self.assertEqual(h.call(path, {'status': 'completed'}, 'PUT').status_code, 200)
        self.assertEqual(h.store.data['customer_orders', 'order']['lifecycle']['revision'], 3)

    def test_cash_confirmation_zero_positive_and_replay(self):
        from test_core_routes import CoreRoutesTests
        for zero in (False, True):
            with self.subTest(zero=zero):
                h = CoreRoutesTests('test_order_transitions_aliases_and_cash_delivery_confirmation')
                h.setUp()
                try:
                    row = h.store.data['customer_orders', 'order']
                    row['lifecycle'] = native_lifecycle()
                    if zero:
                        row.update(total_price=0, payment_exempt=True)
                    path = '/vendors/orders/order/payment/confirm'
                    self.assertEqual(h.call(path, {}, 'POST').status_code, 200)
                    self.assertEqual(h.store.data['customer_orders', 'order']['lifecycle']['revision'], 1)
                    self.assertEqual(h.call(path, {}, 'POST').status_code, 200)
                    self.assertEqual(h.store.data['customer_orders', 'order']['lifecycle']['revision'], 1)
                finally:
                    h.doCleanups()

    def test_customer_cancel_restores_stock_once_and_bumps_revision(self):
        from test_orders_api import OrdersTests
        h = OrdersTests('test_cash_exact_price_and_stock_reservation')
        h.setUp()
        self.addCleanup(h.doCleanups)
        created = h.order()
        identifier = created.json['order_id']
        self.assertEqual(h.cancel(created).status_code, 200)
        row = h.store.data['customer_orders', identifier]
        self.assertEqual((row['lifecycle']['stage'], row['lifecycle']['revision']), ('cancelled', 1))
        self.assertEqual(h.cancel(created).status_code, 200)
        self.assertEqual(h.store.data['customer_orders', identifier]['lifecycle']['revision'], 1)
        self.assertEqual(h.stock(), 10)

    def test_new_amendment_child_does_not_inherit_receipts(self):
        from test_order_amendments import AmendmentTests
        import db as storage
        h = AmendmentTests('test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock')
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.place()
        h.row()['lifecycle_receipts'] = {'old': {'result': 'private'}}
        proposal = h.propose(lines=[h.desired(quantity=1, item='milk')])
        self.assertEqual(proposal.status_code, 201, proposal.json)
        decision = h.decide(proposal)
        self.assertEqual(decision.status_code, 200, decision.json)
        children = [value for (collection, identifier), value in h.store.data.items()
                    if collection == storage.CUSTOMER_ORDERS and identifier != h.anchor]
        self.assertEqual(len(children), 1)
        self.assertNotIn('lifecycle_receipts', children[0])
        self.assertEqual(children[0]['lifecycle'], native_lifecycle())
        self.assertEqual(h.row()['lifecycle_receipts'], {'old': {'result': 'private'}})

    def test_legacy_write_invalidates_observed_revision(self):
        from test_order_amendments import AmendmentTests
        h = AmendmentTests('test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock')
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.place()
        path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        legacy = h.client.put(f'/vendors/orders/{h.anchor}/status', json={'status': 'accepted'},
                              headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(legacy.status_code, 200)
        stale = h.post(path, {'action': 'start_preparing', 'expected_revision': 0, 'request_id': 'stale'}, user='vendor')
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(h.row()['lifecycle']['revision'], 1)
        current = h.post(path, {'action': 'start_preparing', 'expected_revision': 1, 'request_id': 'current'}, user='vendor')
        self.assertEqual(current.status_code, 200, current.json)

    def test_amendment_hold_and_rejection_each_increment_once(self):
        from test_order_amendments import AmendmentTests
        h = AmendmentTests('test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock')
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.place()
        proposal = h.propose()
        self.assertEqual(proposal.status_code, 201)
        self.assertEqual(h.row()['lifecycle']['revision'], 1)
        result = h.decide(proposal, decision='rejected')
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(h.row()['lifecycle']['revision'], 2)
        self.assertFalse(h.row()['amendment_pending'])

    def test_refund_finalize_bumps_each_commit_and_replay_is_noop(self):
        from test_order_refunds import OrderRefundTests
        from routes.order_refunds import refund_order
        h = OrderRefundTests('test_pending_refund_is_submitted_cancels_and_restores_stock_once')
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.store.data['customer_orders', 'a'].update(lifecycle=native_lifecycle(), lifecycle_receipts={'x': {'result': 'saved'}})
        self.assertEqual(refund_order('a', 'vendor')['status'], 'submitted')
        row = h.store.data['customer_orders', 'a']
        self.assertEqual((row['lifecycle']['stage'], row['lifecycle']['revision']), ('cancelled', 2))
        self.assertEqual(row['lifecycle_receipts'], {'x': {'result': 'saved'}})
        self.assertEqual(h.store.data['shop_items', 'item']['stock_quantity'], 10)
        h.provider.refund.fetch.return_value = h.entity('pending')
        refund_order('a', 'vendor')
        self.assertEqual(h.store.data['shop_items', 'item']['stock_quantity'], 10)

    def test_expiry_get_releases_hold_with_revision(self):
        from datetime import datetime, timedelta, timezone
        from test_order_amendments import AmendmentTests
        from routes.order_amendments import AMENDMENTS
        h = AmendmentTests('test_expiry_releases_reservation_without_payment_intent')
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.place('razorpay', quantity=2, paid=True)
        h.row()['lifecycle_receipts'] = {'x': {'result': 'saved'}}
        proposal = h.propose([h.desired(4)])
        self.assertEqual(h.row()['lifecycle']['revision'], 1)
        self.assertEqual(h.decide(proposal).status_code, 200)
        h.store.data[AMENDMENTS, proposal.json['uid']]['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        history = h.client.get(f'/orders/{h.anchor}/amendments', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json[0]['status'], 'expired')
        self.assertEqual(h.row()['lifecycle']['revision'], 2)
        self.assertEqual(h.row()['lifecycle_receipts'], {'x': {'result': 'saved'}})
        self.assertEqual(h.stock(), 8)


class OrderManagementIntegrationAcceptanceTests(unittest.TestCase):
    def _harness(self):
        from test_order_amendments import AmendmentTests
        h = AmendmentTests('test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock')
        h.setUp()
        self.addCleanup(h.doCleanups)
        return h

    def _notif_count(self, h):
        return sum(1 for (col_name, _) in h.store.data if col_name == 'notifications')

    def test_idempotency_notifications_and_concurrent_corrections(self):
        from concurrent.futures import ThreadPoolExecutor
        h = self._harness()
        h.place(method='cash', quantity=2)
        lifecycle_path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        corr_path = f'/vendors/orders/{h.anchor}/status-correction'
        for step, action in enumerate(('accept', 'start_preparing', 'mark_ready')):
            self.assertEqual(
                h.post(lifecycle_path, {'action': action, 'expected_revision': step, 'request_id': f's-{step}'}, user='vendor').status_code,
                200,
            )

        notifs_before = self._notif_count(h)
        payload = {'status': 'confirmed', 'reason': 'Recheck packed bag', 'expected_revision': 3, 'request_id': 'idem-1'}
        res1 = h.post(corr_path, payload, user='vendor')
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(self._notif_count(h), notifs_before + 1)
        self.assertEqual(len(h.row()['status_corrections']), 1)

        # Identical replay: 200, no duplicate audit entry, no duplicate notification
        res2 = h.post(corr_path, payload, user='vendor')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json, res1.json)
        self.assertEqual(len(h.row()['status_corrections']), 1)
        self.assertEqual(self._notif_count(h), notifs_before + 1)

        # Same request_id with different payload: 409, no mutation
        res_diff = h.post(corr_path, {'status': 'pending', 'reason': 'Other', 'expected_revision': 3, 'request_id': 'idem-1'}, user='vendor')
        self.assertEqual(res_diff.status_code, 409)
        self.assertEqual(h.row()['status'], 'confirmed')
        self.assertEqual(self._notif_count(h), notifs_before + 1)

        # Stale expected_revision: 409, no mutation
        res_stale = h.post(corr_path, {'status': 'pending', 'reason': 'Stale', 'expected_revision': 0, 'request_id': 'idem-stale'}, user='vendor')
        self.assertEqual(res_stale.status_code, 409)
        self.assertEqual(h.row()['status'], 'confirmed')

        # Move back to packed and run concurrent correction attempts
        self.assertEqual(h.post(lifecycle_path, {'action': 'start_preparing', 'expected_revision': 4, 'request_id': 's-4'}, user='vendor').status_code, 200)
        self.assertEqual(h.post(lifecycle_path, {'action': 'mark_ready', 'expected_revision': 5, 'request_id': 's-5'}, user='vendor').status_code, 200)
        notifs_pre_race = self._notif_count(h)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(h.post, corr_path, {'status': 'confirmed', 'reason': 'Race A', 'expected_revision': 6, 'request_id': 'race-a'}, user='vendor')
            f2 = pool.submit(h.post, corr_path, {'status': 'confirmed', 'reason': 'Race B', 'expected_revision': 6, 'request_id': 'race-b'}, user='vendor')
            statuses = sorted([f1.result().status_code, f2.result().status_code])
        self.assertEqual(statuses, [200, 409])
        self.assertEqual(len(h.row()['status_corrections']), 2)
        self.assertEqual(self._notif_count(h), notifs_pre_race + 1)

    def test_authenticated_vendor_customer_workflow_and_reconciliation(self):
        h = self._harness()
        h.place(method='cash', quantity=2)
        # Apply vendor discount before acceptance
        disc_res = h.client.put(
            f'/vendors/orders/{h.anchor}/discount',
            json={'amount': 5.0},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(disc_res.status_code, 200, disc_res.json)

        # Vendor lists orders
        v_list = h.client.get('/vendors/orders', headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(v_list.status_code, 200)
        self.assertEqual(v_list.json[0]['status'], 'pending')

        # Vendor Accept -> Start Preparing -> Mark Ready -> Deliver
        lifecycle_path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        for step, action in enumerate(('accept', 'start_preparing', 'mark_ready')):
            res = h.post(lifecycle_path, {'action': action, 'expected_revision': step + 1, 'request_id': f'wf-{step}'}, user='vendor')
            self.assertEqual(res.status_code, 200, res.json)
        deliv = h.client.put(
            f'/vendors/orders/{h.anchor}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(deliv.status_code, 200, deliv.json)

        # Refresh vendor list and customer list
        v_after = h.client.get('/vendors/orders', headers={'Authorization': 'Bearer vendor'})
        c_after = h.client.get('/orders', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(v_after.status_code, 200)
        self.assertEqual(c_after.status_code, 200)

        db_row = h.row()
        v_row = next(r for r in v_after.json if r['uid'] == h.anchor)
        c_row = next(r for r in c_after.json if r['uid'] == h.anchor)

        # Cross-role reconciliation across backend doc, vendor API, and customer API
        self.assertEqual(v_row['uid'], h.anchor)
        self.assertEqual(c_row['uid'], h.anchor)
        for field in (
            'status', 'item_name', 'quantity', 'unit_price',
            'subtotal_price', 'discount_amount', 'total_price',
            'payment_method', 'payment_status', 'partial_amount_paid', 'due_amount',
        ):
            self.assertEqual(v_row.get(field), db_row.get(field), f'vendor mismatch on {field}')
            self.assertEqual(c_row.get(field), db_row.get(field), f'customer mismatch on {field}')
        self.assertEqual(db_row['status'], 'delivered')
        self.assertEqual(db_row['payment_status'], 'paid')
        self.assertEqual(db_row['due_amount'], 0.0)
        self.assertEqual(v_row['lifecycle']['stage'], 'delivered')

    def test_status_correction_negative_matrix(self):
        h = self._harness()
        h.place(method='cash', quantity=2)
        corr_path = f'/vendors/orders/{h.anchor}/status-correction'
        lifecycle_path = f'/vendors/orders/{h.anchor}/lifecycle-actions'
        self.assertEqual(h.post(lifecycle_path, {'action': 'accept', 'expected_revision': 0, 'request_id': 'neg-1'}, user='vendor').status_code, 200)

        # Unauthorized vendor
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Unauth'}, user='other_vendor').status_code, 403)
        # Paid order
        h.row()['payment_status'] = 'paid'
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Paid'}, user='vendor').status_code, 409)
        h.row()['payment_status'] = 'pending'
        # Partially paid order
        h.row()['partial_amount_paid'] = 20.0
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Partial'}, user='vendor').status_code, 409)
        h.row()['partial_amount_paid'] = 0.0
        # Preparing order
        self.assertEqual(h.post(lifecycle_path, {'action': 'start_preparing', 'expected_revision': 1, 'request_id': 'neg-2'}, user='vendor').status_code, 200)
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Preparing'}, user='vendor').status_code, 409)
        # Invalid jump from packed -> pending
        self.assertEqual(h.post(lifecycle_path, {'action': 'mark_ready', 'expected_revision': 2, 'request_id': 'neg-3'}, user='vendor').status_code, 200)
        self.assertEqual(h.post(corr_path, {'status': 'pending', 'reason': 'Jump'}, user='vendor').status_code, 409)
        # Terminal order
        h.row()['status'] = 'delivered'
        self.assertEqual(h.post(corr_path, {'status': 'confirmed', 'reason': 'Terminal'}, user='vendor').status_code, 409)
        # None of the rejected attempts mutated status_corrections
        self.assertFalse(h.row().get('status_corrections'))

    def test_multi_item_batch_delivery_blocked_until_all_items_packed(self):
        h = self._harness()
        batch_res = h.batch([{'item_id': 'rice', 'quantity': 1}, {'item_id': 'milk', 'quantity': 2}])
        self.assertEqual(batch_res.status_code, 201, batch_res.json)
        order_ids = [k[1] for k in h.store.data if k[0] == 'customer_orders']
        self.assertEqual(len(order_ids), 2)
        first_id, second_id = order_ids[0], order_ids[1]

        # Advance only the first item to packed; leave second item pending
        for step, action in enumerate(('accept', 'start_preparing', 'mark_ready')):
            res = h.post(
                f'/vendors/orders/{first_id}/lifecycle-actions',
                {'action': action, 'expected_revision': step, 'request_id': f'b1-{step}'},
                user='vendor',
            )
            self.assertEqual(res.status_code, 200)

        # Attempting final delivery while second item is pending must fail with 409
        blocked = h.client.put(
            f'/vendors/orders/{first_id}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(h.store.data['customer_orders', first_id]['status'], 'packed')
        self.assertEqual(h.store.data['customer_orders', second_id]['status'], 'pending')

        # Advance second item to confirmed (preparing) — still blocked!
        self.assertEqual(
            h.post(f'/vendors/orders/{second_id}/lifecycle-actions', {'action': 'accept', 'expected_revision': 0, 'request_id': 'b2-0'}, user='vendor').status_code,
            200,
        )
        self.assertEqual(
            h.post(f'/vendors/orders/{second_id}/lifecycle-actions', {'action': 'start_preparing', 'expected_revision': 1, 'request_id': 'b2-1'}, user='vendor').status_code,
            200,
        )
        blocked_prep = h.client.put(
            f'/vendors/orders/{first_id}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(blocked_prep.status_code, 409)

        # Mark second item ready (packed) — now delivery succeeds
        self.assertEqual(
            h.post(f'/vendors/orders/{second_id}/lifecycle-actions', {'action': 'mark_ready', 'expected_revision': 2, 'request_id': 'b2-2'}, user='vendor').status_code,
            200,
        )
        ok = h.client.put(
            f'/vendors/orders/{first_id}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(ok.status_code, 200, ok.json)
        self.assertEqual(h.store.data['customer_orders', first_id]['status'], 'delivered')

    def test_financial_reconciliation_partial_payment_invoice_calculation(self):
        h = self._harness()
        h.place(method='cash', quantity=2)
        row = h.row()
        total_price = float(row['total_price'])
        paid_amount = 10.0
        row['partial_amount_paid'] = paid_amount
        row['due_amount'] = round(total_price - paid_amount, 2)
        row['payment_status'] = 'pending'

        inv_res = h.client.get(f'/orders/{h.anchor}/invoice', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(inv_res.status_code, 200)
        inv = inv_res.json
        self.assertEqual(inv['total'], total_price)
        self.assertEqual(inv['due'], round(total_price - paid_amount, 2))
        self.assertGreater(inv['due'], 0)

    def test_gst_unconfigured_preserves_tax_neutral_totals(self):
        h = self._harness()
        h.place(method='cash', quantity=2)
        row = h.row()
        inv_res = h.client.get(f'/orders/{h.anchor}/invoice', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(inv_res.status_code, 200)
        inv = inv_res.json
        self.assertEqual(inv['subtotal'] - inv['discount'], inv['total'])

    def test_normalize_financials_contract_matrix(self):
        # 1. Fully paid order
        paid_order = normalize_financials({"total_price": 100.0, "due_amount": 0.0, "payment_status": "pending"})
        self.assertEqual(paid_order["payment_status"], "paid")
        self.assertEqual(paid_order["due_amount"], 0.0)
        self.assertEqual(paid_order["partial_amount_paid"], 100.0)

        # 2. Partially paid order
        partial_order = normalize_financials({"total_price": 100.0, "partial_amount_paid": 40.0, "due_amount": 60.0})
        self.assertEqual(partial_order["payment_status"], "partially_paid")
        self.assertEqual(partial_order["partial_amount_paid"], 40.0)
        self.assertEqual(partial_order["due_amount"], 60.0)

        # 3. Unpaid order
        unpaid_order = normalize_financials({"total_price": 100.0, "partial_amount_paid": 0.0, "due_amount": 100.0})
        self.assertEqual(unpaid_order["payment_status"], "pending")
        self.assertEqual(unpaid_order["partial_amount_paid"], 0.0)
        self.assertEqual(unpaid_order["due_amount"], 100.0)

        # 4. Conflicting legacy record (status says 'paid' but due_amount > 0)
        conflicting = normalize_financials({"total_price": 100.0, "payment_status": "paid", "due_amount": 35.0})
        self.assertEqual(conflicting["payment_status"], "partially_paid")
        self.assertEqual(conflicting["due_amount"], 35.0)
        self.assertEqual(conflicting["partial_amount_paid"], 65.0)

        # 5. Legacy paid record without explicit due or paid amounts
        legacy_paid = normalize_financials({"total_price": 150.0, "payment_status": "paid"})
        self.assertEqual(legacy_paid["payment_status"], "paid")
        self.assertEqual(legacy_paid["due_amount"], 0.0)
        self.assertEqual(legacy_paid["partial_amount_paid"], 150.0)

        # 6. Zero value orders (exempt vs non-exempt)
        exempt_zero = normalize_financials({"total_price": 0.0, "payment_exempt": True})
        self.assertEqual(exempt_zero["payment_status"], "paid")
        self.assertEqual(exempt_zero["due_amount"], 0.0)
        self.assertEqual(exempt_zero["partial_amount_paid"], 0.0)

        non_exempt_zero = normalize_financials({"total_price": 0.0, "payment_status": "pending"})
        self.assertEqual(non_exempt_zero["payment_status"], "pending")

    def test_vendor_and_customer_order_apis_and_invoice_reconcile_partial_payment(self):
        h = self._harness()
        h.place(method='cash', quantity=2)
        row = h.row()
        total_price = float(row['total_price'])
        paid_amount = 20.0
        due_amount = round(total_price - paid_amount, 2)

        # Simulate conflicting legacy record: payment_status='paid' but positive due_amount
        row['total_price'] = total_price
        row['partial_amount_paid'] = paid_amount
        row['due_amount'] = due_amount
        row['payment_status'] = 'paid'

        # 1. Vendor orders API must return reconciled payment status
        vendor_res = h.client.get('/vendors/orders', headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(vendor_res.status_code, 200)
        v_orders = vendor_res.json
        self.assertTrue(len(v_orders) > 0)
        v_order = next(o for o in v_orders if o.get('uid') == h.anchor or o.get('id') == h.anchor or o.get('order_id') == h.anchor)
        self.assertEqual(v_order['payment_status'], 'partially_paid')
        self.assertEqual(v_order['partial_amount_paid'], paid_amount)
        self.assertEqual(v_order['due_amount'], due_amount)

        # 2. Customer orders API must return identical reconciled payment status
        cust_res = h.client.get('/orders', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(cust_res.status_code, 200)
        c_orders = cust_res.json
        self.assertTrue(len(c_orders) > 0)
        c_order = next(o for o in c_orders if o.get('uid') == h.anchor or o.get('id') == h.anchor or o.get('order_id') == h.anchor)
        self.assertEqual(c_order['payment_status'], 'partially_paid')
        self.assertEqual(c_order['partial_amount_paid'], paid_amount)
        self.assertEqual(c_order['due_amount'], due_amount)

        # 3. Invoice JSON must return unified payment status
        inv_res = h.client.get(f'/orders/{h.anchor}/invoice', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(inv_res.status_code, 200)
        inv = inv_res.json
        self.assertEqual(inv['payment_status'], 'partially_paid')
        self.assertEqual(inv['paid_amount'], paid_amount)
        self.assertEqual(inv['due'], due_amount)

        # 4. Invoice HTML must display Partially Paid
        html_res = h.client.get(f'/orders/{h.anchor}/invoice.html', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(html_res.status_code, 200)
        html_content = html_res.data.decode('utf-8')
        self.assertIn('Partially Paid', html_content)
        self.assertNotIn('Payment review required', html_content)

    def test_vendor_status_cancellation_requires_mandatory_reason(self):
        h = self._harness()
        h.place(method='cash', quantity=1)
        # 1. Vendor PUT with status=cancelled without reason must fail with 400
        res_no_reason = h.client.put(
            f'/vendors/orders/{h.anchor}/status',
            json={'status': 'cancelled'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(res_no_reason.status_code, 400)
        self.assertIn('reason is required', res_no_reason.json.get('detail', '').lower())

        # 2. Vendor PUT with valid reason succeeds
        res_with_reason = h.client.put(
            f'/vendors/orders/{h.anchor}/status',
            json={'status': 'cancelled', 'reason': 'Item out of stock'},
            headers={'Authorization': 'Bearer vendor'},
        )
        self.assertEqual(res_with_reason.status_code, 200)
        self.assertEqual(h.store.data['customer_orders', h.anchor]['status'], 'cancelled')
        self.assertEqual(h.store.data['customer_orders', h.anchor].get('cancellation_reason'), 'Item out of stock')

    def test_full_status_progression_batch_readiness_and_failure_rollback(self):
        import copy
        h = self._harness()
        res = h.batch()
        self.assertEqual(res.status_code, 201)
        first_id, second_id = res.json['order_ids']

        # Invalid jump pending -> delivered rejected
        self.assertEqual(h.client.put(
            f'/vendors/orders/{first_id}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        ).status_code, 409)

        # Native lifecycle progression: Pending -> Confirm -> Packed on both batch items
        for oid in (first_id, second_id):
            r_accept = h.post(
                f'/vendors/orders/{oid}/lifecycle-actions',
                {'action': 'accept', 'expected_revision': 0, 'request_id': f'acc-{oid}'},
                user='vendor',
            )
            self.assertEqual(r_accept.status_code, 200, r_accept.json)
            r_prep = h.post(
                f'/vendors/orders/{oid}/lifecycle-actions',
                {'action': 'start_preparing', 'expected_revision': 1, 'request_id': f'prep-{oid}'},
                user='vendor',
            )
            self.assertEqual(r_prep.status_code, 200, r_prep.json)

        # Packed only on first item -> Delivered must still be rejected because sibling is preparing
        r_ready_1 = h.post(
            f'/vendors/orders/{first_id}/lifecycle-actions',
            {'action': 'mark_ready', 'expected_revision': 2, 'request_id': f'ready-{first_id}'},
            user='vendor',
        )
        self.assertEqual(r_ready_1.status_code, 200, r_ready_1.json)
        self.assertEqual(h.client.put(
            f'/vendors/orders/{first_id}/status',
            json={'status': 'delivered'},
            headers={'Authorization': 'Bearer vendor'},
        ).status_code, 409)

        # Mark second item ready too
        r_ready_2 = h.post(
            f'/vendors/orders/{second_id}/lifecycle-actions',
            {'action': 'mark_ready', 'expected_revision': 2, 'request_id': f'ready-{second_id}'},
            user='vendor',
        )
        self.assertEqual(r_ready_2.status_code, 200, r_ready_2.json)

        # Simulated DB failure leaves original state intact
        before = copy.deepcopy(h.store.data)
        h.store.fail_commit = True
        with self.assertRaisesRegex(RuntimeError, 'simulated write failure'):
            h.client.put(
                f'/vendors/orders/{first_id}/status',
                json={'status': 'delivered'},
                headers={'Authorization': 'Bearer vendor'},
            )
        h.store.fail_commit = False
        self.assertEqual(h.store.data, before)

        # Both items transition cleanly to Delivered
        for oid in (first_id, second_id):
            res_deliv = h.client.put(
                f'/vendors/orders/{oid}/status',
                json={'status': 'delivered'},
                headers={'Authorization': 'Bearer vendor'},
            )
            self.assertEqual(res_deliv.status_code, 200, res_deliv.json)
            self.assertEqual(h.store.data['customer_orders', oid]['status'], 'delivered')

