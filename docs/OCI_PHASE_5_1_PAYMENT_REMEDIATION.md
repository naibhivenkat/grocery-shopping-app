# AllLocal — Phase 5.1: Payment Webhook Integrity Remediation (`SEC-03`)

**Date:** 2027-01-02  
**Files changed:**
- [razorpay_webhook.py](file:///Users/venkats/Desktop/LocalShop-Redesign/backend/app/backend/razorpay_webhook.py)
- [test_razorpay_webhook_security.py](file:///Users/venkats/Desktop/LocalShop-Redesign/backend/app/backend/tests/test_razorpay_webhook_security.py) *(new, 12 regression tests)*

**Status:** Implemented and tested locally — **not committed, not pushed, not deployed to OCI**.

---

## 1. Root Cause & Existing Behavior

- Primary `payment_orders` in `razorpay_webhook.py` called `captured_payment_matches(current, payment)` and settled atomically with `X-Razorpay-Event-Id`.
- Secondary collections (`service_payment_orders`, `wallet_orders`, `khata_pay_orders`) updated `status = "paid"` on `payment.captured` / `order.paid` **without**:
  - Checking `amount`, `currency`, `order_id`, `status == "captured"`, or `captured is True`.
  - Using a Firestore transaction.
  - Recording `X-Razorpay-Event-Id` for idempotency.

---

## 2. Schema Compatibility (Why Direct Reuse Would Have Broken Production)

| Collection | Amount Field | Currency Field | Razorpay Order Call |
|---|---|---|---|
| `payment_orders` | `amount_paise` (int) | `currency` (default `"INR"`) | Paise directly |
| `service_payment_orders` | `amount` (rupees) | omitted (default `"INR"`) | `int(amount * 100)` (`service_routes.py:351,418`) |
| `khata_pay_orders` | `amount` (rupees) | omitted (default `"INR"`) | `int(amount * 100)` (`khata.py:459`) |
| `wallet_orders` | `amount` (rupees) | omitted (default `"INR"`) | Wallet disabled (`410`) |

---

## 3. Minimal Remediation Implemented

Added three small helpers in [razorpay_webhook.py](file:///Users/venkats/Desktop/LocalShop-Redesign/backend/app/backend/razorpay_webhook.py):
1. **`_secondary_intent(order_data)`**: Normalizes legacy rupee `amount` to integer `amount_paise` via `Decimal` (fails closed returning `None` for missing, boolean, non-numeric, or non-positive values) and defaults `currency` to `"INR"`.
2. **`_settle_secondary_order(ref, store, event, payment_id, event_id)`**: Executes inside `@firestore.transactional`; re-reads the order doc, skips duplicate `event_id` in `webhook_event_ids`, skips already-paid orders, guards against conflicting `payment_id`, marks `status="paid"`, records `webhook_event_ids`, and confirms linked `service_bookings` inside the same transaction.
3. **`_fail_secondary_order(ref, event, error_description, event_id)`**: Transactionally records `status="failed"` only if not already paid and not a duplicate event.

On `payment.captured` / `order.paid`, secondary collections now fetch candidates on `order.paid` when `payment.id` is absent and validate with **`captured_payment_matches(intent, payment)`** — failing closed with `HTTP 400` on any mismatch. `payment_orders` and `routes/razorpay_api.py` are untouched.

---

## 4. Regression Test Evidence (Updated — Phase 5.1.2)

- **Firestore transaction ordering fix:** Moved `booking_ref.get(transaction=transaction)` **above** `transaction.update(ref, updates)` in `_settle_secondary_order()` so all transaction reads precede all writes.
- **Idempotency decision documented:** Already-paid orders return `200` (`already_paid`) to prevent Razorpay retry loops; unpaid orders with a conflicting `payment_id` return `409` (`payment_mismatch`).
- **Hardened `FakeTransaction`:** Enforces Firestore's read-before-write rule by raising `ValueError` on any read attempted after a write.
- **4 new regression tests added** (16 total in `test_razorpay_webhook_security.py`): `order.paid` without `payment.id` (matching capture → `200` + API error → `503`), unpaid order conflicting `payment_id` (`409`), and mismatched `order_id` reaching `captured_payment_matches` (`400`).

Command:
```bash
PYTHONPATH=tests:. .venv/bin/python -m unittest \
  test_razorpay_webhook_security \
  test_payment_security \
  test_payment_reconcile \
  test_razorpay_api \
  test_order_refunds
```
- **Result:** **`Ran 68 tests` — `OK`** (0 failures, 0 errors, 0 skipped, 100% mocked).

---

## 5. Remaining Risks & Rollback

- **Legacy `khata_pay_orders`:** Still only receives webhook status update here (credit ledger entries are handled by the client verify endpoint as before).
- **Concurrent transaction conflict:** Relies on Firestore's built-in optimistic transaction retry semantics in production.
- **Note on unrelated local diff:** `app/backend/main.py` already shows the uncommitted `SEC-01` CORS restriction (`https://alllocal.in`, `https://admin.alllocal.in`) matching the live VM; it was left untouched.
- **Rollback:** Revert `app/backend/razorpay_webhook.py` to commit `ce0deda61f01a1114776f47c55242f280499f96e` and restart `alllocal-backend.service`.
