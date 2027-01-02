"""Idempotent Razorpay webhook handling for legacy backend payment flows."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import os

from firebase_admin import firestore
from flask import Blueprint, jsonify, request

from db import db as get_db
from razorpay_config import verify_webhook_signature, get_razorpay_client
from routes.razorpay_api import fail_payment_order, settle_payment_order, captured_payment_matches


razorpay_webhook_bp = Blueprint("razorpay_webhook", __name__)


def _secondary_intent(order_data: dict) -> dict | None:
    """Normalize a legacy secondary order into the shape expected by captured_payment_matches.

    Secondary collections (`service_payment_orders`, `khata_pay_orders`,
    `wallet_orders`) store `amount` in rupees (whereas `payment_orders` stores
    integer `amount_paise`) and may omit `currency` (defaulting to `"INR"`).
    Returns `None` if the stored order lacks a valid positive amount or order ID.
    """
    if not isinstance(order_data, dict):
        return None
    razorpay_order_id = order_data.get("razorpay_order_id")
    if not razorpay_order_id:
        return None

    amount_paise = order_data.get("amount_paise")
    if type(amount_paise) is not int or amount_paise <= 0:
        raw_amount = order_data.get("amount")
        if raw_amount is None or isinstance(raw_amount, bool):
            return None
        try:
            amount_dec = Decimal(str(raw_amount))
        except (InvalidOperation, ValueError):
            return None
        if amount_dec <= 0:
            return None
        # Legacy creation routes send int(amount * 100) to Razorpay.
        amount_paise = int((amount_dec * 100).quantize(Decimal("1")))
        if amount_paise <= 0:
            return None

    return {
        "razorpay_order_id": razorpay_order_id,
        "amount_paise": amount_paise,
        "currency": order_data.get("currency") or "INR",
    }


def _settle_secondary_order(ref, store, event: str, payment_id: str, event_id: str | None) -> str:
    """Transactionally mark a verified secondary payment order as paid (idempotent)."""
    client = get_db()

    @firestore.transactional
    def _tx_settle(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            return "missing"
        data = snap.to_dict() or {}
        event_ids = list(data.get("webhook_event_ids") or [])
        if event_id and event_id in event_ids:
            return "duplicate"
        # Preserve idempotent 200 for Razorpay retries on already-paid orders so
        # a settled order is never overwritten or stuck in a 409 retry loop.
        if data.get("status") == "paid":
            return "already_paid"
        if data.get("payment_id") and payment_id and data.get("payment_id") != payment_id:
            return "payment_mismatch"

        # Firestore requires ALL reads in a transaction before ANY writes.
        booking_id = data.get("booking_id")
        booking_ref = None
        booking_snap = None
        if booking_id:
            booking_ref = store.collection("service_bookings").document(booking_id)
            booking_snap = booking_ref.get(transaction=transaction)

        updates = {
            "status": "paid",
            "payment_id": payment_id,
            "paid_at": datetime.now(timezone.utc).isoformat(),
            "webhook_event": event,
        }
        if event_id:
            updates["webhook_event_ids"] = event_ids + [event_id]
        transaction.update(ref, updates)

        if booking_ref is not None and booking_snap is not None:
            if booking_snap.exists and (booking_snap.to_dict() or {}).get("status") in (
                "pending",
                "payment_pending",
            ):
                transaction.update(booking_ref, {
                    "status": "confirmed",
                    "payment_status": "paid",
                    "payment_id": payment_id,
                })
        return "settled"

    return _tx_settle(client.transaction())


def _fail_secondary_order(ref, event: str, error_description: str | None, event_id: str | None) -> str:
    """Transactionally mark an unpaid secondary payment order as failed (idempotent)."""
    client = get_db()

    @firestore.transactional
    def _tx_fail(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            return "missing"
        data = snap.to_dict() or {}
        event_ids = list(data.get("webhook_event_ids") or [])
        if event_id and event_id in event_ids:
            return "duplicate"
        if data.get("status") == "paid":
            return "already_paid"
        updates = {
            "status": "failed",
            "failure_reason": error_description,
            "webhook_event": event,
        }
        if event_id:
            updates["webhook_event_ids"] = event_ids + [event_id]
        transaction.update(ref, updates)
        return "failed"

    return _tx_fail(client.transaction())


def _find_payment_order(razorpay_order_id):
    store = get_db()
    current_base = store.collection("localshop").document("v1")
    for collection in (
        "payment_orders",
        "service_payment_orders",
        "wallet_orders",
        "khata_pay_orders",
    ):
        matches = current_base.collection(collection).where(
            "razorpay_order_id", "==", razorpay_order_id
        ).limit(1).get()
        if matches:
            return collection, matches[0], current_base

    # Older service clients used root-level collections. Keep this migration
    # fallback lazy so a normal V2 Cloud Run boot never requires the legacy
    # credential loader or its old schema.
    if os.getenv("ENABLE_LEGACY_ROUTES", "0") == "1":
        from firebase_db import db as legacy_store

        for collection in (
            "payment_orders",
            "service_payment_orders",
            "wallet_orders",
            "khata_pay_orders",
        ):
            matches = legacy_store.collection(collection).where(
                "razorpay_order_id", "==", razorpay_order_id
            ).limit(1).get()
            if matches:
                return collection, matches[0], legacy_store
    return None, None, None


@razorpay_webhook_bp.route("/webhooks/razorpay", methods=["POST"])
def razorpay_webhook():
    signature = request.headers.get("X-Razorpay-Signature", "")
    try:
        valid_signature = verify_webhook_signature(request.get_data(), signature)
    except RuntimeError:
        return jsonify({"error": "Webhook configuration unavailable"}), 503
    if not valid_signature:
        return jsonify({"error": "Invalid webhook signature"}), 401

    payload = request.get_json(silent=True) or {}
    event = payload.get("event", "")
    payment = payload.get("payload", {}).get("payment", {}).get("entity", {})
    order_id = payment.get("order_id")
    if not order_id:
        order_id = payload.get("payload", {}).get("order", {}).get("entity", {}).get("id")
    if not order_id:
        return jsonify({"received": True}), 200

    collection, snapshot, store = _find_payment_order(order_id)
    if not snapshot:
        return jsonify({"received": True}), 200

    ref = snapshot.reference
    current = snapshot.to_dict() or {}
    if collection == "payment_orders":
        if event in ("payment.captured", "order.paid"):
            if not payment.get("id") and event == "order.paid":
                try:
                    candidates = get_razorpay_client().order.payments(order_id).get("items", [])
                except Exception:
                    return jsonify({"error": "Provider verification unavailable"}), 503
                payment = next((p for p in candidates if captured_payment_matches(current, p)), {})
            if not captured_payment_matches(current, payment):
                return jsonify({"error": "Captured payment does not match intent"}), 400
            settle_payment_order(
                snapshot.id,
                payment.get("id"),
                request.headers.get("X-Razorpay-Event-Id"),
            )
        elif event == "payment.failed":
            fail_payment_order(
                snapshot.id,
                payment.get("id"),
                request.headers.get("X-Razorpay-Event-Id"),
                payment.get("error_description"),
            )
        return jsonify({"received": True, "collection": collection}), 200

    event_id = request.headers.get("X-Razorpay-Event-Id")
    if event in ("payment.captured", "order.paid"):
        intent = _secondary_intent(current)
        if intent is None:
            return jsonify({"error": "Stored order intent is invalid"}), 400
        if not payment.get("id") and event == "order.paid":
            try:
                candidates = get_razorpay_client().order.payments(order_id).get("items", [])
            except Exception:
                return jsonify({"error": "Provider verification unavailable"}), 503
            payment = next((p for p in candidates if captured_payment_matches(intent, p)), {})
        if not captured_payment_matches(intent, payment):
            return jsonify({"error": "Captured payment does not match intent"}), 400
        outcome = _settle_secondary_order(ref, store, event, payment.get("id"), event_id)
        if outcome == "payment_mismatch":
            return jsonify({"error": "Payment ID does not match settled order"}), 409
    elif event == "payment.failed":
        _fail_secondary_order(ref, event, payment.get("error_description"), event_id)

    return jsonify({"received": True, "collection": collection}), 200
