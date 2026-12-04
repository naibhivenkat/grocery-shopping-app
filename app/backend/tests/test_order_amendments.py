"""Strict atomic amendment state/stock/money proof using provider doubles only."""
import copy
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch
import unittest

import db as storage
import razorpay_config
from routes import order_amendments as amendments, razorpay_api, vendors, billing, order_refunds, admin
from test_khata import Ref
import test_orders_api as fixture
from test_core_routes import CoreTransaction


class AmendmentTests(unittest.TestCase):
    post = fixture.OrdersTests.post
    order = fixture.OrdersTests.order
    batch = fixture.OrdersTests.batch
    values = fixture.OrdersTests.values
    stock = fixture.OrdersTests.stock
    ledger = fixture.OrdersTests.ledger

    def setUp(self):
        fixture.OrdersTests.setUp(self)
        current = patch.object(self.store, 'transaction', lambda: CoreTransaction(self.store))
        current.start()
        self.addCleanup(current.stop)
        current = patch.object(admin, 'log_admin_action')
        current.start()
        self.addCleanup(current.stop)
        for module in (amendments, razorpay_api, vendors, billing, admin):
            self.app.register_blueprint(getattr(module, {'order_amendments': 'order_amendments_bp', 'razorpay_api': 'razorpay_api_bp', 'vendors': 'vendors_bp', 'billing': 'billing_bp', 'admin': 'admin_bp'}[module.__name__.split('.')[-1]]))
            for name, value in (('doc', self.store.doc), ('col', self.store.col), ('db', lambda: self.store)):
                current = patch.object(module, name, value)
                current.start()
                self.addCleanup(current.stop)
        for name, value in (('doc', self.store.doc), ('db', lambda: self.store)):
            current = patch.object(order_refunds, name, value)
            current.start()
            self.addCleanup(current.stop)
        current = patch.object(Ref, 'update', lambda ref, data: ref.store.data[ref.key].update(copy.deepcopy(data)), create=True)
        current.start()
        self.addCleanup(current.stop)
        self.provider = MagicMock()
        self.provider.order.create.side_effect = lambda body: {'id': 'order_extra_' + str(body['amount'])}
        self.captures = {}
        self.provider.payment.fetch.side_effect = lambda identifier, **kwargs: copy.deepcopy(self.captures[identifier])
        self.provider.payment.refund.side_effect = lambda identifier, body, **kwargs: {
            'id': 'rfnd_' + kwargs['headers']['X-Refund-Idempotency'][-15:], 'payment_id': identifier,
            'amount': body['amount'], 'currency': 'INR', 'status': 'processed'}
        for current in (patch.object(razorpay_config, 'get_razorpay_client', return_value=self.provider),
                        patch.object(razorpay_api, 'get_razorpay_client', return_value=self.provider),
                        patch.object(razorpay_api, 'get_razorpay_key_id', return_value='test-key')):
            current.start()
            self.addCleanup(current.stop)
        self.next_key = 0

    def place(self, method='cash', quantity=10, paid=False):
        response = self.order(method=method, quantity=quantity)
        self.assertEqual(response.status_code, 201, response.json)
        self.anchor = response.json['order_id']
        self.batch_id = response.json['batch_id']
        if paid:
            row = self.store.data[(storage.CUSTOMER_ORDERS, self.anchor)]
            row.update({'payment_status': 'paid', 'partial_amount_paid': row['total_price'], 'due_amount': 0})
            if method == 'razorpay':
                row.update({'payment_intent_id': 'original_intent', 'razorpay_payment_id': 'pay_original'})
                self.store.data[('payment_orders', 'original_intent')] = {
                    'purpose': 'order', 'user_id': 'customer', 'status': 'paid', 'currency': 'INR',
                    'target_ids': [self.anchor], 'amount_paise': row['total_paise'], 'payment_id': 'pay_original',
                    'razorpay_order_id': 'order_original'}
                self.captures['pay_original'] = {'id': 'pay_original', 'order_id': 'order_original', 'amount': row['total_paise'],
                                                 'currency': 'INR', 'status': 'captured', 'captured': True}
        return response

    def desired(self, quantity=7, restock=False, item='rice'):
        return {'item_id': item, 'quantity': quantity, 'quantity_unit': 'piece', 'restock_removed': restock}

    def propose(self, lines=None, revision=0, user='vendor', key=None):
        self.next_key += 1
        return self.post(f'/vendors/orders/{self.anchor}/amendments',
                         {'revision': revision, 'reason': 'Only these quantities are available',
                          'lines': [self.desired()] if lines is None else lines}, user=user,
                         key=key or 'proposal-key-' + str(self.next_key))

    def decide(self, proposal, decision='accepted', user='customer', revision=None):
        data = proposal.json if hasattr(proposal, 'json') else proposal
        return self.post('/order-amendments/' + data['uid'] + '/decision',
                         {'decision': decision, 'revision': data['revision'] if revision is None else revision}, user=user)

    def row(self):
        return self.store.data[(storage.CUSTOMER_ORDERS, self.anchor)]

    def test_unpaid_ten_to_seven_changes_only_after_accept_without_phantom_stock(self):
        self.place()
        proposal = self.propose()
        self.assertEqual(proposal.status_code, 201, proposal.json)
        self.assertEqual(self.row()['quantity'], 10)
        self.assertEqual(self.stock(), 0)
        self.assertTrue(self.row()['amendment_pending'])
        result = self.decide(proposal)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['status'], 'applied')
        self.assertEqual(self.row()['quantity'], 7)
        self.assertEqual(self.row()['total_price'], 86.45)
        self.assertEqual(self.row()['due_amount'], 86.45)
        self.assertEqual(self.stock(), 0)
        self.assertEqual(self.row()['pricing_revision'], 1)
        self.assertFalse(self.row()['amendment_pending'])
        self.assertEqual(self.decide(proposal).json, result.json)

    def test_paid_decrease_durable_original_refund_and_exact_retry(self):
        self.place('razorpay', paid=True)
        proposal = self.propose()
        result = self.decide(proposal)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['refund_due'], 37.05)
        self.assertEqual(result.json['refund_status'], 'completed')
        self.assertEqual(self.row()['partial_amount_paid'], 86.45)
        self.assertEqual(self.stock(), 0)
        self.assertEqual(self.store.data[(amendments.QUOTAS, 'pay_original')]['reserved_paise'], 3705)
        result = self.post('/order-amendments/' + proposal.json['uid'] + '/refund', user='vendor')
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['status'], 'completed')
        self.assertEqual(self.provider.payment.refund.call_args.args[1]['amount'], 3705)
        self.assertEqual(self.post('/order-amendments/' + proposal.json['uid'] + '/refund', user='vendor').status_code, 200)
        self.provider.payment.refund.assert_called_once()

    def test_cash_overpayment_requires_actual_manual_repayment(self):
        self.place('cash', paid=True)
        proposal = self.propose()
        result = self.decide(proposal)
        self.assertEqual(result.json['cash_refund_amount'], 37.05)
        self.assertEqual(result.json['cash_refund_status'], 'pending')
        self.assertEqual(result.json['original_lines'][0]['partial_amount_paid'], 123.5)
        path = '/order-amendments/' + proposal.json['uid'] + '/cash-refund'
        ack_path = path + '/acknowledge'
        # Customer cannot acknowledge before vendor records repayment
        self.assertEqual(self.post(ack_path, {'decision': 'accepted'}, user='customer').status_code, 409)
        self.assertEqual(self.post(path, {'reference': 'cash repaid in person'}, user='other_vendor').status_code, 403)
        self.assertEqual(self.post(path, {'reference': ''}, user='vendor').status_code, 422)
        result = self.post(path, {'reference': 'cash repaid in person'}, user='vendor')
        self.assertEqual(result.json['cash_refund_status'], 'awaiting_customer_confirmation')
        self.assertEqual(self.post(path, {'reference': 'retry'}, user='vendor').json, result.json)
        # Only customer can acknowledge; contesting requires a reason
        self.assertEqual(self.post(ack_path, {'decision': 'accepted'}, user='vendor').status_code, 403)
        self.assertEqual(self.post(ack_path, {'decision': 'contested', 'reason': 'no'}, user='customer').status_code, 422)
        contested = self.post(ack_path, {'decision': 'contested', 'reason': 'Did not receive cash'}, user='customer')
        self.assertEqual(contested.status_code, 200, contested.json)
        self.assertEqual(contested.json['cash_refund_status'], 'contested')
        # Vendor can re-record after contestation, then customer confirms
        re_recorded = self.post(path, {'reference': 'UPI ref 98765'}, user='vendor')
        self.assertEqual(re_recorded.status_code, 200)
        self.assertEqual(re_recorded.json['cash_refund_status'], 'awaiting_customer_confirmation')
        confirmed = self.post(ack_path, {'decision': 'accepted'}, user='customer')
        self.assertEqual(confirmed.status_code, 200, confirmed.json)
        self.assertEqual(confirmed.json['cash_refund_status'], 'completed')
        # Idempotent repeat accept; cannot contest after completed
        self.assertEqual(self.post(ack_path, {'decision': 'accepted'}, user='customer').json, confirmed.json)
        self.assertEqual(self.post(ack_path, {'decision': 'contested', 'reason': 'Too late'}, user='customer').status_code, 409)
        self.provider.payment.refund.assert_not_called()

    def test_authorization_stale_revision_and_idempotency(self):
        self.place()
        self.assertEqual(self.propose(user='other_vendor').status_code, 403)
        self.assertEqual(self.propose(user='customer').status_code, 403)
        proposal = self.propose(key='same-proposal')
        self.assertEqual(self.propose(key='same-proposal').json, proposal.json)
        self.assertEqual(self.propose([self.desired(8)], key='same-proposal').status_code, 409)
        self.assertEqual(self.propose().status_code, 409)
        self.assertEqual(self.decide(proposal, user='vendor').status_code, 403)
        self.assertEqual(self.decide(proposal, user='other_customer').status_code, 403)
        self.assertEqual(self.decide(proposal, revision=1).status_code, 409)
        self.assertEqual(self.decide(proposal).status_code, 200)
        self.assertEqual(self.propose(revision=0).status_code, 409)
        self.assertEqual(self.propose([self.desired(6)], revision=1).status_code, 201)

    def test_pending_proposal_blocks_fulfillment_discount_cancel_and_checkout(self):
        self.place('razorpay')
        proposal = self.propose()
        response = self.client.put(f'/vendors/orders/{self.anchor}/status', json={'status': 'confirmed'}, headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.post(f'/orders/{self.anchor}/cancel').status_code, 409)
        self.assertEqual(self.post('/razorpayApi/orders', {'purpose': 'order', 'reference_id': self.anchor}).status_code, 409)
        self.assertEqual(self.decide(proposal, decision='rejected').status_code, 200)
        self.assertFalse(self.row()['amendment_pending'])

    def test_missing_item_reduction_and_explicit_removed_restock(self):
        self.place()
        del self.store.data[(storage.SHOP_ITEMS, 'rice')]
        self.assertEqual(self.decide(self.propose()).status_code, 200)
        self.assertEqual(self.row()['quantity'], 7)
        self.store.data[(storage.SHOP_ITEMS, 'rice')] = {'vendor_id': 'vendor', 'price': 12.35, 'stock_quantity': 0}
        result = self.decide(self.propose([self.desired(5, restock=True)], revision=1))
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.stock(), 2)

    def test_substitution_reserves_new_product_and_tombstones_old(self):
        self.store.data[(storage.USERS, 'vendor')]['phone'] = 'shop-contact'
        self.place()
        result = self.decide(self.propose([self.desired(2, item='milk')]))
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.row()['status'], 'removed')
        self.assertEqual(self.stock(), 0)
        self.assertEqual(self.stock('milk'), 3)
        current = self.store.data[('order_batches', self.batch_id)]['response']['order_ids']
        self.assertEqual(len(current), 1)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, current[0])]['item_id'], 'milk')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, current[0])]['vendor_phone'], 'shop-contact')

    def test_online_increase_reserves_then_applies_only_after_capture(self):
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(4)])
        accepted = self.decide(proposal)
        self.assertEqual(accepted.status_code, 200, accepted.json)
        self.assertEqual(accepted.json['status'], 'awaiting_payment')
        self.assertEqual(accepted.json['amount_due'], 24.7)
        self.assertEqual(self.row()['quantity'], 2)
        self.assertEqual(self.stock(), 6)
        checkout = self.post('/razorpayApi/orders', {'purpose': 'order_amendment', 'reference_id': proposal.json['uid'], 'amount': 24.7})
        self.assertEqual(checkout.status_code, 201, checkout.json)
        intent_id = checkout.json['backend_order_id']
        result = razorpay_api.settle_payment_order(intent_id, 'pay_extra')
        self.assertEqual(result['settlement_status'], 'settled', result)
        self.assertEqual(self.row()['quantity'], 4)
        self.assertEqual(self.row()['partial_amount_paid'], 49.4)
        self.assertEqual(self.stock(), 6)
        self.assertEqual(razorpay_api.settle_payment_order(intent_id, 'pay_extra')['status'], 'already_paid')
        proposal_status = self.client.get('/order-amendments/' + proposal.json['uid'], headers={'Authorization': 'Bearer customer'}).json
        self.assertEqual(proposal_status['status'], 'applied')

    def test_online_withdraw_releases_extra_and_late_capture_requires_review(self):
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(4)])
        self.decide(proposal)
        checkout = self.post('/razorpayApi/orders', {'purpose': 'order_amendment', 'reference_id': proposal.json['uid']})
        self.assertEqual(checkout.status_code, 201, checkout.json)
        result = self.post('/order-amendments/' + proposal.json['uid'] + '/withdraw', user='vendor')
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.stock(), 8)
        self.assertEqual(self.row()['quantity'], 2)
        settled = razorpay_api.settle_payment_order(checkout.json['backend_order_id'], 'pay_late')
        self.assertEqual(settled['settlement_status'], 'requires_review')
        self.assertEqual(self.row()['quantity'], 2)
        self.assertEqual(self.stock(), 8)
        self.assertEqual(self.store.data[('order_batches', self.batch_id)]['payment_review_required'], True)

    def test_expiry_releases_reservation_without_payment_intent(self):
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(4)])
        self.decide(proposal)
        self.store.data[(amendments.AMENDMENTS, proposal.json['uid'])]['expires_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        history = self.client.get(f'/orders/{self.anchor}/amendments', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(history.status_code, 200, history.json)
        self.assertEqual(history.json[0]['status'], 'expired')
        self.assertEqual(self.stock(), 8)
        self.assertFalse(self.row()['amendment_pending'])

    def test_khata_delta_and_overpaid_manual_refund(self):
        self.ledger(balance=0)
        placed = self.place('khata')
        self.assertEqual(self.post(f"/vendors/khata/order-requests/{placed.json['khata_request_id']}/decision", {'decision': 'accepted'}, user='vendor').status_code, 200)
        self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'] = 10
        result = self.decide(self.propose())
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 0)
        self.assertEqual(result.json['cash_refund_amount'], 27.05)
        self.assertEqual(result.json['amount_due'], 0)
        self.assertEqual(self.row()['due_amount'], 0)
        self.assertEqual(self.row()['partial_amount_paid'], 0)
        adjustments = [row for row in self.values(storage.KHATA_TRANSACTIONS) if row.get('amendment_id')]
        self.assertEqual(adjustments[0]['amount'], 10)
        self.assertEqual(adjustments[0]['type'], 'debit')

    def test_rollback_accept_changes_neither_stock_balance_nor_history(self):
        self.place(quantity=2)
        proposal = self.propose([self.desired(4)])
        before = copy.deepcopy(self.store.data)
        self.store.fail_commit = True
        with self.assertRaisesRegex(RuntimeError, 'simulated write failure'):
            self.decide(proposal)
        self.assertEqual(self.store.data, before)

    def test_duplicate_concurrent_accept_applies_once(self):
        self.place()
        proposal = self.propose()
        def accept(_):
            with self.app.test_client() as client:
                return client.post('/order-amendments/' + proposal.json['uid'] + '/decision', json={'decision': 'accepted', 'revision': 0},
                                   headers={'Authorization': 'Bearer customer'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(accept, range(2))), [200, 200])
        self.assertEqual(self.row()['pricing_revision'], 1)
        self.assertEqual(self.stock(), 0)

    def test_frozen_promotion_threshold_loss_does_not_choose_a_new_promotion(self):
        now = datetime.now(timezone.utc)
        self.store.data[('promotions', 'original')] = {'vendor_id': 'vendor', 'shop_id': 'vendor', 'target_type': 'shop',
            'status': 'approved', 'revision': 1, 'approved_revision': 1, 'discount_type': 'percentage', 'discount_value': 10,
            'minimum_order_amount': 100, 'starts_at': (now - timedelta(days=1)).isoformat(), 'ends_at': (now + timedelta(days=1)).isoformat()}
        self.place('cash')
        self.assertEqual(self.row()['total_price'], 111.15)
        self.store.data[('promotions', 'original')]['discount_value'] = 90
        self.store.data[('promotions', 'original')]['ends_at'] = (now - timedelta(seconds=1)).isoformat()
        proposal = self.propose()
        self.assertEqual(proposal.json['new_total'], 86.45)
        self.assertEqual(proposal.json['lines'][0]['discount_amount'], 0)
        self.assertEqual(proposal.json['lines'][0]['promotion_revision'], 1)
        self.assertEqual(self.decide(proposal).status_code, 200)

    def test_multiple_revisions_captures_and_full_refund_use_all_remaining_quotas(self):
        self.place('razorpay', paid=True)
        first = self.propose()
        self.assertEqual(self.decide(first).json['refund_status'], 'completed')
        self.store.data[(storage.SHOP_ITEMS, 'rice')].update({'stock_quantity': 5, 'is_available': True})
        second = self.propose([self.desired(9)], revision=1)
        self.assertEqual(self.decide(second).json['status'], 'awaiting_payment')
        checkout = self.post('/razorpayApi/orders', {'purpose': 'order_amendment', 'reference_id': second.json['uid']})
        self.assertEqual(checkout.status_code, 201, checkout.json)
        intent = self.store.data[('payment_orders', checkout.json['backend_order_id'])]
        self.captures['pay_extra'] = {'id': 'pay_extra', 'order_id': intent['razorpay_order_id'], 'amount': 2470,
                                       'currency': 'INR', 'status': 'captured', 'captured': True}
        self.assertEqual(razorpay_api.settle_payment_order(checkout.json['backend_order_id'], 'pay_extra')['settlement_status'], 'settled')
        third = self.propose([self.desired(6)], revision=2)
        self.assertEqual(self.decide(third).json['refund_status'], 'completed')
        self.assertEqual(self.row()['total_price'], 74.1)
        cancelled = order_refunds.refund_order(self.anchor, 'vendor')
        self.assertEqual(cancelled['status'], 'completed', cancelled)
        self.assertEqual(self.row()['status'], 'cancelled')
        self.assertEqual(self.store.data[(amendments.QUOTAS, 'pay_original')]['reserved_paise'], 12350)
        self.assertEqual(self.store.data[(amendments.QUOTAS, 'pay_extra')]['reserved_paise'], 2470)
        total_refunded = sum(call.args[1]['amount'] for call in self.provider.payment.refund.call_args_list)
        self.assertEqual(total_refunded, 14820)
        count = self.provider.payment.refund.call_count
        self.assertEqual(order_refunds.refund_order(self.anchor, 'vendor')['status'], 'completed')
        self.assertEqual(self.provider.payment.refund.call_count, count)

    def test_provider_timeout_leaves_applied_retryable_with_stable_request_and_no_duplicate_accept(self):
        self.place('razorpay', paid=True)
        self.provider.payment.refund.side_effect = TimeoutError('response lost')
        proposal = self.propose()
        accepted = self.decide(proposal)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json['status'], 'applied')
        self.assertEqual(accepted.json['refund_status'], 'retryable')
        first_call = self.provider.payment.refund.call_args
        self.assertEqual(self.decide(proposal).json['refund_status'], 'retryable')
        self.provider.payment.refund.assert_called_once()
        self.provider.payment.refund.side_effect = lambda payment_id, body, **kwargs: {
            'id': 'rfnd_recovered', 'payment_id': payment_id, 'amount': body['amount'], 'currency': 'INR', 'status': 'processed'}
        response = self.post('/order-amendments/' + proposal.json['uid'] + '/refund', user='vendor')
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(first_call, self.provider.payment.refund.call_args)
        self.assertEqual(self.store.data[(amendments.QUOTAS, 'pay_original')]['reserved_paise'], 3705)

    def test_concurrent_refund_retries_share_a_lease(self):
        import threading
        self.place('razorpay', paid=True)
        self.provider.payment.refund.side_effect = TimeoutError()
        proposal = self.propose()
        self.decide(proposal)
        entered, release = threading.Event(), threading.Event()
        def provider(payment_id, body, **kwargs):
            entered.set()
            release.wait(5)
            return {'id': 'rfnd_once', 'payment_id': payment_id, 'amount': body['amount'], 'currency': 'INR', 'status': 'processed'}
        self.provider.payment.refund.side_effect = provider
        job_id = self.store.data[(amendments.AMENDMENTS, proposal.json['uid'])]['refund_job_ids'][0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(amendments.process_refund_job, job_id, 'vendor')
            self.assertTrue(entered.wait(5))
            second = amendments.process_refund_job(job_id, 'vendor')
            self.assertEqual(second['status'], 'processing')
            release.set()
            self.assertEqual(first.result()['status'], 'completed')
        self.assertEqual(self.provider.payment.refund.call_count, 2)  # initial timeout plus one leased retry

    def test_reserved_new_item_cannot_be_deleted_and_missing_inventory_capture_needs_review(self):
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(2), self.desired(1, item='milk')])
        self.assertEqual(self.decide(proposal).json['status'], 'awaiting_payment')
        response = self.client.delete('/vendors/items/milk', headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(response.status_code, 409)
        checkout = self.post('/razorpayApi/orders', {'purpose': 'order_amendment', 'reference_id': proposal.json['uid']})
        del self.store.data[(storage.SHOP_ITEMS, 'milk')]
        result = razorpay_api.settle_payment_order(checkout.json['backend_order_id'], 'pay_missing_inventory')
        self.assertEqual(result['settlement_status'], 'requires_review')
        self.assertEqual(self.row()['quantity'], 2)
        self.assertEqual(len(self.values(storage.CUSTOMER_ORDERS)), 1)
        self.assertEqual(self.store.data[(amendments.AMENDMENTS, proposal.json['uid'])]['status'], 'requires_review')
        self.store.data[(storage.SHOP_ITEMS, 'milk')] = {'vendor_id': 'vendor', 'price': 20, 'stock_quantity': 4}
        self.assertEqual(self.client.delete('/vendors/items/milk', headers={'Authorization': 'Bearer vendor'}).status_code, 409)

    def test_admin_cannot_delete_pending_or_reserved_amendment_product(self):
        self.store.data[(storage.USERS, 'admin')] = {'role': 'admin'}
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(2), self.desired(1, item='milk')])
        self.assertEqual(proposal.status_code, 201, proposal.json)
        for status in ('pending', 'awaiting_payment', 'requires_review'):
            if status == 'awaiting_payment':
                self.assertEqual(self.decide(proposal).json['status'], 'awaiting_payment')
            elif status == 'requires_review':
                self.store.data[(amendments.AMENDMENTS, proposal.json['uid'])]['status'] = status
            before = copy.deepcopy(self.store.data)
            with self.subTest(status=status):
                try:
                    response = self.client.delete('/admin/products/milk', headers={'Authorization': 'Bearer admin'})
                    self.assertEqual(response.status_code, 409, response.json)
                    self.assertEqual(self.store.data, before)
                    admin.log_admin_action.assert_not_called()
                finally:
                    self.store.data = before

    def test_admin_can_delete_after_amendment_withdrawal_releases_reservation(self):
        self.store.data[(storage.USERS, 'admin')] = {'role': 'admin'}
        self.place('razorpay', quantity=2, paid=True)
        proposal = self.propose([self.desired(2), self.desired(1, item='milk')])
        self.assertEqual(self.decide(proposal).json['status'], 'awaiting_payment')
        self.assertEqual(self.stock('milk'), 4)
        withdrawn = self.post('/order-amendments/' + proposal.json['uid'] + '/withdraw', user='vendor')
        self.assertEqual(withdrawn.status_code, 200, withdrawn.json)
        self.assertEqual(self.stock('milk'), 5)
        response = self.client.delete('/admin/products/milk', headers={'Authorization': 'Bearer admin'})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertNotIn((storage.SHOP_ITEMS, 'milk'), self.store.data)
        admin.log_admin_action.assert_called_once()

    def test_legacy_unbatched_checkout_review_blocks_all_mutations(self):
        for paid in (False, True):
            with self.subTest(paid=paid):
                self.place('razorpay', quantity=2, paid=paid)
                self.store.data.pop(('order_batches', self.batch_id))
                self.row().pop('batch_id')
                original_id = self.anchor
                proposal = self.propose([self.desired(4)])
                self.assertEqual(proposal.status_code, 201, proposal.json)
                self.assertEqual(self.decide(proposal).json['status'], 'awaiting_payment')
                checkout = self.post('/razorpayApi/orders', {'purpose': 'order_amendment', 'reference_id': proposal.json['uid']})
                self.assertEqual(checkout.status_code, 201, checkout.json)
                withdrawn = self.post('/order-amendments/' + proposal.json['uid'] + '/withdraw', user='vendor')
                self.assertEqual(withdrawn.status_code, 200, withdrawn.json)
                self.assertTrue(self.store.data[('order_batches', 'single_' + original_id)]['payment_review_required'])
                for method, suffix, payload in (
                        ('PUT', '/status', {'status': 'confirmed'}),
                        ('POST', '/payment/confirm', None),
                        ('PUT', '/discount', {'amount': 0})):
                    before = copy.deepcopy(self.store.data)
                    response = self.client.open('/vendors/orders/' + original_id + suffix, method=method, json=payload,
                                                headers={'Authorization': 'Bearer vendor'})
                    self.assertEqual(response.status_code, 409, response.json)
                    self.assertIn('needs reconciliation', response.json['detail'])
                    self.assertEqual(self.store.data, before)
                before = copy.deepcopy(self.store.data)
                cancelled = self.post('/orders/' + original_id + '/cancel')
                self.assertEqual(cancelled.status_code, 409, cancelled.json)
                self.assertEqual(self.store.data, before)
                new_proposal = self.propose([self.desired(3)])
                self.assertEqual(new_proposal.status_code, 409, new_proposal.json)
                self.assertIn('needs reconciliation', new_proposal.json['detail'])
                self.assertEqual(self.row()['batch_id'], 'single_' + original_id)
                self.assertEqual(self.row()['quantity'], 2)
                self.assertEqual(self.row()['status'], 'pending')

    def test_legacy_first_proposal_preserves_raw_id_and_current_bill_group(self):
        self.place('cash', quantity=2)
        original_id = self.anchor
        original_created = self.row()['created_at']
        self.store.data.pop(('order_batches', self.batch_id))
        self.row().pop('batch_id')
        proposal = self.propose([self.desired(1)])
        self.assertEqual(proposal.status_code, 201, proposal.json)
        self.assertEqual(self.row()['batch_id'], 'single_' + original_id)
        self.assertEqual(proposal.json['original_lines'][0]['line_id'], original_id)
        self.assertEqual(self.decide(proposal).status_code, 200)
        self.assertEqual(self.row()['batch_id'], 'single_' + original_id)
        self.assertEqual(self.row()['created_at'], original_created)
        self.assertEqual(self.row()['pricing_revision'], 1)
        bill = self.client.get('/orders/' + original_id + '/invoice', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(bill.status_code, 200, bill.json)
        self.assertEqual([line['order_id'] for line in bill.json['lines']], [original_id])
        self.assertEqual(bill.json['total'], 12.35)
        self.assertEqual(len(self.values(storage.CUSTOMER_ORDERS)), 1)

    def test_zero_order_change_never_creates_zero_payment_or_refund(self):
        self.place('cash')
        proposal = self.propose(lines=[])
        result = self.decide(proposal)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['new_total'], 0)
        self.assertEqual(result.json['amount_due'], 0)
        self.assertEqual(result.json['refund_status'], 'none')
        self.assertEqual(self.row()['status'], 'removed')
        self.provider.order.create.assert_not_called()
        self.provider.payment.refund.assert_not_called()

    def test_unpaid_increase_and_decrease_reconcile_totals(self):
        self.place('cash', quantity=2)
        inc = self.propose([self.desired(5)])
        self.assertEqual(inc.status_code, 201, inc.json)
        applied_inc = self.decide(inc)
        self.assertEqual(applied_inc.status_code, 200, applied_inc.json)
        self.assertEqual(self.row()['quantity'], 5)
        self.assertEqual(self.row()['total_price'], 61.75)
        self.assertEqual(self.row()['due_amount'], 61.75)
        self.assertEqual(self.row()['partial_amount_paid'], 0.0)

        dec = self.propose([self.desired(3)], revision=1)
        self.assertEqual(dec.status_code, 201, dec.json)
        applied_dec = self.decide(dec)
        self.assertEqual(applied_dec.status_code, 200, applied_dec.json)
        self.assertEqual(self.row()['quantity'], 3)
        self.assertEqual(self.row()['total_price'], 37.05)
        self.assertEqual(self.row()['due_amount'], 37.05)

    def test_partially_paid_cash_batch_increase_and_decrease_with_measurement_and_self_order(self):
        # Set up a self-ordered (vendor == customer) partially paid cash batch matching Apple (0.1kg @ ₹225/kg) + Banana (1pc @ ₹6)
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 225.0, 'stock_quantity': 5000, 'name': 'Apple',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        self.store.data[(storage.SHOP_ITEMS, 'banana')] = {
            'vendor_id': 'vendor', 'price': 6.0, 'stock_quantity': 20, 'name': 'Banana',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        batch_res = self.post('/orders/batch', {
            'payment_method': 'cash',
            'items': [
                {'item_id': 'apple', 'quantity': 100, 'quantity_unit': 'g'},
                {'item_id': 'banana', 'quantity': 1, 'quantity_unit': 'piece'},
            ],
        }, user='vendor')
        self.assertEqual(batch_res.status_code, 201, batch_res.json)
        apple_id, banana_id = batch_res.json['order_ids']
        # Simulate partially paid state where Apple (₹22.50) is paid and Banana (₹6.00) is pending
        apple_row = self.store.data[(storage.CUSTOMER_ORDERS, apple_id)]
        apple_row.update({'payment_status': 'paid', 'partial_amount_paid': 22.5, 'due_amount': 0.0, 'receipt_number': 'REC-PART1'})
        self.store.data[('order_batches', batch_res.json['batch_id'])]['cash_received_paise'] = 2250
        self.anchor = apple_id

        # 1. Quantity increase: Apple 0.1kg -> 0.2kg (₹45.00), Banana stays 1pc (₹6.00) -> New Total ₹51.00, Paid ₹22.50, Due ₹28.50
        inc_prop = self.post(f'/vendors/orders/{apple_id}/amendments', {
            'revision': 0,
            'reason': 'Customer requested 200g apples',
            'lines': [
                {'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g', 'restock_removed': False},
                {'item_id': 'banana', 'quantity': 1, 'quantity_unit': 'piece', 'restock_removed': False},
            ],
        }, user='vendor', key='self-cash-inc')
        self.assertEqual(inc_prop.status_code, 201, inc_prop.json)
        self.assertEqual(inc_prop.json['old_total'], 28.5)
        self.assertEqual(inc_prop.json['new_total'], 51.0)
        self.assertEqual(inc_prop.json['amount_due'], 28.5)

        decided_inc = self.post('/order-amendments/' + inc_prop.json['uid'] + '/decision', {
            'decision': 'accepted', 'revision': 0,
        }, user='vendor')
        self.assertEqual(decided_inc.status_code, 200, decided_inc.json)
        apple_after = self.store.data[(storage.CUSTOMER_ORDERS, apple_id)]
        banana_after = self.store.data[(storage.CUSTOMER_ORDERS, banana_id)]
        self.assertEqual(apple_after['quantity'], 200)
        self.assertEqual(round(apple_after['total_price'] + banana_after['total_price'], 2), 51.0)
        self.assertEqual(round(apple_after['partial_amount_paid'] + banana_after['partial_amount_paid'], 2), 22.5)
        self.assertEqual(round(apple_after['due_amount'] + banana_after['due_amount'], 2), 28.5)
        self.assertEqual(apple_after['payment_status'], 'partially_paid')

        # 2. Confirm remaining cash balance (₹28.50) and verify exact cash collection
        confirm_res = self.post(f'/vendors/orders/{apple_id}/payment/confirm', user='vendor')
        self.assertEqual(confirm_res.status_code, 200, confirm_res.json)
        self.assertIsNotNone(confirm_res.json.get('receipt_number'))
        self.assertEqual(self.store.data[('order_batches', batch_res.json['batch_id'])]['cash_received_paise'], 5100)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, apple_id)]['due_amount'], 0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, banana_id)]['due_amount'], 0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, apple_id)]['payment_status'], 'paid')

        # 3. Quantity decrease below paid amount: Apple 200g -> 50g (₹11.25), Banana -> 1pc (₹6.00) -> New Total ₹17.25, Refund Due ₹33.75
        dec_prop = self.post(f'/vendors/orders/{apple_id}/amendments', {
            'revision': 1,
            'reason': 'Only 50g left',
            'lines': [
                {'item_id': 'apple', 'quantity': 50, 'quantity_unit': 'g', 'restock_removed': False},
                {'item_id': 'banana', 'quantity': 1, 'quantity_unit': 'piece', 'restock_removed': False},
            ],
        }, user='vendor', key='self-cash-dec')
        self.assertEqual(dec_prop.status_code, 201, dec_prop.json)
        self.assertEqual(dec_prop.json['new_total'], 17.25)
        self.assertEqual(dec_prop.json['refund_due'], 33.75)
        decided_dec = self.post('/order-amendments/' + dec_prop.json['uid'] + '/decision', {
            'decision': 'accepted', 'revision': 1,
        }, user='vendor')
        self.assertEqual(decided_dec.status_code, 200, decided_dec.json)
        self.assertEqual(decided_dec.json['cash_refund_amount'], 33.75)
        self.assertEqual(decided_dec.json['cash_refund_status'], 'pending')

    def test_partially_paid_khata_increase_and_decrease_reconciles_ledger_and_rejects_self_khata(self):
        # Verify Khata still strictly forbids self-orders (vendor == customer)
        self.store.data[(storage.CUSTOMER_ORDERS, 'bad_khata')] = {
            'customer_id': 'vendor', 'vendor_id': 'vendor', 'item_id': 'rice', 'quantity': 1,
            'total_price': 12.35, 'payment_method': 'khata', 'status': 'pending', 'pricing_revision': 0,
        }
        self.assertEqual(self.post('/vendors/orders/bad_khata/amendments', {
            'revision': 0, 'reason': 'Test', 'lines': [self.desired(2)],
        }, user='vendor', key='self-khata-rejected').status_code, 404)

        self.ledger(balance=0)
        res = self.place('khata', quantity=4)  # 4 * 12.35 = 49.40 -> pending until vendor accepts
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 0)
        self.assertEqual(self.post(f"/vendors/khata/order-requests/{res.json['khata_request_id']}/decision", {'decision': 'accepted'}, user='vendor').status_code, 200)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 49.4)
        # Customer partially pays ₹20.00 against Khata -> balance = 29.40
        self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'] = 29.4

        # Quantity increase: 4 -> 6 (₹74.10, delta +24.70) -> ledger balance = 54.10
        inc_prop = self.propose([self.desired(6)])
        self.assertEqual(inc_prop.status_code, 201, inc_prop.json)
        inc_dec = self.decide(inc_prop)
        self.assertEqual(inc_dec.status_code, 200, inc_dec.json)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 54.1)
        self.assertEqual(self.row()['total_price'], 74.1)
        self.assertEqual(self.row()['due_amount'], 54.1)
        txns = [t for t in self.values(storage.KHATA_TRANSACTIONS) if t.get('amendment_id') == inc_prop.json['uid']]
        self.assertEqual((txns[0]['type'], txns[0]['amount']), ('credit', 24.7))

        # Quantity decrease: 6 -> 1 (₹12.35, delta -61.75) -> balance becomes 0, repayment 7.65
        dec_prop = self.propose([self.desired(1)], revision=1)
        self.assertEqual(dec_prop.status_code, 201, dec_prop.json)
        dec_dec = self.decide(dec_prop)
        self.assertEqual(dec_dec.status_code, 200, dec_dec.json)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 0.0)
        self.assertEqual(self.row()['total_price'], 12.35)
        self.assertEqual(self.row()['due_amount'], 0.0)
        self.assertEqual(self.row()['payment_status'], 'paid')
        self.assertEqual(dec_dec.json['cash_refund_amount'], 7.65)
        txns_dec = [t for t in self.values(storage.KHATA_TRANSACTIONS) if t.get('amendment_id') == dec_prop.json['uid']]
        self.assertEqual((txns_dec[0]['type'], txns_dec[0]['amount']), ('debit', 54.1))

    def test_invalid_quantity_and_unit_rejected_without_mutation(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 225.0, 'stock_quantity': 5000, 'name': 'Apple',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 100, 'quantity_unit': 'g'})
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']
        before = copy.deepcopy(self.store.data)
        for bad_line in (
            {'item_id': 'apple', 'quantity': -5, 'quantity_unit': 'g', 'restock_removed': False},
            {'item_id': 'apple', 'quantity': True, 'quantity_unit': 'g', 'restock_removed': False},
            {'item_id': 'apple', 'quantity': 100, 'quantity_unit': 'kg', 'restock_removed': False},
            {'item_id': 'apple', 'quantity': 100, 'quantity_unit': 'piece', 'restock_removed': False},
        ):
            r = self.post(f'/vendors/orders/{order_id}/amendments', {
                'revision': 0, 'reason': 'Bad unit or qty', 'lines': [bad_line],
            }, user='vendor', key='bad-line-' + str(bad_line))
            self.assertEqual(r.status_code, 422, r.json)
        self.assertEqual(self.store.data, before)

    def test_v1_vendor_rate_amendment_weighted_and_paid_refund_and_invalid_price(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 225.0, 'stock_quantity': 5000, 'name': 'Apple',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g'})
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, order_id)]['total_price'], 45.0)

        # Invalid/negative/zero prices rejected cleanly
        for bad_price in (-10, 0, 'abc', True):
            bad = self.post(f'/vendors/orders/{order_id}/amendments', {
                'revision': 0,
                'reason': 'Invalid rate',
                'lines': [{'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g', 'restock_removed': False, 'unit_price': bad_price}],
            }, user='vendor', key=f'bad-rate-{bad_price}')
            self.assertEqual(bad.status_code, 422, bad.json)

        # Valid rate increase: 0.2 kg from ₹225/kg -> ₹240/kg = ₹48.00
        up = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 0,
            'reason': 'Market price update',
            'lines': [{'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g', 'restock_removed': False, 'unit_price': 240.0}],
        }, user='vendor', key='rate-up-1')
        self.assertEqual(up.status_code, 201, up.json)
        self.assertEqual(up.json['old_total'], 45.0)
        self.assertEqual(up.json['new_total'], 48.0)
        self.assertEqual(up.json['amount_due'], 48.0)
        decided = self.post(f'/order-amendments/{up.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(decided.status_code, 200, decided.json)
        row = self.store.data[(storage.CUSTOMER_ORDERS, order_id)]
        self.assertEqual(row['item_selling_price'], 240.0)
        self.assertEqual(row['total_price'], 48.0)
        self.assertEqual(row['due_amount'], 48.0)

        # Confirm cash payment of ₹48.00, then decrease rate to ₹200/kg -> ₹40.00, refund_due ₹8.00
        self.assertEqual(self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor').status_code, 200)
        down = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 1,
            'reason': 'Discounted rate',
            'lines': [{'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g', 'restock_removed': False, 'unit_price': 200.0}],
        }, user='vendor', key='rate-down-1')
        self.assertEqual(down.status_code, 201, down.json)
        self.assertEqual(down.json['new_total'], 40.0)
        self.assertEqual(down.json['refund_due'], 8.0)
        decided2 = self.post(f'/order-amendments/{down.json["uid"]}/decision', {'decision': 'accepted', 'revision': 1}, user='customer')
        self.assertEqual(decided2.status_code, 200, decided2.json)
        self.assertEqual(decided2.json['cash_refund_amount'], 8.0)
        self.assertEqual(decided2.json['cash_refund_status'], 'pending')

    def test_v3_and_cross_side_stock_reservation_and_structured_insufficient_stock(self):
        # Physical stock: 10 kg (10000 g). Order reserves 2 kg (2000 g) -> remaining stock_quantity = 8000 g.
        # Another order reserves 3 kg (3000 g) -> remaining stock_quantity = 5000 g (additional available = 5 kg, total = 7 kg).
        self.store.data[(storage.SHOP_ITEMS, 'rice_kg')] = {
            'vendor_id': 'vendor', 'price': 60.0, 'stock_quantity': 10000, 'name': 'Basmati Rice',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        r1 = self.post('/orders', {'item_id': 'rice_kg', 'quantity': 2000, 'quantity_unit': 'g'})
        self.assertEqual(r1.status_code, 201)
        order1 = r1.json['order_id']
        r2 = self.post('/orders', {'item_id': 'rice_kg', 'quantity': 3000, 'quantity_unit': 'g'})
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 5000)

        # Vendor tries 8 kg (8000 g) -> exceeds 7 kg available (2 kg own + 5 kg free) -> structured 409
        too_much = self.post(f'/vendors/orders/{order1}/amendments', {
            'revision': 0,
            'reason': 'Need 8kg',
            'lines': [{'item_id': 'rice_kg', 'quantity': 8000, 'quantity_unit': 'g', 'restock_removed': False}],
        }, user='vendor', key='stock-too-much')
        self.assertEqual(too_much.status_code, 409)
        self.assertEqual(too_much.json.get('code'), 'INSUFFICIENT_STOCK')
        self.assertEqual(too_much.json.get('requested_quantity'), 8000)
        self.assertEqual(too_much.json.get('available_quantity'), 7000)
        self.assertEqual(too_much.json.get('unit'), 'g')

        # Vendor proposes 6 kg (6000 g -> +4000 g) -> reserves 4000 g immediately, leaving 1000 g free
        ok_prop = self.post(f'/vendors/orders/{order1}/amendments', {
            'revision': 0,
            'reason': 'Increase to 6kg',
            'lines': [{'item_id': 'rice_kg', 'quantity': 6000, 'quantity_unit': 'g', 'restock_removed': False}],
        }, user='vendor', key='stock-ok')
        self.assertEqual(ok_prop.status_code, 201, ok_prop.json)
        self.assertTrue(ok_prop.json['stock_reserved'])
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 1000)

        # Another customer consumes the remaining 1000 g
        r3 = self.post('/orders', {'item_id': 'rice_kg', 'quantity': 1000, 'quantity_unit': 'g'})
        self.assertEqual(r3.status_code, 201)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 0)

        # Customer approves ok_prop: succeeds without double-counting stock!
        acc = self.post(f'/order-amendments/{ok_prop.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(acc.status_code, 200, acc.json)
        self.assertEqual(acc.json['status'], 'applied')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, order1)]['quantity'], 6000)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 0)

        # If vendor proposes a decrease or withdraws an increase, reserved stock is released cleanly
        self.store.data[(storage.SHOP_ITEMS, 'rice_kg')].update({'stock_quantity': 2000, 'is_available': True})
        prop_w = self.post(f'/vendors/orders/{order1}/amendments', {
            'revision': 1,
            'reason': 'Increase to 7kg',
            'lines': [{'item_id': 'rice_kg', 'quantity': 7000, 'quantity_unit': 'g', 'restock_removed': False}],
        }, user='vendor', key='stock-withdraw')
        self.assertEqual(prop_w.status_code, 201)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 1000)
        wd = self.post(f'/order-amendments/{prop_w.json["uid"]}/withdraw', {}, user='vendor')
        self.assertEqual(wd.status_code, 200)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'rice_kg')]['stock_quantity'], 2000)

    def test_c1_c2_customer_quantity_and_add_items_requests_and_vendor_decision(self):
        self.store.data[(storage.SHOP_ITEMS, 'tomato')] = {
            'vendor_id': 'vendor', 'price': 40.0, 'stock_quantity': 10, 'name': 'Tomato',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        self.store.data[(storage.SHOP_ITEMS, 'onion')] = {
            'vendor_id': 'vendor', 'price': 30.0, 'stock_quantity': 5, 'name': 'Onion',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        r = self.post('/orders', {'item_id': 'tomato', 'quantity': 2, 'quantity_unit': 'piece'})
        self.assertEqual(r.status_code, 201)
        order_id = r.json['order_id']

        # Context returns ordered + additional stock + catalog
        ctx_res = self.client.get(f'/orders/{order_id}/amendment-context', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(ctx_res.status_code, 200, ctx_res.json)
        self.assertEqual(ctx_res.json['items'][0]['ordered_quantity'], 2)
        self.assertEqual(ctx_res.json['items'][0]['additional_available'], 8)
        catalog_ids = {i['id'] for i in ctx_res.json['catalog_items']}
        self.assertTrue({'tomato', 'onion'}.issubset(catalog_ids))

        # Customer cannot alter unit_price
        bad_cust = self.post(f'/orders/{order_id}/amendment-requests', {
            'revision': 0, 'kind': 'customer_quantity_request', 'reason': 'Lower price',
            'lines': [{'item_id': 'tomato', 'quantity': 3, 'quantity_unit': 'piece', 'unit_price': 10}],
        }, user='customer', key='cust-no-price')
        self.assertEqual(bad_cust.status_code, 403)

        # Customer submits quantity + add-item request; does NOT mutate order or stock until vendor approves
        req = self.post(f'/orders/{order_id}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request', 'reason': 'Please add onions and 1 more tomato',
            'lines': [
                {'item_id': 'tomato', 'quantity': 3, 'quantity_unit': 'piece', 'restock_removed': False},
                {'item_id': 'onion', 'quantity': 2, 'quantity_unit': 'piece', 'restock_removed': False},
            ],
        }, user='customer', key='cust-add-1')
        self.assertEqual(req.status_code, 201, req.json)
        self.assertEqual(req.json['status'], 'pending_vendor_approval')
        self.assertFalse(req.json['stock_reserved'])
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'tomato')]['stock_quantity'], 8)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'onion')]['stock_quantity'], 5)

        # Customer cannot approve their own request
        self.assertEqual(self.post(f'/order-amendments/{req.json["uid"]}/decision', {
            'decision': 'accepted', 'revision': 0,
        }, user='customer').status_code, 403)

        # Vendor approves -> adds Onion line to same batch, updates Tomato qty, reserves/deducts stock
        approved = self.post(f'/order-amendments/{req.json["uid"]}/decision', {
            'decision': 'accepted', 'revision': 0,
        }, user='vendor')
        self.assertEqual(approved.status_code, 200, approved.json)
        self.assertEqual(approved.json['status'], 'applied')
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'tomato')]['stock_quantity'], 7)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'onion')]['stock_quantity'], 3)
        batch_orders = [v for (c, _), v in self.store.data.items() if c == storage.CUSTOMER_ORDERS and v.get('batch_id') == approved.json['batch_id']]
        self.assertEqual(len(batch_orders), 2)
        self.assertEqual(round(sum(o['total_price'] for o in batch_orders), 2), 180.0)

        # Delivered orders reject customer amendment requests
        for (c, k), v in list(self.store.data.items()):
            if c == storage.CUSTOMER_ORDERS and v.get('batch_id') == approved.json['batch_id']:
                v['status'] = 'delivered'
        delivered_req = self.post(f'/orders/{order_id}/amendment-requests', {
            'revision': 1, 'kind': 'customer_quantity_request', 'reason': 'Too late',
            'lines': [{'item_id': 'tomato', 'quantity': 4, 'quantity_unit': 'piece', 'restock_removed': False}],
        }, user='customer', key='cust-delivered')
        self.assertEqual(delivered_req.status_code, 409)

    def test_c3_and_v2_remaining_due_razorpay_checkout_and_vendor_reconcile(self):
        self.place('razorpay', paid=True, quantity=2)  # total = 24.70, funded = 24.70
        row_id = self.anchor
        # Simulate an applied cash/online order that now has a ₹15.30 remaining due balance
        self.store.data[(storage.CUSTOMER_ORDERS, row_id)].update({
            'total_price': 40.0,
            'partial_amount_paid': 24.7,
            'due_amount': 15.3,
            'payment_status': 'partially_paid',
            'payment_intent_id': None,
        })
        self.provider.order.create.return_value = {'id': 'order_rem_123'}
        create_res = self.client.post('/razorpayApi/orders', json={
            'purpose': 'order',
            'reference_id': row_id,
            'amount': 15.30,
        }, headers={'Authorization': 'Bearer customer'})
        self.assertEqual(create_res.status_code, 201, create_res.json)
        self.assertEqual(create_res.json['amount'], 1530)

        # Vendor checks online payment before capture -> pending, does NOT falsely mark paid
        self.provider.order.payments.return_value = {'items': []}
        intent_id = create_res.json['backend_order_id']
        pending_res = self.client.post(f'/razorpayApi/intents/{intent_id}/reconcile', json={}, headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(pending_res.status_code, 200, pending_res.json)
        self.assertEqual(pending_res.json['status'], 'pending')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, row_id)]['payment_status'], 'partially_paid')

        # Once Razorpay captures ₹15.30, vendor reconcile settles cleanly to paid / due_amount 0
        self.provider.order.payments.return_value = {'items': [{
            'id': 'pay_rem_456', 'order_id': create_res.json['razorpay_order_id'], 'status': 'captured',
            'captured': True, 'currency': 'INR', 'amount': 1530,
        }]}
        paid_res = self.client.post(f'/razorpayApi/intents/{intent_id}/reconcile', json={}, headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(paid_res.status_code, 200, paid_res.json)
        self.assertEqual(paid_res.json['status'], 'paid')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, row_id)]['payment_status'], 'paid')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, row_id)]['due_amount'], 0)

    def test_unified_qty_and_price_amendment_and_khata_order_recording(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 225.0, 'stock_quantity': 5000, 'name': 'Apple',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g'})
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']

        # Unified amendment changing BOTH quantity (200g -> 300g) and rate (225 -> 240/kg) -> ₹72.00
        prop = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 0,
            'reason': 'Combined weight and rate update',
            'lines': [{
                'item_id': 'apple',
                'quantity': 300,
                'quantity_unit': 'g',
                'restock_removed': False,
                'unit_price': 240.0,
            }],
        }, user='vendor', key='unified-1')
        self.assertEqual(prop.status_code, 201, prop.json)
        self.assertEqual(prop.json['old_total'], 45.0)
        self.assertEqual(prop.json['new_total'], 72.0)
        self.assertEqual(prop.json['lines'][0]['original_unit_price'], 225.0)
        self.assertEqual(prop.json['lines'][0]['item_selling_price'], 240.0)

        # Single customer approval applies both qty and rate
        dec = self.post(f'/order-amendments/{prop.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(dec.status_code, 200, dec.json)
        row = self.store.data[(storage.CUSTOMER_ORDERS, order_id)]
        self.assertEqual(row['quantity'], 300)
        self.assertEqual(row['item_selling_price'], 240.0)
        self.assertEqual(row['total_price'], 72.0)

        # Vendor records unpaid balance on Khata (credit transaction, NOT cash receipt)
        k1 = self.post(f'/vendors/orders/{order_id}/payment/khata', user='vendor')
        self.assertEqual(k1.status_code, 200, k1.json)
        self.assertFalse(k1.json['already_on_khata'])
        self.assertEqual(k1.json['amount'], 72.0)
        self.assertEqual(k1.json['new_balance'], 72.0)
        row_after = self.store.data[(storage.CUSTOMER_ORDERS, order_id)]
        self.assertEqual(row_after['payment_method'], 'khata')
        self.assertEqual(row_after['payment_status'], 'pending')
        self.assertNotIn('receipt_number', row_after)

        # Duplicate Khata call is idempotent and does not double-credit
        k2 = self.post(f'/vendors/orders/{order_id}/payment/khata', user='vendor')
        self.assertEqual(k2.status_code, 200, k2.json)
        self.assertTrue(k2.json['already_on_khata'])
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, k1.json['ledger_id'])]['balance'], 72.0)

    def test_optional_blank_reason_customer_request_and_khata_cross_shop_isolation(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 225.0, 'stock_quantity': 5000, 'name': 'Apple',
            'selling_unit': 'kg', 'pricing_quantity': 1000, 'stock_unit': 'g',
        }
        # Self-test order (vendor == customer) and normal customer order
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 200, 'quantity_unit': 'g'}, user='vendor')
        self.assertEqual(res.status_code, 201)
        self_order_id = res.json['order_id']

        # Customer (vendor in self-test) submits quantity change WITHOUT a reason (blank/omitted)
        req = self.post(f'/orders/{self_order_id}/amendment-requests', {
            'revision': 0,
            'kind': 'customer_quantity_request',
            'reason': '',
            'lines': [{'item_id': 'apple', 'quantity': 300, 'quantity_unit': 'g', 'restock_removed': False}],
        }, user='vendor', key='blank-reason-1')
        self.assertEqual(req.status_code, 201, req.json)
        self.assertEqual(req.json['reason'], '')

        # Vendor approves -> total becomes 67.50
        dec = self.post(f'/order-amendments/{req.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='vendor')
        self.assertEqual(dec.status_code, 200, dec.json)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, self_order_id)]['total_price'], 67.5)

        # Vendor records Khata on own shop's self-test order (does not fail with 'different shop owner')
        k_self = self.post(f'/vendors/orders/{self_order_id}/payment/khata', user='vendor')
        self.assertEqual(k_self.status_code, 200, k_self.json)
        self.assertEqual(k_self.json['amount'], 67.5)

        # Another vendor CANNOT record Khata on this shop's order (403 Not your order)
        self.store.data[(storage.USERS, 'other_vendor')] = {'role': 'vendor', 'username': 'other'}
        k_cross = self.post(f'/vendors/orders/{self_order_id}/payment/khata', user='other_vendor')
        self.assertEqual(k_cross.status_code, 403)

    def test_khata_then_cash_settlement_reconciliation_and_idempotency(self):
        # 1. Place cash order for 50.00, confirm, then amend to 100.00 (50.00 additional due).
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 50.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']
        # Confirm initial 50.00 cash
        c0 = self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor')
        self.assertEqual(c0.status_code, 200)
        # Amend to 2 pieces (100.00 total -> 50.00 additional due)
        prop = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 0,
            'lines': [{'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece'}],
        }, user='vendor', key='khata-cash-seq-1')
        self.assertEqual(prop.status_code, 201)
        dec = self.post(f'/order-amendments/{prop.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(dec.status_code, 200)
        # Vendor records 50.00 difference on Khata
        k1 = self.post(f'/vendors/orders/{order_id}/payment/khata', user='vendor')
        self.assertEqual(k1.status_code, 200, k1.json)
        self.assertEqual(k1.json['amount'], 50.0)
        self.assertEqual(k1.json['new_balance'], 50.0)
        ledger_id = k1.json['ledger_id']
        # Vendor then settles that 50.00 Khata balance in Cash
        c1 = self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor')
        self.assertEqual(c1.status_code, 200, c1.json)
        self.assertIsNotNone(c1.json['receipt_number'])
        # Ledger balance is now 0.0, order is paid with due 0.0
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 0.0)
        order_row = self.store.data[(storage.CUSTOMER_ORDERS, order_id)]
        self.assertEqual(order_row['payment_status'], 'paid')
        self.assertEqual(order_row['due_amount'], 0)
        self.assertEqual(order_row['partial_amount_paid'], 100.0)
        # Exactly 1 credit (50.0) and 1 debit (50.0, cash) exist
        txns = [v for (c, _), v in self.store.data.items() if c == storage.KHATA_TRANSACTIONS and v.get('ledger_id') == ledger_id]
        self.assertEqual(len([t for t in txns if t['type'] == 'credit']), 1)
        self.assertEqual(len([t for t in txns if t['type'] == 'debit' and t.get('payment_method') == 'cash']), 1)
        # Retry cash confirmation -> idempotent, no duplicate debit
        c2 = self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor')
        self.assertEqual(c2.status_code, 200)
        txns_after = [v for (c, _), v in self.store.data.items() if c == storage.KHATA_TRANSACTIONS and v.get('ledger_id') == ledger_id]
        self.assertEqual(len(txns_after), len(txns))

    def test_khata_order_due_and_khata_settlement_without_cash_prompt(self):
        from routes import khata as khata_routes
        self.app.register_blueprint(khata_routes.khata_bp)
        for name, value in (('doc', self.store.doc), ('col', self.store.col), ('db', lambda: self.store)):
            current = patch.object(khata_routes, name, value)
            current.start()
            self.addCleanup(current.stop)
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 60.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']

        # Recording on Khata shows due amount on order and ledger without marking paid or issuing cash receipt
        k1 = self.post(f'/vendors/orders/{order_id}/payment/khata', user='vendor')
        self.assertEqual(k1.status_code, 200, k1.json)
        self.assertEqual(k1.json['amount'], 60.0)
        self.assertEqual(k1.json['new_balance'], 60.0)
        ledger_id = k1.json['ledger_id']
        order_row = self.store.data[(storage.CUSTOMER_ORDERS, order_id)]
        self.assertEqual(order_row['payment_method'], 'khata')
        self.assertEqual(order_row['payment_status'], 'pending')
        self.assertEqual(order_row['due_amount'], 60.0)
        self.assertNotIn('receipt_number', order_row)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 60.0)

        # Later settlement via Khata Settlements reduces balance to 0.0 and is idempotent
        s1 = self.post('/khata/transactions', {
            'ledger_id': ledger_id,
            'type': 'debit',
            'amount': 60.0,
            'description': 'Khata settlement',
            'payment_method': 'cash',
        }, user='vendor', key='khata-settle-1')
        self.assertEqual(s1.status_code, 201, s1.json)
        self.assertEqual(s1.json['new_balance'], 0.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 0.0)
        s2 = self.post('/khata/transactions', {
            'ledger_id': ledger_id,
            'type': 'debit',
            'amount': 60.0,
            'description': 'Khata settlement',
            'payment_method': 'cash',
        }, user='vendor', key='khata-settle-1')
        self.assertEqual(s2.status_code, 200, s2.json)
        txns = [v for (c, _), v in self.store.data.items() if c == storage.KHATA_TRANSACTIONS and v.get('ledger_id') == ledger_id]
        self.assertEqual(len([t for t in txns if t['type'] == 'credit']), 1)
        self.assertEqual(len([t for t in txns if t['type'] == 'debit']), 1)

        # Existing cash payment flow remains unchanged
        res_cash = self.post('/orders', {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
        self.assertEqual(res_cash.status_code, 201)
        cash_order_id = res_cash.json['order_id']
        c_cash = self.post(f'/vendors/orders/{cash_order_id}/payment/confirm', user='vendor')
        self.assertEqual(c_cash.status_code, 200, c_cash.json)
        self.assertIsNotNone(c_cash.json['receipt_number'])
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, cash_order_id)]['payment_status'], 'paid')

    def test_khata_consistency_repair_voided_and_concurrent_batch(self):
        from routes import khata as khata_routes
        self.app.register_blueprint(khata_routes.khata_bp)
        for name, value in (('doc', self.store.doc), ('col', self.store.col), ('db', lambda: self.store)):
            current = patch.object(khata_routes, name, value)
            current.start()
            self.addCleanup(current.stop)

        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 40.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        self.store.data[(storage.SHOP_ITEMS, 'banana')] = {
            'vendor_id': 'vendor', 'price': 25.0, 'stock_quantity': 100, 'name': 'Banana',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }

        # 1. Batch with 2 lines: concurrent record_khata_order_payment creates exactly 1 credit & 65.0 balance
        b_res = self.post('/orders/batch', {
            'items': [
                {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'},
                {'item_id': 'banana', 'quantity': 1, 'quantity_unit': 'piece'},
            ],
            'payment_method': 'cash',
        }, user='customer', key='batch-khata-conc-1')
        self.assertEqual(b_res.status_code, 201, b_res.json)
        oid1, oid2 = b_res.json['order_ids']

        def call_khata(target_oid):
            with self.app.test_client() as c:
                return c.post(
                    f'/vendors/orders/{target_oid}/payment/khata',
                    json={},
                    headers={'Authorization': 'Bearer vendor'},
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            res_list = list(pool.map(call_khata, [oid1, oid2]))
        self.assertEqual([r.status_code for r in res_list], [200, 200])
        ledger_id = res_list[0].json['ledger_id']
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 65.0)
        txns = [v for (c, _), v in self.store.data.items() if c == storage.KHATA_TRANSACTIONS and v.get('ledger_id') == ledger_id]
        self.assertEqual(len([t for t in txns if t['type'] == 'credit' and t.get('status') == 'confirmed']), 1)

        # 2. Mixed/overlapping batch: simulate oid2 reverted to cash (no credit allocation) while oid1 stays on Khata
        # Remove oid2 from the credit's order_allocations and set oid2 back to cash pending
        for (c, k), v in list(self.store.data.items()):
            if c == storage.KHATA_TRANSACTIONS and v.get('ledger_id') == ledger_id and v.get('type') == 'credit':
                v['order_ids'] = [oid1]
                v['order_allocations'] = {oid1: 40.0}
                v['amount'] = 40.0
        self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'] = 40.0
        self.store.data[(storage.CUSTOMER_ORDERS, oid2)].update({
            'payment_method': 'cash', 'khata_ledger_id': None, 'khata_credited_paise': 0,
        })
        k_mix = self.post(f'/vendors/orders/{oid2}/payment/khata', user='vendor')
        self.assertEqual(k_mix.status_code, 200, k_mix.json)
        self.assertFalse(k_mix.json['already_on_khata'])
        self.assertEqual(k_mix.json['amount'], 25.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 65.0)

        # 3. Order marked Khata in order doc, but missing ledger credit -> creates missing credit (not already_on_khata)
        r3 = self.post('/orders', {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
        self.assertEqual(r3.status_code, 201)
        oid3 = r3.json['order_id']
        self.store.data[(storage.CUSTOMER_ORDERS, oid3)].update({
            'payment_method': 'khata', 'khata_ledger_id': ledger_id, 'due_amount': 40.0,
        })
        k_missing = self.post(f'/vendors/orders/{oid3}/payment/khata', user='vendor')
        self.assertEqual(k_missing.status_code, 200, k_missing.json)
        self.assertFalse(k_missing.json['already_on_khata'])
        self.assertEqual(k_missing.json['amount'], 40.0)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 105.0)

        # 4. Existing ledger credit with stale order fields -> repairs order fields without adding duplicate credit
        self.store.data[(storage.CUSTOMER_ORDERS, oid3)].update({
            'payment_method': 'cash', 'khata_ledger_id': None, 'khata_credited_paise': 0, 'due_amount': 0,
        })
        k_repair = self.post(f'/vendors/orders/{oid3}/payment/khata', user='vendor')
        self.assertEqual(k_repair.status_code, 200, k_repair.json)
        self.assertTrue(k_repair.json['repaired_order_fields'])
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 105.0)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, oid3)]['payment_method'], 'khata')
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, oid3)]['due_amount'], 40.0)

        # 5. Voided transaction -> re-recording Khata creates a new confirmed credit without colliding
        oid3_txn_id = k_missing.json['transaction_id']
        self.store.data[(storage.KHATA_TRANSACTIONS, oid3_txn_id)]['status'] = 'voided'
        self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'] = 65.0
        k_re = self.post(f'/vendors/orders/{oid3}/payment/khata', user='vendor')
        self.assertEqual(k_re.status_code, 200, k_re.json)
        self.assertFalse(k_re.json['already_on_khata'])
        self.assertNotEqual(k_re.json['transaction_id'], oid3_txn_id)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], 105.0)

        # Ledger transactions endpoint returns all active credits
        tx_resp = self.client.get(f'/khata/ledgers/{ledger_id}/transactions', headers={'Authorization': 'Bearer vendor'})
        self.assertEqual(tx_resp.status_code, 200)
        confirmed_credits = [t for t in tx_resp.json if t['type'] == 'credit' and t['status'] == 'confirmed']
        self.assertEqual(sum(t['amount'] for t in confirmed_credits), 105.0)

    def test_delivered_order_rejects_item_changes_but_allows_payment_settlement(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 40.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        res = self.post('/orders', {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece', 'payment_method': 'khata', 'auto_open_ledger': True}, user='customer')
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']
        # Vendor accepts Khata order request (transitions to confirmed), then packs & delivers
        self.assertEqual(self.post(f"/vendors/khata/order-requests/{res.json['khata_request_id']}/decision", {'decision': 'accepted'}, user='vendor').status_code, 200)
        self.assertEqual(self.client.put(f'/vendors/orders/{order_id}/status', json={'status': 'packed'}, headers={'Authorization': 'Bearer vendor'}).status_code, 200)
        self.assertEqual(self.client.put(f'/vendors/orders/{order_id}/status', json={'status': 'delivered'}, headers={'Authorization': 'Bearer vendor'}).status_code, 200)
        # Both vendor proposal and customer request are rejected with 409
        p = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 0, 'lines': [{'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece'}],
        }, user='vendor', key='deliv-v-1')
        self.assertEqual(p.status_code, 409)
        c = self.post(f'/orders/{order_id}/amendment-requests', {
            'revision': 0, 'kind': 'customer_quantity_request', 'lines': [{'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece'}],
        }, user='customer', key='deliv-c-1')
        self.assertEqual(c.status_code, 409)
        # Post-delivery cash settlement still works
        pay = self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor')
        self.assertEqual(pay.status_code, 200)
        self.assertEqual(self.store.data[(storage.CUSTOMER_ORDERS, order_id)]['payment_status'], 'paid')

    def test_excess_credit_request_workflow_isolation_and_idempotency(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 50.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }
        self.store.data[(storage.USERS, 'other_customer')] = {'role': 'customer', 'username': 'other_cust'}
        self.store.data[(storage.USERS, 'other_vendor')] = {'role': 'vendor', 'username': 'other_vend'}

        res = self.post('/orders', {'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
        self.assertEqual(res.status_code, 201)
        order_id = res.json['order_id']
        self.assertEqual(self.post(f'/vendors/orders/{order_id}/payment/confirm', user='vendor').status_code, 200)
        # Reduce order from 100.00 -> 50.00 creating 50.00 cash overpayment/manual refund due
        prop = self.post(f'/vendors/orders/{order_id}/amendments', {
            'revision': 0, 'lines': [{'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
        }, user='vendor', key='ecr-prop-1')
        self.assertEqual(prop.status_code, 201)
        self.assertEqual(self.post(f'/order-amendments/{prop.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer').status_code, 200)

        # Cross-shop / other user cannot list or create excess credit request
        self.assertEqual(self.client.get(f'/orders/{order_id}/excess-credit-requests', headers={'Authorization': 'Bearer other_customer'}).status_code, 403)
        self.assertEqual(self.post(f'/orders/{order_id}/excess-credit-requests', {'reason': 'refund'}, user='other_customer', key='ecr-c-bad').status_code, 403)

        # Customer creates excess credit request
        ecr = self.post(f'/orders/{order_id}/excess-credit-requests', {'reason': 'Please settle excess'}, user='customer', key='ecr-c-1')
        self.assertEqual(ecr.status_code, 201, ecr.json)
        req_id = ecr.json['uid']
        self.assertEqual(ecr.json['amount'], 50.0)
        self.assertEqual(ecr.json['status'], 'pending')

        # Duplicate submission with same key is idempotent
        ecr_dup = self.post(f'/orders/{order_id}/excess-credit-requests', {'reason': 'Please settle excess'}, user='customer', key='ecr-c-1')
        self.assertEqual(ecr_dup.status_code, 200)
        self.assertEqual(ecr_dup.json['uid'], req_id)

        # Other vendor cannot decide
        self.assertEqual(self.post(f'/excess-credit-requests/{req_id}/decision', {'decision': 'accepted'}, user='other_vendor').status_code, 403)

        # Vendor rejects first -> status rejected, no money movement
        rej = self.post(f'/excess-credit-requests/{req_id}/decision', {'decision': 'rejected', 'reason': 'Will adjust next bill'}, user='vendor')
        self.assertEqual(rej.status_code, 200, rej.json)
        self.assertEqual(rej.json['status'], 'rejected')

        # Customer submits new request and vendor accepts
        ecr2 = self.post(f'/orders/{order_id}/excess-credit-requests', {'reason': 'Adjust now'}, user='customer', key='ecr-c-2')
        self.assertEqual(ecr2.status_code, 201, ecr2.json)
        req2_id = ecr2.json['uid']
        # Vendor accepts -> repayment_pending (not completed until paid & confirmed)
        acc = self.post(f'/excess-credit-requests/{req2_id}/decision', {'decision': 'accepted', 'reason': 'Will repay at counter'}, user='vendor')
        self.assertEqual(acc.status_code, 200, acc.json)
        self.assertEqual(acc.json['status'], 'accepted')
        self.assertEqual(acc.json['repayment_status'], 'repayment_pending')

        # Repeated accept is idempotent; reject after accept fails 409
        acc2 = self.post(f'/excess-credit-requests/{req2_id}/decision', {'decision': 'accepted'}, user='vendor')
        self.assertEqual(acc2.status_code, 200)
        self.assertEqual(self.post(f'/excess-credit-requests/{req2_id}/decision', {'decision': 'rejected'}, user='vendor').status_code, 409)

        # Vendor records repayment, customer confirms -> eligible excess becomes 0 and only 1 canonical record exists
        rec = self.post(f'/order-amendments/{prop.json["uid"]}/cash-refund', {'reference': 'Counter cash 50'}, user='vendor')
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.json['cash_refund_status'], 'awaiting_customer_confirmation')
        ack = self.post(f'/order-amendments/{prop.json["uid"]}/cash-refund/acknowledge', {'decision': 'accepted'}, user='customer')
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json['cash_refund_status'], 'completed')

        listed = self.client.get(f'/orders/{order_id}/excess-credit-requests', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json['eligible_excess_amount'], 0.0)
        self.assertEqual(len(listed.json['requests']), 1)
        self.assertEqual(listed.json['canonical_repayment']['status'], 'accepted')
        self.assertEqual(listed.json['canonical_repayment']['repayment_status'], 'completed')

    def test_customer_add_items_and_khata_owner_isolation_matrix(self):
        self.ledger(balance=0)
        self.store.data[(storage.USERS, 'other_customer')] = {'role': 'customer', 'full_name': 'Other'}
        self.store.data[(storage.USERS, 'other_vendor')] = {'role': 'vendor', 'shop_name': 'Other Shop'}
        self.store.data[(storage.KHATA_LEDGERS, 'other_ledger')] = {
            'vendor_id': 'other_vendor', 'customer_id': 'customer', 'balance': 0.0, 'status': 'active',
        }
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 20.0, 'stock_quantity': 5, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece', 'is_available': True,
        }

        # 1. Pending Khata order request cannot be amended before vendor approves
        kh_res = self.post('/orders', {'item_id': 'rice', 'quantity': 1, 'payment_method': 'khata'}, user='customer')
        self.assertEqual(kh_res.status_code, 201)
        kh_oid = kh_res.json['order_id']
        pending_req = self.post(f'/orders/{kh_oid}/amendment-requests', {
            'revision': 0,
            'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
        }, user='customer', key='pend-kh-add-1')
        self.assertEqual(pending_req.status_code, 409)

        # 2. Vendor accepts Khata order -> customer can now request additional items
        self.assertEqual(
            self.post(f"/vendors/khata/order-requests/{kh_res.json['khata_request_id']}/decision", {'decision': 'accepted'}, user='vendor').status_code,
            200,
        )
        # Other customer and other vendor are rejected (403)
        self.assertEqual(self.post(f'/orders/{kh_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
        }, user='other_customer', key='other-cust-1').status_code, 403)
        self.assertEqual(self.post(f'/vendors/orders/{kh_oid}/amendments', {
            'revision': 0, 'lines': [{'item_id': 'rice', 'quantity': 2}],
        }, user='other_vendor', key='other-vend-1').status_code, 403)

        # Insufficient stock rejected safely (409)
        self.assertEqual(self.post(f'/orders/{kh_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 99, 'quantity_unit': 'piece'}],
        }, user='customer', key='low-stk-1').status_code, 409)

        # Valid additional-item request + idempotent retry + vendor accept
        add_req = self.post(f'/orders/{kh_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece'}],
        }, user='customer', key='valid-kh-add-1')
        self.assertEqual(add_req.status_code, 201, add_req.json)
        add_dup = self.post(f'/orders/{kh_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece'}],
        }, user='customer', key='valid-kh-add-1')
        self.assertEqual(add_dup.status_code, 200)
        self.assertEqual(add_dup.json['uid'], add_req.json['uid'])
        dec = self.post(f"/order-amendments/{add_req.json['uid']}/decision", {'decision': 'accepted', 'revision': 0}, user='vendor')
        self.assertEqual(dec.status_code, 200, dec.json)
        self.assertEqual(self.store.data[(storage.KHATA_LEDGERS, 'legacy')]['balance'], 52.35)
        self.assertEqual(self.store.data[(storage.SHOP_ITEMS, 'apple')]['stock_quantity'], 3)

        # 3. Cross-shop ledger access on order is rejected (409)
        cs_res = self.post('/orders', {'item_id': 'rice', 'quantity': 1, 'payment_method': 'khata'}, user='customer')
        self.assertEqual(cs_res.status_code, 201)
        cs_oid = cs_res.json['order_id']
        self.assertEqual(
            self.post(f"/vendors/khata/order-requests/{cs_res.json['khata_request_id']}/decision", {'decision': 'accepted'}, user='vendor').status_code,
            200,
        )
        self.store.data[(storage.CUSTOMER_ORDERS, cs_oid)]['khata_ledger_id'] = 'other_ledger'
        self.assertEqual(self.post(f'/orders/{cs_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
        }, user='customer', key='cross-shop-1').status_code, 409)

        # 4. Legacy order schema using shop_id instead of vendor_id works for distinct parties & rejects self-Khata (404)
        leg_res = self.post('/orders', {'item_id': 'rice', 'quantity': 1, 'payment_method': 'cash'}, user='customer')
        self.assertEqual(leg_res.status_code, 201)
        leg_oid = leg_res.json['order_id']
        self.store.data[(storage.CUSTOMER_ORDERS, leg_oid)].pop('vendor_id', None)
        self.store.data[(storage.CUSTOMER_ORDERS, leg_oid)]['shop_id'] = 'vendor'
        ctx_leg = self.client.get(f'/orders/{leg_oid}/amendment-context', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(ctx_leg.status_code, 200, ctx_leg.json)
        self.assertEqual(ctx_leg.json['vendor_id'], 'vendor')
        leg_req = self.post(f'/orders/{leg_oid}/amendment-requests', {
            'revision': 0, 'kind': 'customer_add_items_request',
            'lines': [{'item_id': 'rice', 'quantity': 1}, {'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
        }, user='customer', key='legacy-shop-1')
        self.assertEqual(leg_req.status_code, 201, leg_req.json)
        leg_hist = self.client.get(f'/orders/{leg_oid}/amendments', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(leg_hist.status_code, 200, leg_hist.json)
        self.assertEqual(len(leg_hist.json), 1)

    def test_self_khata_order_amendment_rejected_404(self):
        self.store.data[(storage.CUSTOMER_ORDERS, 'self_khata_ord')] = {
            'customer_id': 'vendor', 'vendor_id': 'vendor', 'item_id': 'rice', 'quantity': 1,
            'total_price': 12.35, 'payment_method': 'khata', 'status': 'confirmed', 'pricing_revision': 0,
        }
        resp = self.post('/orders/self_khata_ord/amendment-requests', {
            'revision': 0, 'kind': 'customer_quantity_request',
            'lines': [{'item_id': 'rice', 'quantity': 2}],
        }, user='vendor', key='self-kh-404-1')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json['detail'], 'A customer ledger requires a different shop owner')

    def test_price_amendment_reconciliation_100_to_85_and_115_cash_and_khata(self):
        # Set up a 100.00 item for exact 100 -> 85 and 100 -> 115 scenarios
        self.store.data[(storage.SHOP_ITEMS, 'pack')] = {
            'vendor_id': 'vendor', 'name': 'Pack', 'price': 100.0, 'stock_quantity': 50,
            'is_available': True, 'selling_unit': 'pack', 'stock_unit': 'pack', 'pricing_quantity': 1,
        }

        def place_100(method, paid=False):
            res = self.post('/orders', {'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'payment_method': method}, user='customer')
            self.assertEqual(res.status_code, 201, res.json)
            oid = res.json['order_id']
            if method == 'khata':
                k_req = res.json['khata_request_id']
                self.assertEqual(
                    self.post(f'/vendors/khata/order-requests/{k_req}/decision', {'decision': 'accepted'}, user='vendor').status_code,
                    200,
                )
            if method == 'cash' and paid:
                self.assertEqual(self.post(f'/vendors/orders/{oid}/payment/confirm', {'method': 'cash'}, user='vendor').status_code, 200)
            return oid

        # 1. 100 -> 85, unpaid cash: final payable becomes 85, no fictitious refund
        oid1 = place_100('cash', paid=False)
        p1 = self.post(f'/vendors/orders/{oid1}/amendments', {
            'revision': 0, 'reason': 'Discounted price',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 85.0}],
        }, user='vendor', key='rec-100-85-unpaid')
        self.assertEqual(p1.status_code, 201, p1.json)
        d1 = self.post(f"/order-amendments/{p1.json['uid']}/decision", {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(d1.status_code, 200, d1.json)
        self.assertEqual(d1.json['cash_refund_amount'], 0)
        self.assertEqual(d1.json['cash_refund_status'], 'none')
        self.assertEqual(d1.json['amount_due'], 85.0)
        row1 = self.store.data[(storage.CUSTOMER_ORDERS, oid1)]
        self.assertEqual(row1['total_price'], 85.0)
        self.assertEqual(row1['due_amount'], 85.0)
        self.assertEqual(row1['partial_amount_paid'], 0)

        # 2. 100 -> 85, paid cash: 15 excess tracked -> vendor records -> customer confirms
        oid2 = place_100('cash', paid=True)
        p2 = self.post(f'/vendors/orders/{oid2}/amendments', {
            'revision': 0, 'reason': 'Price drop',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 85.0}],
        }, user='vendor', key='rec-100-85-paid')
        self.assertEqual(p2.status_code, 201, p2.json)
        d2 = self.post(f"/order-amendments/{p2.json['uid']}/decision", {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(d2.status_code, 200, d2.json)
        self.assertEqual(d2.json['cash_refund_amount'], 15.0)
        self.assertEqual(d2.json['cash_refund_status'], 'pending')
        rec2 = self.post(f"/order-amendments/{p2.json['uid']}/cash-refund", {'reference': 'Cash returned 15'}, user='vendor')
        self.assertEqual(rec2.json['cash_refund_status'], 'awaiting_customer_confirmation')
        ack2 = self.post(f"/order-amendments/{p2.json['uid']}/cash-refund/acknowledge", {'decision': 'accepted'}, user='customer')
        self.assertEqual(ack2.json['cash_refund_status'], 'completed')

        # 3. 100 -> 85, Khata (unsettled): Khata ledger balance reduced by 15 via debit entry
        self.store.data[(storage.KHATA_LEDGERS, 'ledger_100')] = {
            'vendor_id': 'vendor', 'customer_id': 'customer', 'status': 'active', 'balance': 0.0, 'credit_limit': 1000.0,
        }
        oid3 = place_100('khata')
        ledger_id = self.store.data[(storage.CUSTOMER_ORDERS, oid3)]['khata_ledger_id']
        bal_before = self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance']
        p3 = self.post(f'/vendors/orders/{oid3}/amendments', {
            'revision': 0, 'reason': 'Khata reduction',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 85.0}],
        }, user='vendor', key='rec-100-85-khata')
        d3 = self.post(f"/order-amendments/{p3.json['uid']}/decision", {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(d3.status_code, 200, d3.json)
        self.assertAlmostEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], round(bal_before - 15.0, 2))
        self.assertEqual(d3.json['cash_refund_status'], 'none')

        # 4. 100 -> 115, Khata: rejected leaves balance untouched; accepted adds 15 credit entry
        p4_rej = self.post(f'/vendors/orders/{oid3}/amendments', {
            'revision': 1, 'reason': 'Higher price test',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 115.0}],
        }, user='vendor', key='rec-100-115-khata-rej')
        self.assertEqual(self.post(f"/order-amendments/{p4_rej.json['uid']}/decision", {'decision': 'rejected', 'revision': 1}, user='customer').status_code, 200)
        self.assertAlmostEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], round(bal_before - 15.0, 2))

        p4_acc = self.post(f'/vendors/orders/{oid3}/amendments', {
            'revision': 1, 'reason': 'Higher price accepted',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 115.0}],
        }, user='vendor', key='rec-100-115-khata-acc')
        d4 = self.post(f"/order-amendments/{p4_acc.json['uid']}/decision", {'decision': 'accepted', 'revision': 1}, user='customer')
        self.assertEqual(d4.status_code, 200, d4.json)
        self.assertAlmostEqual(self.store.data[(storage.KHATA_LEDGERS, ledger_id)]['balance'], round(bal_before + 15.0, 2))

        # 5. 100 -> 115, paid cash: 15 additional due
        oid5 = place_100('cash', paid=True)
        p5 = self.post(f'/vendors/orders/{oid5}/amendments', {
            'revision': 0, 'reason': 'Extra 15',
            'lines': [{'item_id': 'pack', 'quantity': 1, 'quantity_unit': 'pack', 'unit_price': 115.0}],
        }, user='vendor', key='rec-100-115-cash')
        d5 = self.post(f"/order-amendments/{p5.json['uid']}/decision", {'decision': 'accepted', 'revision': 0}, user='customer')
        self.assertEqual(d5.status_code, 200, d5.json)
        self.assertEqual(d5.json['amount_due'], 15.0)
        row5 = self.store.data[(storage.CUSTOMER_ORDERS, oid5)]
        self.assertEqual(row5['total_price'], 115.0)
        self.assertEqual(row5['partial_amount_paid'], 100.0)
        self.assertEqual(row5['due_amount'], 15.0)
        self.assertEqual(row5['payment_status'], 'partially_paid')

    def test_order_status_authorization_blocks_customer_and_unrelated_vendor(self):
        self.place('cash')
        oid = self.anchor
        # Customer cannot update order status
        self.assertEqual(
            self.client.put(f'/vendors/orders/{oid}/status', json={'status': 'confirmed'}, headers={'Authorization': 'Bearer customer'}).status_code,
            403,
        )
        # Unrelated vendor cannot update order status
        self.assertEqual(
            self.client.put(f'/vendors/orders/{oid}/status', json={'status': 'confirmed'}, headers={'Authorization': 'Bearer other_vendor'}).status_code,
            403,
        )
        # Owning vendor can update order status
        self.assertEqual(
            self.client.put(f'/vendors/orders/{oid}/status', json={'status': 'confirmed'}, headers={'Authorization': 'Bearer vendor'}).status_code,
            200,
        )
        # Customer & unrelated vendor cannot use status-correction
        self.assertEqual(
            self.post(f'/vendors/orders/{oid}/status-correction', {'status': 'pending', 'reason': 'test correction'}, user='customer').status_code,
            403,
        )
        self.assertEqual(
            self.post(f'/vendors/orders/{oid}/status-correction', {'status': 'pending', 'reason': 'test correction'}, user='other_vendor').status_code,
            403,
        )

    def test_unified_repayment_paths_b_c_and_rejected_then_paid(self):
        self.store.data[(storage.SHOP_ITEMS, 'apple')] = {
            'vendor_id': 'vendor', 'price': 50.0, 'stock_quantity': 100, 'name': 'Apple',
            'selling_unit': 'piece', 'pricing_quantity': 1, 'stock_unit': 'piece',
        }

        def setup_overpaid_order(tag):
            res = self.post('/orders', {'item_id': 'apple', 'quantity': 2, 'quantity_unit': 'piece', 'payment_method': 'cash'}, user='customer')
            self.assertEqual(res.status_code, 201)
            oid = res.json['order_id']
            self.assertEqual(self.post(f'/vendors/orders/{oid}/payment/confirm', user='vendor').status_code, 200)
            prop = self.post(f'/vendors/orders/{oid}/amendments', {
                'revision': 0, 'lines': [{'item_id': 'apple', 'quantity': 1, 'quantity_unit': 'piece'}],
            }, user='vendor', key=f'u-prop-{tag}')
            self.assertEqual(prop.status_code, 201)
            self.assertEqual(self.post(f'/order-amendments/{prop.json["uid"]}/decision', {'decision': 'accepted', 'revision': 0}, user='customer').status_code, 200)
            return oid, prop.json['uid']

        # Path B: Vendor initiates repayment without any customer request
        oid_b, amend_b = setup_overpaid_order('b')
        rec_b = self.post(f'/order-amendments/{amend_b}/cash-refund', {'reference': 'Cash B-1', 'payment_method': 'cash'}, user='vendor')
        self.assertEqual(rec_b.status_code, 200)
        listed_b = self.client.get(f'/orders/{oid_b}/excess-credit-requests', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(len(listed_b.json['requests']), 1)
        self.assertEqual(listed_b.json['canonical_repayment']['repayment_status'], 'awaiting_customer_confirmation')
        self.assertEqual(listed_b.json['canonical_repayment']['initiated_by'], 'vendor')
        ack_b = self.post(f'/order-amendments/{amend_b}/cash-refund/acknowledge', {'decision': 'accepted'}, user='customer')
        self.assertEqual(ack_b.status_code, 200)
        listed_b2 = self.client.get(f'/orders/{oid_b}/excess-credit-requests', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(listed_b2.json['canonical_repayment']['repayment_status'], 'completed')
        self.assertEqual(listed_b2.json['eligible_excess_amount'], 0.0)

        # Path C: Customer requests -> Vendor accepts and pays immediately
        oid_c, amend_c = setup_overpaid_order('c')
        ecr_c = self.post(f'/orders/{oid_c}/excess-credit-requests', {'reason': 'Refund via UPI'}, user='customer', key='ecr-path-c')
        self.assertEqual(ecr_c.status_code, 201)
        dec_c = self.post(f'/excess-credit-requests/{ecr_c.json["uid"]}/decision', {
            'decision': 'accepted', 'reference': 'UPI-999', 'payment_method': 'upi',
        }, user='vendor')
        self.assertEqual(dec_c.status_code, 200, dec_c.json)
        self.assertEqual(dec_c.json['repayment_status'], 'awaiting_customer_confirmation')
        self.assertEqual(dec_c.json['repayment_method'], 'upi')
        self.assertEqual(dec_c.json['cash_refund_reference'], 'UPI-999')
        listed_c = self.client.get(f'/orders/{oid_c}/excess-credit-requests', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(len(listed_c.json['requests']), 1)
        self.assertEqual(listed_c.json['canonical_repayment']['repayment_status'], 'awaiting_customer_confirmation')

        # Screenshot scenario: Rejected customer request followed by vendor recording repayment updates SAME record (no duplicate)
        oid_r, amend_r = setup_overpaid_order('r')
        ecr_r = self.post(f'/orders/{oid_r}/excess-credit-requests', {'reason': 'Refund please'}, user='customer', key='ecr-path-r')
        self.assertEqual(self.post(f'/excess-credit-requests/{ecr_r.json["uid"]}/decision', {'decision': 'rejected', 'reason': 'Will pay later'}, user='vendor').status_code, 200)
        self.assertEqual(self.post(f'/order-amendments/{amend_r}/cash-refund', {'reference': 'Cash R-1'}, user='vendor').status_code, 200)
        listed_r = self.client.get(f'/orders/{oid_r}/excess-credit-requests', headers={'Authorization': 'Bearer customer'})
        self.assertEqual(len(listed_r.json['requests']), 1)
        self.assertEqual(listed_r.json['canonical_repayment']['status'], 'accepted')
        self.assertEqual(listed_r.json['canonical_repayment']['repayment_status'], 'awaiting_customer_confirmation')
        self.assertEqual(len(listed_r.json['canonical_repayment']['audit_trail']), 3)
