"""Vendor-confirmed khata balances, updated atomically with their ledger entries."""

import hashlib
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_role
from db import AUDIT_LOGS, CUSTOMER_ORDERS, KHATA_LEDGERS, KHATA_TRANSACTIONS, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from notification_delivery import notification_data, deliver_push
from services.khata_allocation import (
    allocate_equal_paise,
    allocate_fifo_paise,
    allocate_fifo_with_excess_paise,
    find_unambiguous_reconciliations,
)
from services.order_lifecycle import legacy_patch

khata_bp = Blueprint("khata_v2", __name__)
_MAX_PAISE = 1_000_000_000


class KhataError(ValueError):
    def __init__(self, detail, status=422, **extra):
        self.detail, self.status, self.extra = detail, status, extra
        super().__init__(detail)


@khata_bp.errorhandler(KhataError)
def _khata_error(error):
    body = {"detail": error.detail}
    if getattr(error, "extra", None):
        body.update(error.extra)
    return jsonify(body), error.status


def _money_paise(value, *, allow_zero=False):
    """Validate finite INR amounts and calculate with integer paise."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise KhataError("amount must be a finite number")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount > Decimal("10000000"):
            raise KhataError("amount must be between 0 and 10000000 INR")
        paise = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        raise KhataError("amount must be a finite number") from None
    if not allow_zero and paise <= 0:
        raise KhataError("amount must be at least 0.01 INR")
    return paise


def _identifier(value, label):
    if not isinstance(value, str) or not value.strip() or "/" in value or len(value) > 200:
        raise KhataError(f"{label} must be a valid identifier")
    return value.strip()


def _payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise KhataError("JSON object required")
    return payload


def _text(value, label, limit):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise KhataError(f"{label} must be text of at most {limit} characters")
    return value.strip()


def _ledger_id(vendor_id, customer_id):
    return "pair_" + hashlib.sha256(json.dumps([vendor_id, customer_id]).encode()).hexdigest()


def lookup_ledger_txn(transaction, vendor_id, customer_id):
    """Read only: call before any transaction writes, including order writes.

    New ledgers have a deterministic pair ID to serialize concurrent creation.
    Existing ledgers retain their IDs and opening balances. Duplicate legacy
    ledgers require reconciliation instead of silently picking one balance.
    """
    canonical = doc(KHATA_LEDGERS, _ledger_id(vendor_id, customer_id))
    snapshot = canonical.get(transaction=transaction)
    query = col(KHATA_LEDGERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).where(
        filter=FieldFilter("customer_id", "==", customer_id)
    )
    matches = list(transaction.get(query))
    if len(matches) > 1:
        raise KhataError("Duplicate customer ledgers require reconciliation", 409)
    if snapshot.exists:
        data = snapshot.to_dict() or {}
        if data.get("vendor_id") != vendor_id or data.get("customer_id") != customer_id:
            raise KhataError("Ledger parties do not match", 409)
        return canonical, data, True
    if matches:
        return matches[0].reference, matches[0].to_dict() or {}, True
    return canonical, {}, False


def _parties_txn(transaction, vendor_id, customer_id, *, allow_same_party=False):
    vendor_id = _identifier(vendor_id, "vendor_id")
    customer_id = _identifier(customer_id, "customer_id")
    if not allow_same_party and vendor_id == customer_id:
        raise KhataError("A customer ledger requires a different shop owner", 404)
    vendor = doc(USERS, vendor_id).get(transaction=transaction)
    customer = doc(USERS, customer_id).get(transaction=transaction)
    if not vendor.exists or (vendor.to_dict() or {}).get("role") != "vendor":
        raise KhataError("Vendor account not found", 404)
    if not customer.exists or (customer.to_dict() or {}).get("role") not in {"customer", "vendor", "service"}:
        raise KhataError("Customer account not found", 404)
    vendor_data, customer_data = vendor.to_dict() or {}, customer.to_dict() or {}
    if vendor_data.get("is_suspended") or customer_data.get("is_suspended"):
        raise KhataError("Ledger party account is suspended", 403)
    return vendor_data, customer_data


def _name(data, *, vendor=False):
    return (data.get("shop_name") if vendor else None) or data.get("full_name") or data.get("username") or ("Shop" if vendor else "Customer")


def _with_party_names(ledger):
    for party in ("vendor", "customer"):
        if ledger.get(f"{party}_id") and not ledger.get(f"{party}_name"):
            snapshot = doc(USERS, ledger[f"{party}_id"]).get()
            if snapshot.exists:
                ledger[f"{party}_name"] = _name(snapshot.to_dict() or {}, vendor=party == "vendor")
    return ledger


def _owned_ledger(ledger_id):
    snapshot = doc(KHATA_LEDGERS, _identifier(ledger_id, "ledger_id")).get()
    if not snapshot.exists:
        raise KhataError("Ledger not found", 404)
    ledger = to_dict(snapshot)
    if g.user_id not in {ledger.get("vendor_id"), ledger.get("customer_id")}:
        raise KhataError("Not your ledger", 403)
    return ledger


def _signed_paise(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise KhataError("Amount must be a number")
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation as err:
        raise KhataError("Amount must be a valid number") from err
    if not dec.is_finite() or dec != dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP):
        raise KhataError("Amount may have at most two decimal places")
    paise = int(dec * 100)
    if abs(paise) > _MAX_PAISE:
        raise KhataError("Amount exceeds supported limit")
    return paise


def _canonical_khata_orders(ledger_id, vendor_id, customer_id, *, tx=None):
    """Return canonical active Khata orders sorted oldest-first by (created_at, order_id)."""
    seen_snaps = {}
    q1 = col(CUSTOMER_ORDERS).where(filter=FieldFilter("khata_ledger_id", "==", ledger_id))
    for snap in (tx.get(q1) if tx is not None else q1.stream()):
        seen_snaps[snap.id] = snap
    if vendor_id and customer_id:
        q2 = (
            col(CUSTOMER_ORDERS)
            .where(filter=FieldFilter("vendor_id", "==", vendor_id))
            .where(filter=FieldFilter("customer_id", "==", customer_id))
        )
        for snap in (tx.get(q2) if tx is not None else q2.stream()):
            if snap.id not in seen_snaps:
                data = snap.to_dict() or {}
                if data.get("payment_method") in {"khata", "credit"} or data.get("khata_credited_paise"):
                    seen_snaps[snap.id] = snap

    eligible = []
    for oid, snap in seen_snaps.items():
        data = snap.to_dict() or {}
        if data.get("status") in {"cancelled", "rejected", "removed"}:
            continue
        if data.get("khata_approval_status") in {"pending", "rejected"}:
            continue
        eligible.append((oid, snap, data))

    eligible.sort(key=lambda item: (item[2].get("created_at") or "", item[0]))
    return eligible


def _with_reconciliation_summary(ledger):
    """Attach a non-mutating reconciliation breakdown comparing ledger balance vs order dues."""
    ledger_id = ledger.get("uid") or ledger.get("id")
    if not ledger_id:
        return ledger
    vendor_id = ledger.get("vendor_id")
    customer_id = ledger.get("customer_id")

    orders_outstanding_paise = 0
    for _, _, o in _canonical_khata_orders(ledger_id, vendor_id, customer_id):
        _, _, rem_p = _order_outstanding_paise(o)
        orders_outstanding_paise += rem_p

    valid_allocated_payments_paise = 0
    unallocated_payments_paise = 0
    excess_advance_payments_paise = 0
    non_order_payments_paise = 0
    non_order_adjustments_paise = 0
    pending_payments_paise = 0
    unlinked_payment_count = 0
    for snap in col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_id)).stream():
        t = snap.to_dict() or {}
        t_type = t.get("type")
        t_status = t.get("status")
        amt_p = _money_paise(t.get("amount", 0), allow_zero=True)
        allocs_p = _extract_txn_order_allocations_paise(t)
        alloc_sum_p = sum(allocs_p.values())
        has_alloc = alloc_sum_p > 0
        if t_status == "pending" and t_type in {"debit", "settlement"}:
            pending_payments_paise += amt_p
        elif t_status == "confirmed" and t_type in {"debit", "settlement"}:
            non_order_paid_p = _money_paise(t.get("applied_to_non_order_amount", 0), allow_zero=True)
            if has_alloc:
                valid_allocated_payments_paise += alloc_sum_p
                non_order_payments_paise += min(non_order_paid_p, max(amt_p - alloc_sum_p, 0))
                excess_part_p = max(amt_p - alloc_sum_p - non_order_paid_p, 0)
                if excess_part_p > 0:
                    excess_advance_payments_paise += excess_part_p
            elif t.get("is_advance_credit") or non_order_paid_p > 0:
                non_order_payments_paise += min(non_order_paid_p, amt_p)
                excess_part_p = max(amt_p - non_order_paid_p, 0)
                if excess_part_p > 0:
                    excess_advance_payments_paise += excess_part_p
            else:
                unallocated_payments_paise += amt_p
                if amt_p > 0:
                    unlinked_payment_count += 1
        elif t_status == "confirmed" and t_type == "credit" and not has_alloc and not t.get("order_id"):
            non_order_adjustments_paise += amt_p

    ledger_balance_paise = _signed_paise(ledger.get("balance", 0))
    advance_credit_paise = abs(min(ledger_balance_paise, 0))
    net_payable_paise = max(ledger_balance_paise, 0)
    net_non_order_dues_paise = non_order_adjustments_paise - non_order_payments_paise
    expected_paise = (
        orders_outstanding_paise
        - unallocated_payments_paise
        - excess_advance_payments_paise
        + net_non_order_dues_paise
    )
    discrepancy_paise = ledger_balance_paise - expected_paise
    gap_paise = orders_outstanding_paise - ledger_balance_paise
    reconciliation_required = (
        (unallocated_payments_paise > 0 and orders_outstanding_paise > 0)
        or discrepancy_paise != 0
    )
    ledger["reconciliation_summary"] = {
        "orders_outstanding_total": orders_outstanding_paise / 100,
        "valid_allocated_payments_total": valid_allocated_payments_paise / 100,
        "unallocated_payments_total": unallocated_payments_paise / 100,
        "excess_advance_payments_total": excess_advance_payments_paise / 100,
        "advance_credit_total": advance_credit_paise / 100,
        "non_order_adjustments_total": net_non_order_dues_paise / 100,
        "pending_payments_total": pending_payments_paise / 100,
        "ledger_balance": ledger_balance_paise / 100,
        "net_payable": net_payable_paise / 100,
        "reconciled_payable_total": max(expected_paise, 0) / 100,
        "balance_discrepancy": discrepancy_paise / 100,
        "orders_vs_ledger_gap": gap_paise / 100,
        "unlinked_payment_count": unlinked_payment_count,
        "reconciliation_required": reconciliation_required,
    }
    return ledger


@khata_bp.get("/khata/ledgers")
@require_role("vendor", "customer", "service")
def list_ledgers():
    fields = ("vendor_id", "customer_id") if g.user_role == "vendor" else ("customer_id",)
    selected = {}
    for field in fields:
        for snapshot in col(KHATA_LEDGERS).where(filter=FieldFilter(field, "==", g.user_id)).stream():
            selected[snapshot.id] = _with_reconciliation_summary(_with_party_names(to_dict(snapshot)))
    items = list(selected.values())
    items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return jsonify(items)


@khata_bp.get("/khata/ledgers/<ledger_id>")
@require_role("vendor", "customer", "service")
def get_ledger(ledger_id):
    return jsonify(_with_reconciliation_summary(_with_party_names(_owned_ledger(ledger_id))))


@khata_bp.post("/khata/ledgers")
@require_role("vendor")
def create_ledger():
    payload = _payload()
    customer_id = _identifier(payload.get("customer_id"), "customer_id")
    _text(payload.get("customer_name"), "customer_name", 200)
    raw_limit = payload.get("credit_limit")
    limit_paise = _money_paise(raw_limit) if raw_limit is not None else None

    @firestore.transactional
    def _create(transaction):
        vendor, customer = _parties_txn(transaction, g.user_id, customer_id)
        ref, data, exists = lookup_ledger_txn(transaction, g.user_id, customer_id)
        if exists:
            if data.get("status") == "settled":
                data = {**data, "status": "active", "updated_at": now_iso()}
                transaction.set(ref, {"status": "active", "updated_at": data["updated_at"]}, merge=True)
            return {**data, "uid": ref.id}, 200
        timestamp = now_iso()
        data = {"vendor_id": g.user_id, "vendor_name": _name(vendor, vendor=True),
                "customer_id": customer_id, "customer_name": _name(customer),
                "balance": 0.0, "status": "active", "created_at": timestamp, "updated_at": timestamp}
        if limit_paise is not None:
            data["credit_limit"] = limit_paise / 100
        transaction.set(ref, data)
        return {**data, "uid": ref.id}, 201

    body, status = _create(db().transaction())
    return jsonify(body), status


@khata_bp.get("/khata/customers/search")
@require_role("vendor")
def search_customers():
    query = (request.args.get("q") or "").strip().lower()
    if len(query) < 2:
        return jsonify([])
    matches = []
    users = (snapshot for role in ("customer", "vendor", "service")
             for snapshot in col(USERS).where(filter=FieldFilter("role", "==", role)).stream())
    for snap in users:
        customer = to_dict(snap)
        if customer.get("is_suspended"):
            continue
        haystack = " ".join(str(customer.get(field) or "").lower() for field in ("full_name", "username", "email", "phone"))
        if query in haystack:
            matches.append({"uid": snap.id, "id": snap.id, "full_name": _name(customer),
                            "email": customer.get("email") or "", "phone": customer.get("phone") or ""})
        if len(matches) >= 20:
            break
    return jsonify(matches)


@khata_bp.get("/khata/ledgers/<ledger_id>/transactions")
@require_role("vendor", "customer", "service")
def list_ledger_transactions(ledger_id):
    ledger = _owned_ledger(ledger_id)
    vendor_id = ledger.get("vendor_id")
    customer_id = ledger.get("customer_id")
    order_map = {}
    for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("khata_ledger_id", "==", ledger_id)).stream():
        order_map[snap.id] = to_dict(snap)
    for snap in (
        col(CUSTOMER_ORDERS)
        .where(filter=FieldFilter("vendor_id", "==", vendor_id))
        .where(filter=FieldFilter("customer_id", "==", customer_id))
        .stream()
    ):
        if snap.id not in order_map:
            order_map[snap.id] = to_dict(snap)

    items = [to_dict(d) for d in col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_id)).stream()]
    for item in items:
        item["can_void"] = g.user_id == vendor_id and _manual_confirmed_entry(item, ledger)
        amt_p = _money_paise(item.get("amount", 0), allow_zero=True)
        allocs_paise = _extract_txn_order_allocations_paise(item)
        if allocs_paise:
            sorted_oids = sorted(allocs_paise)
            alloc_sum_p = sum(allocs_paise.values())
            non_order_paid_p = _money_paise(item.get("applied_to_non_order_amount", 0), allow_zero=True)
            excess_p = max(amt_p - alloc_sum_p - non_order_paid_p, 0)
            item["order_ids"] = sorted_oids
            item["order_allocations"] = {oid: paise / 100 for oid, paise in sorted(allocs_paise.items())}
            if not item.get("order_id") and len(sorted_oids) == 1:
                item["order_id"] = sorted_oids[0]
            item["allocated_amount"] = alloc_sum_p / 100
            item["applied_to_non_order_amount"] = min(non_order_paid_p, max(amt_p - alloc_sum_p, 0)) / 100
            item["excess_amount"] = excess_p / 100
            item["allocation_status"] = (
                "allocated_with_advance"
                if excess_p > 0
                else ("multi_order" if len(sorted_oids) > 1 else "linked")
            )
            summaries = []
            for oid in sorted_oids:
                o = order_map.get(oid) or {}
                total_p, paid_p, rem_p = _order_outstanding_paise(o)
                summaries.append({
                    "order_id": oid,
                    "order_reference": o.get("order_reference") or oid,
                    "item_name": o.get("item_name") or o.get("product_name") or "Order",
                    "allocated_amount": allocs_paise[oid] / 100,
                    "total_price": total_p / 100,
                    "partial_amount_paid": paid_p / 100,
                    "outstanding_amount": rem_p / 100,
                    "payment_status": o.get("payment_status") or "pending",
                })
            item["order_summaries"] = summaries
            if not item.get("order_reference") and len(summaries) == 1:
                item["order_reference"] = summaries[0]["order_reference"]
        else:
            item["allocated_amount"] = 0.0
            is_adv = bool(item.get("is_advance_credit"))
            item["excess_amount"] = (amt_p / 100) if is_adv else 0.0
            item["allocation_status"] = "advance_credit" if is_adv else "unlinked"
            item["order_summaries"] = []
    items.sort(key=lambda item: item.get("created_at") or "")
    return jsonify(items)


def _extract_txn_order_allocations_paise(txn_data):
    allocs = txn_data.get("order_allocations")
    if isinstance(allocs, dict) and allocs:
        return {
            oid: _money_paise(amt, allow_zero=True)
            for oid, amt in allocs.items()
            if oid
        }
    oid = txn_data.get("order_id")
    if oid:
        return {oid: _money_paise(txn_data.get("amount", 0), allow_zero=True)}
    return {}


def _parse_request_order_allocations_paise(payload, total_amount_paise):
    raw_allocs = payload.get("order_allocations")
    raw_order_id = payload.get("order_id")
    if raw_allocs is None and raw_order_id is None:
        return None
    allocs = {}
    if raw_allocs is not None:
        if isinstance(raw_allocs, dict):
            items = raw_allocs.items()
        elif isinstance(raw_allocs, list):
            items = [
                (entry.get("order_id"), entry.get("amount"))
                for entry in raw_allocs
                if isinstance(entry, dict)
            ]
        else:
            raise KhataError("order_allocations must be a mapping or list")
        for oid, amt in items:
            clean_oid = _identifier(oid, "order_id")
            paise = _money_paise(amt)
            allocs[clean_oid] = allocs.get(clean_oid, 0) + paise
        if not allocs:
            raise KhataError("order_allocations must not be empty")
    else:
        clean_oid = _identifier(raw_order_id, "order_id")
        allocs[clean_oid] = total_amount_paise
    if sum(allocs.values()) != total_amount_paise:
        raise KhataError("Order payment allocations must equal total payment amount")
    return allocs


def _order_outstanding_paise(order_data):
    total_paise = _money_paise(order_data.get("total_price", 0), allow_zero=True)
    paid_paise = _money_paise(order_data.get("partial_amount_paid", 0), allow_zero=True)
    return total_paise, paid_paise, max(total_paise - paid_paise, 0)


@khata_bp.get("/khata/ledgers/<ledger_id>/orders")
@require_role("vendor", "customer", "service")
def list_ledger_orders(ledger_id):
    ledger = _owned_ledger(ledger_id)
    vendor_id = ledger.get("vendor_id")
    customer_id = ledger.get("customer_id")
    sort_by = (request.args.get("sort_by") or "newest").strip().lower()
    if sort_by not in {
        "newest",
        "oldest",
        "price_asc",
        "price_desc",
        "outstanding_desc",
        "outstanding_asc",
        "recently_updated",
    }:
        raise KhataError("Unsupported sort_by option")

    order_map = {oid: o for oid, _, o in _canonical_khata_orders(ledger_id, vendor_id, customer_id)}

    txns = [
        to_dict(d)
        for d in col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_id)).stream()
    ]
    pending_by_order = {}
    confirmed_by_order = {}
    latest_debit_status = {}
    for txn in sorted(txns, key=lambda item: item.get("created_at") or ""):
        if txn.get("type") not in {"debit", "settlement"}:
            continue
        status = txn.get("status")
        for oid, paise in _extract_txn_order_allocations_paise(txn).items():
            if status == "pending":
                pending_by_order[oid] = pending_by_order.get(oid, 0) + paise
            elif status == "confirmed":
                confirmed_by_order[oid] = confirmed_by_order.get(oid, 0) + paise
            latest_debit_status[oid] = status

    results = []
    for oid, order in order_map.items():
        if order.get("status") in {"cancelled", "rejected", "removed"}:
            continue
        total_paise, paid_paise, remaining_paise = _order_outstanding_paise(order)
        pending_paise = pending_by_order.get(oid, 0)
        if remaining_paise == 0 or order.get("payment_status") == "paid":
            khata_payment_status = "fully_settled"
        elif pending_paise > 0:
            khata_payment_status = "awaiting_vendor_confirmation"
        elif paid_paise > 0:
            khata_payment_status = "partially_settled"
        elif latest_debit_status.get(oid) == "rejected":
            khata_payment_status = "rejected"
        else:
            khata_payment_status = "unpaid"

        results.append({
            "uid": oid,
            "order_id": oid,
            "order_reference": order.get("order_reference") or oid,
            "batch_id": order.get("batch_id"),
            "item_name": order.get("item_name") or order.get("product_name") or "Order",
            "quantity": order.get("quantity", 1),
            "status": order.get("status") or "pending",
            "payment_method": order.get("payment_method") or "khata",
            "payment_status": order.get("payment_status") or "pending",
            "khata_payment_status": khata_payment_status,
            "total_price": total_paise / 100,
            "partial_amount_paid": paid_paise / 100,
            "due_amount": remaining_paise / 100,
            "outstanding_amount": remaining_paise / 100,
            "pending_payment_amount": pending_paise / 100,
            "confirmed_payment_amount": confirmed_by_order.get(oid, 0) / 100,
            "created_at": order.get("created_at") or "",
            "updated_at": order.get("updated_at") or order.get("created_at") or "",
        })

    if sort_by == "oldest":
        results.sort(key=lambda item: item["created_at"])
    elif sort_by == "price_asc":
        results.sort(key=lambda item: (item["total_price"], item["created_at"]))
    elif sort_by == "price_desc":
        results.sort(key=lambda item: (-item["total_price"], item["created_at"]))
    elif sort_by == "outstanding_desc":
        results.sort(key=lambda item: (-item["outstanding_amount"], item["created_at"]))
    elif sort_by == "outstanding_asc":
        results.sort(key=lambda item: (item["outstanding_amount"], item["created_at"]))
    elif sort_by == "recently_updated":
        results.sort(key=lambda item: item["updated_at"], reverse=True)
    else:
        results.sort(key=lambda item: item["created_at"], reverse=True)
    return jsonify(results)


def _manual_confirmed_entry(entry, ledger):
    return (entry.get("status") == "confirmed"
            and entry.get("recorded_by") == ledger.get("vendor_id")
            and entry.get("vendor_id") == ledger.get("vendor_id")
            and entry.get("customer_id") == ledger.get("customer_id")
            and entry.get("type") in {"credit", "debit", "settlement"}
            and entry.get("payment_method") in {None, "", "cash", "upi"}
            and not any(entry.get(field) for field in (
                "order_id", "payment_id", "payment_reference", "payment_intent_id",
                "razorpay_payment_id", "refund_id", "booking_id")))


@khata_bp.post("/khata/transactions/<transaction_id>/void")
@require_role("vendor")
def void_transaction(transaction_id):
    """Reverse a mistaken manual entry while retaining its original audit record."""
    payload = _payload()
    if set(payload) - {"reason"}:
        raise KhataError("Only reason may be supplied")
    reason = _text(payload.get("reason"), "reason", 500)
    if not reason:
        raise KhataError("A reason is required")
    txn_ref = doc(KHATA_TRANSACTIONS, _identifier(transaction_id, "transaction_id"))
    notification_ref = col(NOTIFICATIONS).document()

    @firestore.transactional
    def void(tx):
        snapshot = txn_ref.get(transaction=tx)
        if not snapshot.exists:
            raise KhataError("Transaction not found", 404)
        entry = snapshot.to_dict() or {}
        ledger_id = _identifier(entry.get("ledger_id"), "ledger_id")
        ledger_ref = doc(KHATA_LEDGERS, ledger_id)
        ledger_snap = ledger_ref.get(transaction=tx)
        if not ledger_snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = ledger_snap.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Only this shop owner can correct entries", 403)
        _parties_txn(tx, ledger.get("vendor_id"), ledger.get("customer_id"))
        if entry.get("status") == "voided" and entry.get("voided_by") == g.user_id:
            return {**entry, "uid": txn_ref.id, "can_void": False}, None
        if not _manual_confirmed_entry(entry, ledger):
            raise KhataError("Only confirmed manual shop entries can be corrected; reconcile linked payments or reject pending requests instead", 409)
        amount = _money_paise(entry.get("amount"))
        balance = _money_paise(ledger.get("balance", 0), allow_zero=True)
        updated = balance - amount if entry["type"] == "credit" else balance + amount
        if not 0 <= updated <= _MAX_PAISE:
            raise KhataError("Correction would exceed the supported balance; reconciliation required", 409)
        entries = tx.get(col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_id)))
        pending = sum(_money_paise((item.to_dict() or {}).get("amount")) for item in entries
                      if (item.to_dict() or {}).get("status") == "pending")
        if pending > updated:
            raise KhataError("Review pending payment requests before reducing the balance", 409)
        timestamp = now_iso()
        changes = {"status": "voided", "void_reason": reason, "voided_by": g.user_id,
                   "voided_at": timestamp}
        tx.set(txn_ref, changes, merge=True)
        tx.set(ledger_ref, {"balance": updated / 100, "status": "active", "updated_at": timestamp}, merge=True)
        event = notification_data(ledger["customer_id"], "khata_transaction_voided", "Khata entry corrected",
                                  f"A manual INR {amount / 100:.2f} entry was corrected.", ledger_id)
        tx.set(notification_ref, event)
        return {**entry, **changes, "uid": txn_ref.id, "can_void": False}, event

    body, event = void(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body)


def _idempotency_ref(ledger_id, payload):
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key")
    if key is None:
        return col(KHATA_TRANSACTIONS).document()
    key = _text(key, "idempotency_key", 200)
    if not key:
        raise KhataError("idempotency_key must not be empty")
    digest = hashlib.sha256(json.dumps([ledger_id, key]).encode()).hexdigest()
    return doc(KHATA_TRANSACTIONS, "request_" + digest)


@khata_bp.post("/khata/transactions")
@require_role("vendor", "customer", "service")
def record_transaction():
    payload = _payload()
    ledger_id = _identifier(payload.get("ledger_id"), "ledger_id")
    txn_type = payload.get("type")
    if not isinstance(txn_type, str) or txn_type not in {"credit", "debit", "settlement"}:
        raise KhataError("Valid transaction type required")
    amount = _money_paise(payload.get("amount"))
    description = _text(payload.get("description"), "description", 1000)
    payment_method = _text(payload.get("payment_method"), "payment_method", 40) or None
    payment_reference = _text(payload.get("payment_reference"), "payment_reference", 200) or None
    requested_allocs = _parse_request_order_allocations_paise(payload, amount)
    raw_equal_order_ids = payload.get("order_ids")
    equal_order_ids = None
    if requested_allocs is None and raw_equal_order_ids is not None:
        if not isinstance(raw_equal_order_ids, list) or not raw_equal_order_ids:
            raise KhataError("order_ids must be a non-empty list")
        equal_order_ids = [_identifier(oid, "order_id") for oid in raw_equal_order_ids]
    allocation_mode = payload.get("allocation_mode")
    if allocation_mode is not None and (not isinstance(allocation_mode, str) or allocation_mode not in {"fifo", "equal"}):
        raise KhataError("allocation_mode must be 'fifo' or 'equal'")
    allow_excess = bool(payload.get("allow_excess", False))
    if allow_excess and txn_type not in {"debit", "settlement"}:
        raise KhataError("Excess advance credit applies only to Khata payment transactions")
    use_fifo = requested_allocs is None and equal_order_ids is None and allocation_mode == "fifo"
    if (requested_allocs is not None or equal_order_ids is not None or use_fifo) and txn_type not in {"debit", "settlement"}:
        raise KhataError("Order allocations apply only to Khata payment transactions")
    ledger_ref, txn_ref = doc(KHATA_LEDGERS, ledger_id), _idempotency_ref(ledger_id, payload)
    notification_ref = col(NOTIFICATIONS).document()

    @firestore.transactional
    def _record(transaction):
        snapshot = ledger_ref.get(transaction=transaction)
        if not snapshot.exists:
            raise KhataError("Ledger not found", 404)
        ledger = snapshot.to_dict() or {}
        is_vendor = ledger.get("vendor_id") == g.user_id
        if not is_vendor and ledger.get("customer_id") != g.user_id:
            raise KhataError("Not your ledger", 403)
        if not is_vendor and (txn_type != "debit" or payment_method not in {"cash", "upi"}):
            raise KhataError("Customers can submit Cash or UPI payment requests only", 403)
        _parties_txn(transaction, ledger.get("vendor_id"), ledger.get("customer_id"))
        previous = txn_ref.get(transaction=transaction)
        data = {"ledger_id": ledger_id, "vendor_id": ledger.get("vendor_id"),
                "customer_id": ledger.get("customer_id"), "type": txn_type, "amount": amount / 100,
                "description": description, "payment_method": payment_method, "recorded_by": g.user_id,
                "payment_reference": payment_reference}
        if previous.exists:
            existing = previous.to_dict() or {}
            if any(existing.get(key) != value for key, value in data.items()):
                raise KhataError("Idempotency key already used for a different transaction", 409)
            return {**existing, "uid": txn_ref.id}, 200, None
        active_allocs = requested_allocs
        if equal_order_ids is not None:
            # Compute equal paise allocation against live order dues inside the transaction.
            seen_oids = []
            order_dues = []
            for oid in equal_order_ids:
                if oid in seen_oids:
                    continue
                seen_oids.append(oid)
                o_snap = doc(CUSTOMER_ORDERS, oid).get(transaction=transaction)
                if not o_snap.exists:
                    raise KhataError(f"Order {oid} not found", 404)
                o_data = o_snap.to_dict() or {}
                if o_data.get("vendor_id") != ledger.get("vendor_id") or o_data.get("customer_id") != ledger.get("customer_id"):
                    raise KhataError("Order does not belong to this Khata ledger", 403)
                if o_data.get("status") in {"cancelled", "rejected", "removed"}:
                    raise KhataError("Cancelled or rejected order cannot be settled", 409)
                _, _, rem_paise = _order_outstanding_paise(o_data)
                order_dues.append((oid, rem_paise))
            try:
                active_allocs = allocate_equal_paise(amount, order_dues)
            except ValueError as err:
                raise KhataError(str(err), 409) from err
        if active_allocs is not None:
            sorted_oids = sorted(active_allocs)
            data["order_id"] = sorted_oids[0] if len(sorted_oids) == 1 else None
            data["order_ids"] = sorted_oids
            data["order_allocations"] = {oid: paise / 100 for oid, paise in sorted(active_allocs.items())}
            data["allocation_status"] = "multi_order" if len(sorted_oids) > 1 else "linked"
        elif txn_type in {"debit", "settlement"}:
            data["allocation_status"] = "unlinked"
        balance = _signed_paise(ledger.get("balance", 0))
        pending = 0
        entries = []
        if not is_vendor or active_allocs is not None or use_fifo:
            entries = list(transaction.get(col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_id))))
        if not is_vendor:
            if ledger.get("status") != "active":
                raise KhataError("This ledger is not active", 409)
            pending = sum(_money_paise((entry.to_dict() or {}).get("amount")) for entry in entries
                          if (entry.to_dict() or {}).get("status") == "pending")
            if not allow_excess and amount + pending > balance:
                raise KhataError("Payment requests exceed outstanding balance")
        pending_by_order = {}
        for entry in entries:
            e_data = entry.to_dict() or {}
            if e_data.get("status") != "pending" or e_data.get("type") not in {"debit", "settlement"}:
                continue
            for e_oid, e_paise in _extract_txn_order_allocations_paise(e_data).items():
                pending_by_order[e_oid] = pending_by_order.get(e_oid, 0) + e_paise
        if use_fifo:
            fifo_candidates = []
            for oid, _, o_data in _canonical_khata_orders(
                ledger_id,
                ledger.get("vendor_id"),
                ledger.get("customer_id"),
                tx=transaction,
            ):
                _, _, rem_paise = _order_outstanding_paise(o_data)
                avail_paise = max(rem_paise - (pending_by_order.get(oid, 0) if not is_vendor else 0), 0)
                if avail_paise > 0 and o_data.get("payment_status") != "paid":
                    fifo_candidates.append((oid, avail_paise))
            active_allocs, remainder_paise = allocate_fifo_with_excess_paise(amount, fifo_candidates)
            allocated_paise = sum(active_allocs.values())
            prior_payable_paise = max(balance, 0)
            pending_offset = pending if not is_vendor else 0
            non_order_headroom_paise = max(prior_payable_paise - allocated_paise - pending_offset, 0)
            applied_to_non_order_paise = min(non_order_headroom_paise, remainder_paise)
            new_advance_paise = max(remainder_paise - applied_to_non_order_paise, 0)
            if new_advance_paise > 0 and not allow_excess:
                raise KhataError("Payment exceeds selected orders' outstanding balance", 409)
            if active_allocs:
                sorted_oids = sorted(active_allocs)
                data["order_id"] = sorted_oids[0] if len(sorted_oids) == 1 else None
                data["order_ids"] = sorted_oids
                data["order_allocations"] = {oid: paise / 100 for oid, paise in sorted(active_allocs.items())}
                data["allocated_amount"] = allocated_paise / 100
                data["applied_to_non_order_amount"] = applied_to_non_order_paise / 100
                data["excess_amount"] = new_advance_paise / 100
                data["is_advance_credit"] = new_advance_paise > 0
                data["allocation_status"] = (
                    "allocated_with_advance"
                    if new_advance_paise > 0
                    else ("multi_order" if len(sorted_oids) > 1 else "linked")
                )
            else:
                active_allocs = None
                data["allocated_amount"] = 0.0
                data["applied_to_non_order_amount"] = applied_to_non_order_paise / 100
                data["excess_amount"] = new_advance_paise / 100
                data["is_advance_credit"] = new_advance_paise > 0
                data["allocation_status"] = "advance_credit" if new_advance_paise > 0 else "unlinked"
        order_targets = []
        if active_allocs is not None:
            order_refs = []
            for oid, alloc_paise in sorted(active_allocs.items()):
                o_ref = doc(CUSTOMER_ORDERS, oid)
                o_snap = o_ref.get(transaction=transaction)
                if not o_snap.exists:
                    raise KhataError(f"Order {oid} not found", 404)
                o_data = o_snap.to_dict() or {}
                if o_data.get("vendor_id") != ledger.get("vendor_id") or o_data.get("customer_id") != ledger.get("customer_id"):
                    raise KhataError("Order does not belong to this Khata ledger", 403)
                if o_data.get("status") in {"cancelled", "rejected", "removed"}:
                    raise KhataError("Cancelled or rejected order cannot be settled", 409)
                total_paise, paid_paise, remaining_paise = _order_outstanding_paise(o_data)
                if remaining_paise <= 0 or o_data.get("payment_status") == "paid":
                    raise KhataError(f"Order {o_data.get('order_reference') or oid} has no outstanding balance", 409)
                pending_for_order = pending_by_order.get(oid, 0) if not is_vendor else 0
                if alloc_paise + pending_for_order > remaining_paise:
                    raise KhataError("Payment exceeds order outstanding balance", 409)
                order_targets.append((o_ref, o_data, total_paise, paid_paise, alloc_paise))
                order_refs.append(o_data.get("order_reference") or oid)
            if len(order_refs) == 1:
                data["order_reference"] = order_refs[0]
        updated = balance + amount if txn_type == "credit" else balance - amount
        if updated < 0 and not allow_excess:
            raise KhataError("Payment exceeds outstanding balance")
        if updated < -_MAX_PAISE or updated > _MAX_PAISE:
            raise KhataError("Outstanding balance exceeds supported limit")
        if txn_type == "credit" and ledger.get("credit_limit") is not None:
            limit_paise = _money_paise(ledger["credit_limit"], allow_zero=True)
            if updated > limit_paise:
                raise KhataError("Khata balance exceeds customer credit limit", 409)
        timestamp = now_iso()
        data["created_at"] = timestamp
        data["status"] = "confirmed" if is_vendor else "pending"
        data["previous_balance"] = balance / 100
        data["new_balance"] = updated / 100
        if txn_type in {"debit", "settlement"} and is_vendor:
            data["receipt_number"] = f"REC-{timestamp[:7].replace('-', '')}-{txn_ref.id[:6].upper()}"
        data["notes"] = description
        transaction.set(txn_ref, data)
        if is_vendor:
            transaction.set(ledger_ref, {"balance": updated / 100, "status": "active", "updated_at": timestamp}, merge=True)
            for o_ref, o_data, total_paise, paid_paise, alloc_paise in order_targets:
                new_paid = paid_paise + alloc_paise
                new_due = max(total_paise - new_paid, 0)
                transaction.update(o_ref, legacy_patch(o_data, {
                    "partial_amount_paid": new_paid / 100,
                    "due_amount": new_due / 100,
                    "payment_status": "paid" if new_due == 0 else "partially_paid",
                    "khata_last_payment_status": "fully_settled" if new_due == 0 else "partially_settled",
                    "updated_at": timestamp,
                }))
        else:
            # All pending submissions write the same ledger document as well,
            # forcing retries to re-read pending totals under concurrent requests.
            transaction.set(ledger_ref, {"updated_at": timestamp}, merge=True)
        event = notification_data(ledger["customer_id"] if is_vendor else ledger["vendor_id"],
            "khata_transaction" if is_vendor else "khata_payment_pending",
            "Khata updated" if is_vendor else "Payment approval requested",
            f"INR {amount / 100:.2f} {payment_method or txn_type}", ledger_id)
        transaction.set(notification_ref, event)
        return {**data, "uid": txn_ref.id}, 201, event

    body, status, event = _record(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body), status


def _moderate_payment(transaction_id, approve):
    txn_ref = doc(KHATA_TRANSACTIONS, _identifier(transaction_id, "transaction_id"))
    notification_ref = col(NOTIFICATIONS).document()

    @firestore.transactional
    def moderate(tx):
        snap = txn_ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Payment request not found", 404)
        payment = snap.to_dict() or {}
        ledger_ref = doc(KHATA_LEDGERS, _identifier(payment.get("ledger_id"), "ledger_id"))
        ledger_snap = ledger_ref.get(transaction=tx)
        ledger = ledger_snap.to_dict() or {}
        if not ledger_snap.exists:
            raise KhataError("Ledger not found", 404)
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Only this shop owner can approve payments", 403)
        _parties_txn(tx, ledger.get("vendor_id"), ledger.get("customer_id"))
        if (payment.get("vendor_id") != ledger.get("vendor_id")
                or payment.get("customer_id") != ledger.get("customer_id")
                or payment.get("recorded_by") != ledger.get("customer_id") or payment.get("type") != "debit"):
            raise KhataError("Transaction is not a customer payment request", 409)
        wanted = "confirmed" if approve else "rejected"
        if payment.get("status") == wanted:
            return {**payment, "uid": txn_ref.id}, None
        if payment.get("status") != "pending":
            raise KhataError("Payment request has already been reviewed", 409)
        amount = _money_paise(payment.get("amount"))
        balance = _signed_paise(ledger.get("balance", 0))
        is_excess = bool(payment.get("is_advance_credit")) or float(payment.get("excess_amount") or 0) > 0
        if approve and not is_excess and amount > balance:
            raise KhataError("Payment exceeds current outstanding balance", 409)
        order_targets = []
        if approve:
            alloc_paise_map = _extract_txn_order_allocations_paise(payment)
            for oid, alloc_paise in sorted(alloc_paise_map.items()):
                o_ref = doc(CUSTOMER_ORDERS, oid)
                o_snap = o_ref.get(transaction=tx)
                if not o_snap.exists:
                    raise KhataError(f"Order {oid} not found", 404)
                o_data = o_snap.to_dict() or {}
                if o_data.get("vendor_id") != ledger.get("vendor_id") or o_data.get("customer_id") != ledger.get("customer_id"):
                    raise KhataError("Order does not belong to this Khata ledger", 403)
                total_paise, paid_paise, remaining_paise = _order_outstanding_paise(o_data)
                if alloc_paise > remaining_paise:
                    raise KhataError("Payment exceeds current order outstanding balance", 409)
                order_targets.append((o_ref, o_data, total_paise, paid_paise, alloc_paise))
        timestamp = now_iso()
        new_bal = balance - amount
        changes = {"status": wanted, "reviewed_by": g.user_id, "reviewed_at": timestamp}
        if approve:
            changes["previous_balance"] = balance / 100
            changes["new_balance"] = new_bal / 100
            changes["receipt_number"] = f"REC-{timestamp[:7].replace('-', '')}-{txn_ref.id[:6].upper()}"
        tx.set(txn_ref, changes, merge=True)
        if approve:
            tx.set(ledger_ref, {"balance": new_bal / 100, "status": "active", "updated_at": timestamp}, merge=True)
            for o_ref, o_data, total_paise, paid_paise, alloc_paise in order_targets:
                new_paid = paid_paise + alloc_paise
                new_due = max(total_paise - new_paid, 0)
                tx.update(o_ref, legacy_patch(o_data, {
                    "partial_amount_paid": new_paid / 100,
                    "due_amount": new_due / 100,
                    "payment_status": "paid" if new_due == 0 else "partially_paid",
                    "khata_last_payment_status": "vendor_confirmed" if new_due == 0 else "partially_settled",
                    "updated_at": timestamp,
                }))
        event = notification_data(ledger["customer_id"], "khata_payment_approved" if approve else "khata_payment_rejected",
            "Payment approved" if approve else "Payment rejected", f"INR {amount / 100:.2f}", ledger_ref.id)
        tx.set(notification_ref, event)
        return {**payment, **changes, "uid": txn_ref.id}, event

    body, event = moderate(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body)


@khata_bp.post("/khata/transactions/<transaction_id>/approve")
@require_role("vendor")
def approve_payment(transaction_id):
    return _moderate_payment(transaction_id, True)


@khata_bp.post("/khata/transactions/<transaction_id>/reject")
@require_role("vendor")
def reject_payment(transaction_id):
    return _moderate_payment(transaction_id, False)


@khata_bp.post("/khata/ledgers/<ledger_id>/settle")
@require_role("vendor")
def settle_ledger(ledger_id):
    ledger_ref = doc(KHATA_LEDGERS, _identifier(ledger_id, "ledger_id"))
    txn_ref = col(KHATA_TRANSACTIONS).document()

    @firestore.transactional
    def _settle(transaction):
        snapshot = ledger_ref.get(transaction=transaction)
        if not snapshot.exists:
            raise KhataError("Ledger not found", 404)
        ledger = snapshot.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Only the ledger vendor can settle it", 403)
        _parties_txn(transaction, ledger.get("vendor_id"), ledger.get("customer_id"))
        balance = _money_paise(ledger.get("balance", 0), allow_zero=True)
        timestamp = now_iso()
        receipt_no = f"REC-{timestamp[:7].replace('-', '')}-{txn_ref.id[:6].upper()}" if balance else None
        if balance:
            transaction.set(txn_ref, {
                "ledger_id": ledger_id,
                "vendor_id": ledger.get("vendor_id"),
                "customer_id": ledger.get("customer_id"),
                "type": "settlement",
                "amount": balance / 100,
                "description": "Ledger settled",
                "status": "confirmed",
                "payment_method": "cash",
                "recorded_by": g.user_id,
                "created_at": timestamp,
                "previous_balance": balance / 100,
                "new_balance": 0.0,
                "receipt_number": receipt_no,
            })
        transaction.set(ledger_ref, {"balance": 0.0, "status": "settled", "updated_at": timestamp}, merge=True)
        # Do not infer per-order settlement from aggregate ledger balance; settle_ledger has no order_allocations contract.
        return {"ok": True, "receipt_number": receipt_no}

    return jsonify(_settle(db().transaction()))


@khata_bp.post("/khata/ledgers/<ledger_id>/reconcile")
@require_role("vendor", "customer", "service")
def reconcile_khata_ledger(ledger_id):
    """Safely reconcile unambiguous unlinked ledger payments against unpaid orders."""
    clean_ledger_id = _identifier(ledger_id, "ledger_id")
    ledger_ref = doc(KHATA_LEDGERS, clean_ledger_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def _reconcile(tx):
        ledger_snap = ledger_ref.get(transaction=tx)
        if not ledger_snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = ledger_snap.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id and ledger.get("customer_id") != g.user_id:
            raise KhataError("Not your ledger", 403)
        vendor_id = ledger.get("vendor_id")
        customer_id = ledger.get("customer_id")

        order_snaps = {}
        for s in tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("khata_ledger_id", "==", clean_ledger_id))):
            order_snaps[s.id] = s
        for s in tx.get(
            col(CUSTOMER_ORDERS)
            .where(filter=FieldFilter("vendor_id", "==", vendor_id))
            .where(filter=FieldFilter("customer_id", "==", customer_id))
        ):
            if s.id not in order_snaps:
                d = s.to_dict() or {}
                if d.get("payment_method") in {"khata", "credit"} or d.get("khata_credited_paise"):
                    order_snaps[s.id] = s

        txn_snaps = list(
            tx.get(col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", clean_ledger_id)))
        )
        unpaid_orders = []
        orders_by_id = {}
        for oid, s in sorted(order_snaps.items(), key=lambda item: (item[1].to_dict() or {}).get("created_at") or ""):
            o = s.to_dict() or {}
            if o.get("status") in {"cancelled", "rejected", "removed"}:
                continue
            orders_by_id[oid] = (s.reference, o)
            _, _, rem = _order_outstanding_paise(o)
            if rem > 0 and o.get("payment_status") != "paid":
                unpaid_orders.append((oid, rem))

        unlinked_txns = []
        txns_by_id = {}
        for ts in sorted(txn_snaps, key=lambda item: (item.to_dict() or {}).get("created_at") or ""):
            t = ts.to_dict() or {}
            txns_by_id[ts.id] = (ts.reference, t)
            if t.get("status") != "confirmed" or t.get("type") not in {"debit", "settlement"}:
                continue
            if not _extract_txn_order_allocations_paise(t):
                amt_p = _money_paise(t.get("amount", 0), allow_zero=True)
                if amt_p > 0:
                    unlinked_txns.append((ts.id, amt_p))

        txn_allocs, order_deltas, ambiguous = find_unambiguous_reconciliations(
            unpaid_orders,
            unlinked_txns,
        )
        timestamp = now_iso()
        for tid, alloc_map in txn_allocs.items():
            t_ref, _ = txns_by_id[tid]
            sorted_oids = sorted(alloc_map)
            tx.set(t_ref, {
                "order_id": sorted_oids[0] if len(sorted_oids) == 1 else None,
                "order_ids": sorted_oids,
                "order_allocations": {oid: p / 100 for oid, p in sorted(alloc_map.items())},
                "allocation_status": "multi_order" if len(sorted_oids) > 1 else "linked",
                "reconciled_at": timestamp,
            }, merge=True)

        reconciled_orders = []
        for oid, delta in order_deltas.items():
            o_ref, o_data = orders_by_id[oid]
            total_p, paid_p, _ = _order_outstanding_paise(o_data)
            new_paid = paid_p + delta
            new_due = max(total_p - new_paid, 0)
            tx.update(o_ref, legacy_patch(o_data, {
                "partial_amount_paid": new_paid / 100,
                "due_amount": new_due / 100,
                "payment_status": "paid" if new_due == 0 else "partially_paid",
                "khata_last_payment_status": "fully_settled" if new_due == 0 else "partially_settled",
                "updated_at": timestamp,
            }))
            reconciled_orders.append({"order_id": oid, "allocated_amount": delta / 100, "due_amount": new_due / 100})

        if reconciled_orders:
            tx.set(audit_ref, {
                "action": "khata_ledger_reconciled",
                "ledger_id": clean_ledger_id,
                "actor_id": g.user_id,
                "reconciled_orders": reconciled_orders,
                "ambiguous_unlinked_transactions": ambiguous,
                "created_at": timestamp,
            })

        total_due_after = sum(
            max(
                _order_outstanding_paise(o)[2] - order_deltas.get(oid, 0),
                0,
            )
            for oid, (_, o) in orders_by_id.items()
        )
        return {
            "ok": True,
            "ledger_id": clean_ledger_id,
            "ledger_balance": float(ledger.get("balance") or 0),
            "orders_outstanding_total": total_due_after / 100,
            "reconciled_orders": reconciled_orders,
            "ambiguous_unlinked_transactions": ambiguous,
        }

    return jsonify(_reconcile(db().transaction()))


@khata_bp.post("/khata/ledgers/<ledger_id>/preview-allocation")
@require_role("vendor", "customer", "service")
def preview_khata_allocation(ledger_id):
    """Server-authoritative FIFO / specific / equal-split allocation preview in integer paise."""
    clean_ledger_id = _identifier(ledger_id, "ledger_id")
    ledger = _owned_ledger(clean_ledger_id)
    payload = _payload()
    amount_paise = _money_paise(payload.get("amount"), allow_zero=True)
    allocation_mode = (payload.get("allocation_mode") or "fifo").strip().lower()
    if allocation_mode not in {"fifo", "equal", "specific", "unlinked"}:
        raise KhataError("Unsupported allocation_mode")
    is_vendor = ledger.get("vendor_id") == g.user_id

    txns = [
        to_dict(d)
        for d in col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", clean_ledger_id)).stream()
    ]
    pending_by_order = {}
    pending_total_paise = 0
    for t in txns:
        if t.get("status") != "pending" or t.get("type") not in {"debit", "settlement"}:
            continue
        pending_total_paise += _money_paise(t.get("amount", 0), allow_zero=True)
        for oid, p in _extract_txn_order_allocations_paise(t).items():
            pending_by_order[oid] = pending_by_order.get(oid, 0) + p

    canonical = _canonical_khata_orders(clean_ledger_id, ledger.get("vendor_id"), ledger.get("customer_id"))
    orders_outstanding_paise = 0
    eligible_orders = []
    order_lookup = {}
    for oid, _, o_data in canonical:
        total_p, paid_p, rem_p = _order_outstanding_paise(o_data)
        orders_outstanding_paise += rem_p
        avail_p = max(rem_p - (pending_by_order.get(oid, 0) if not is_vendor else 0), 0)
        if avail_p > 0 and o_data.get("payment_status") != "paid":
            eligible_orders.append((oid, avail_p))
            order_lookup[oid] = (o_data, total_p, paid_p, rem_p, avail_p)

    eligible_total_paise = sum(due for _, due in eligible_orders)
    balance_paise = _signed_paise(ledger.get("balance", 0))
    existing_advance_paise = abs(min(balance_paise, 0))
    prior_payable_paise = max(balance_paise, 0)

    alloc_map = {}
    if amount_paise > 0 and allocation_mode != "unlinked":
        if allocation_mode == "specific":
            target_oid = _identifier(payload.get("order_id"), "order_id")
            if target_oid in order_lookup:
                due_p = order_lookup[target_oid][4]
                take = min(amount_paise, due_p)
                if take > 0:
                    alloc_map[target_oid] = take
        elif allocation_mode == "equal":
            raw_ids = payload.get("order_ids")
            selected = (
                [(oid, order_lookup[oid][4]) for oid in raw_ids if oid in order_lookup]
                if isinstance(raw_ids, list) and raw_ids
                else eligible_orders
            )
            if selected:
                cap = sum(d for _, d in selected)
                capped_amt = min(amount_paise, cap)
                if capped_amt > 0:
                    alloc_map = allocate_equal_paise(capped_amt, selected)
        else:
            alloc_map, _ = allocate_fifo_with_excess_paise(amount_paise, eligible_orders)

    allocated_paise = sum(alloc_map.values())
    remainder_paise = max(amount_paise - allocated_paise, 0)
    pending_offset = pending_total_paise if not is_vendor else 0
    non_order_headroom_paise = max(prior_payable_paise - allocated_paise - pending_offset, 0)
    applied_non_order_paise = min(non_order_headroom_paise, remainder_paise)
    new_advance_paise = max(remainder_paise - applied_non_order_paise, 0)

    preview_lines = []
    for oid, alloc_p in alloc_map.items():
        o_data, total_p, paid_p, rem_p, _ = order_lookup[oid]
        preview_lines.append({
            "order_id": oid,
            "order_reference": o_data.get("order_reference") or oid,
            "item_name": o_data.get("item_name") or o_data.get("product_name") or "Order",
            "order_total": total_p / 100,
            "current_due": rem_p / 100,
            "allocated_amount": alloc_p / 100,
            "remaining_due": max(rem_p - alloc_p, 0) / 100,
        })

    unallocatable_reason = None
    if not is_vendor and orders_outstanding_paise > eligible_total_paise:
        blocked_p = orders_outstanding_paise - eligible_total_paise
        unallocatable_reason = (
            f"INR {blocked_p / 100:.2f} of order dues is covered by pending payment approval request(s)."
        )

    return jsonify({
        "ledger_id": clean_ledger_id,
        "orders_outstanding_total": orders_outstanding_paise / 100,
        "eligible_orders_total": eligible_total_paise / 100,
        "pending_requests_total": pending_total_paise / 100,
        "non_order_dues_total": max(prior_payable_paise - eligible_total_paise, 0) / 100,
        "existing_advance_credit": existing_advance_paise / 100,
        "payment_amount": amount_paise / 100,
        "allocated_to_orders_total": allocated_paise / 100,
        "applied_to_non_order_dues_total": applied_non_order_paise / 100,
        "new_advance_credit": new_advance_paise / 100,
        "remaining_order_dues_total": max(orders_outstanding_paise - allocated_paise, 0) / 100,
        "resulting_ledger_balance": (balance_paise - amount_paise) / 100,
        "order_allocations": preview_lines,
        "unallocatable_reason": unallocatable_reason,
    })


@khata_bp.post("/khata/ledgers/<ledger_id>/transactions/<transaction_id>/reconcile")
@require_role("vendor")
def reconcile_khata_transaction(ledger_id, transaction_id):
    """Auditable manual reconciliation of an unlinked confirmed payment to order(s) without changing ledger balance."""
    clean_ledger_id = _identifier(ledger_id, "ledger_id")
    clean_txn_id = _identifier(transaction_id, "transaction_id")
    payload = _payload()
    ledger_ref = doc(KHATA_LEDGERS, clean_ledger_id)
    txn_ref = doc(KHATA_TRANSACTIONS, clean_txn_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def _reconcile_one(tx):
        ledger_snap = ledger_ref.get(transaction=tx)
        if not ledger_snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = ledger_snap.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Only the ledger vendor can reconcile transactions", 403)
        txn_snap = txn_ref.get(transaction=tx)
        if not txn_snap.exists:
            raise KhataError("Transaction not found", 404)
        txn = txn_snap.to_dict() or {}
        if txn.get("ledger_id") != clean_ledger_id:
            raise KhataError("Transaction does not belong to this ledger", 403)
        if txn.get("status") != "confirmed" or txn.get("type") not in {"debit", "settlement"}:
            raise KhataError("Only confirmed payment transactions can be reconciled", 409)
        existing_allocs = _extract_txn_order_allocations_paise(txn)
        if existing_allocs:
            return {"ok": True, "already_reconciled": True, "transaction_id": clean_txn_id, "order_allocations": txn.get("order_allocations", {})}

        amt_p = _money_paise(txn.get("amount"))
        requested_allocs = _parse_request_order_allocations_paise(payload, amt_p)
        canonical = _canonical_khata_orders(clean_ledger_id, ledger.get("vendor_id"), ledger.get("customer_id"), tx=tx)
        orders_by_id = {oid: (snap.reference, o_data) for oid, snap, o_data in canonical}

        if requested_allocs is not None:
            alloc_map = requested_allocs
        else:
            unpaid = []
            for oid, _, o_data in canonical:
                _, _, rem_p = _order_outstanding_paise(o_data)
                if rem_p > 0 and o_data.get("payment_status") != "paid":
                    unpaid.append((oid, rem_p))
            alloc_map, _ = allocate_fifo_with_excess_paise(amt_p, unpaid)
            if not alloc_map:
                raise KhataError("No eligible unpaid orders to reconcile against", 409)

        order_targets = []
        for oid, alloc_p in sorted(alloc_map.items()):
            if oid not in orders_by_id:
                raise KhataError(f"Order {oid} does not belong to this Khata ledger", 403)
            o_ref, o_data = orders_by_id[oid]
            total_p, paid_p, rem_p = _order_outstanding_paise(o_data)
            if alloc_p > rem_p:
                raise KhataError(f"Allocation exceeds order {oid} outstanding balance", 409)
            order_targets.append((oid, o_ref, o_data, total_p, paid_p, alloc_p))

        timestamp = now_iso()
        sorted_oids = sorted(alloc_map)
        alloc_sum_p = sum(alloc_map.values())
        excess_p = max(amt_p - alloc_sum_p, 0)
        tx.set(txn_ref, {
            "order_id": sorted_oids[0] if len(sorted_oids) == 1 else None,
            "order_ids": sorted_oids,
            "order_allocations": {oid: p / 100 for oid, p in sorted(alloc_map.items())},
            "allocated_amount": alloc_sum_p / 100,
            "excess_amount": excess_p / 100,
            "is_advance_credit": excess_p > 0,
            "allocation_status": (
                "allocated_with_advance"
                if excess_p > 0
                else ("multi_order" if len(sorted_oids) > 1 else "linked")
            ),
            "reconciled_at": timestamp,
            "reconciled_by": g.user_id,
        }, merge=True)

        reconciled_orders = []
        for oid, o_ref, o_data, total_p, paid_p, alloc_p in order_targets:
            new_paid = paid_p + alloc_p
            new_due = max(total_p - new_paid, 0)
            tx.update(o_ref, legacy_patch(o_data, {
                "partial_amount_paid": new_paid / 100,
                "due_amount": new_due / 100,
                "payment_status": "paid" if new_due == 0 else "partially_paid",
                "khata_last_payment_status": "fully_settled" if new_due == 0 else "partially_settled",
                "updated_at": timestamp,
            }))
            reconciled_orders.append({"order_id": oid, "allocated_amount": alloc_p / 100, "due_amount": new_due / 100})

        tx.set(audit_ref, {
            "action": "khata_transaction_reconciled",
            "ledger_id": clean_ledger_id,
            "transaction_id": clean_txn_id,
            "actor_id": g.user_id,
            "reconciled_orders": reconciled_orders,
            "created_at": timestamp,
        })
        return {
            "ok": True,
            "already_reconciled": False,
            "transaction_id": clean_txn_id,
            "allocated_amount": alloc_sum_p / 100,
            "excess_amount": excess_p / 100,
            "reconciled_orders": reconciled_orders,
        }

    return jsonify(_reconcile_one(db().transaction()))


@khata_bp.get("/khata/receipts/<receipt_id>")
@require_role("vendor", "customer", "service")
def get_khata_receipt(receipt_id):
    clean_id = _identifier(receipt_id, "receipt_id")
    ref = doc(KHATA_TRANSACTIONS, clean_id)
    snap = ref.get()
    if not snap.exists:
        query = col(KHATA_TRANSACTIONS).where(filter=FieldFilter("receipt_number", "==", clean_id)).limit(1).stream()
        snap = next(iter(query), None)
    if snap is None or not snap.exists:
        raise KhataError("Receipt not found", 404)
    data = snap.to_dict() or {}
    if g.user_id not in {data.get("vendor_id"), data.get("customer_id")}:
        raise KhataError("Not your receipt", 403)
    res = to_dict(snap)
    res["id"] = snap.id
    return jsonify(res)


@khata_bp.put("/khata/ledgers/<ledger_id>/limit")
@require_role("vendor")
def set_ledger_limit(ledger_id):
    clean_id = _identifier(ledger_id, "ledger_id")
    payload = _payload()
    raw_limit = payload.get("credit_limit")
    limit_paise = _money_paise(raw_limit, allow_zero=True) if raw_limit is not None else None
    ledger_ref = doc(KHATA_LEDGERS, clean_id)

    @firestore.transactional
    def _update(transaction):
        snap = ledger_ref.get(transaction=transaction)
        if not snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = snap.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Only the ledger vendor can configure credit limit", 403)
        balance = _signed_paise(ledger.get("balance", 0))
        if limit_paise is not None and limit_paise < balance:
            raise KhataError("Credit limit cannot be less than current outstanding balance", 409)
        timestamp = now_iso()
        next_limit = (limit_paise / 100) if limit_paise is not None else None
        transaction.set(ledger_ref, {"credit_limit": next_limit, "updated_at": timestamp}, merge=True)
        return {**ledger, "uid": clean_id, "credit_limit": next_limit, "updated_at": timestamp}

    return jsonify(_update(db().transaction()))


@khata_bp.post("/khata/ledgers/<ledger_id>/limit-requests")
@require_role("customer", "vendor", "service")
def request_khata_limit_increase(ledger_id):
    clean_id = _identifier(ledger_id, "ledger_id")
    payload = _payload()
    additional_paise = _money_paise(payload.get("requested_additional_amount"))
    reason = _text(payload.get("reason"), "reason", 500)
    raw_key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key")
    if raw_key is not None:
        if not isinstance(raw_key, str) or not raw_key.strip() or len(raw_key) > 200:
            raise KhataError("Invalid idempotency key")
        digest = hashlib.sha256(f"{clean_id}:{g.user_id}:{raw_key.strip()}".encode()).hexdigest()[:32]
        req_ref = doc("khata_limit_requests", f"limreq_{digest}")
    else:
        req_ref = col("khata_limit_requests").document()
    ledger_ref = doc(KHATA_LEDGERS, clean_id)
    notif_ref = col(NOTIFICATIONS).document()

    @firestore.transactional
    def _create_req(transaction):
        snap = ledger_ref.get(transaction=transaction)
        if not snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = snap.to_dict() or {}
        if ledger.get("customer_id") != g.user_id:
            raise KhataError("Only the ledger customer can request additional Khata limit", 403)
        if ledger.get("status") != "active":
            raise KhataError("This ledger is not active", 409)
        if ledger.get("credit_limit") is None:
            raise KhataError("This ledger has no credit limit configured", 409)
        _parties_txn(transaction, ledger.get("vendor_id"), ledger.get("customer_id"))
        current_limit_paise = _money_paise(ledger["credit_limit"], allow_zero=True)
        proposed_limit_paise = current_limit_paise + additional_paise
        if proposed_limit_paise > _MAX_PAISE:
            raise KhataError("Requested Khata limit exceeds supported limit", 422)
        prev = req_ref.get(transaction=transaction)
        if prev.exists:
            existing = prev.to_dict() or {}
            if (
                existing.get("ledger_id") != clean_id
                or existing.get("customer_id") != g.user_id
                or _money_paise(existing.get("requested_additional_amount"), allow_zero=False) != additional_paise
                or (existing.get("reason") or "") != reason
            ):
                raise KhataError("Idempotency key already used for a different limit request", 409)
            return {**existing, "uid": req_ref.id}, 200, None
        timestamp = now_iso()
        data = {
            "request_id": req_ref.id,
            "ledger_id": clean_id,
            "vendor_id": ledger.get("vendor_id"),
            "customer_id": g.user_id,
            "customer_name": ledger.get("customer_name"),
            "current_limit": current_limit_paise / 100,
            "requested_additional_amount": additional_paise / 100,
            "proposed_limit": proposed_limit_paise / 100,
            "reason": reason,
            "status": "pending",
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        transaction.set(req_ref, data)
        event = notification_data(
            ledger["vendor_id"],
            "khata_limit_request",
            "Khata limit increase requested",
            f"{ledger.get('customer_name') or 'Customer'} requested INR {additional_paise / 100:.2f} additional Khata limit.",
            req_ref.id,
        )
        transaction.set(notif_ref, event)
        return {**data, "uid": req_ref.id}, 201, event

    body, status, event = _create_req(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(body), status


@khata_bp.get("/khata/ledgers/<ledger_id>/limit-requests")
@require_role("vendor", "customer", "service")
def list_ledger_limit_requests(ledger_id):
    _owned_ledger(ledger_id)
    items = [
        to_dict(d)
        for d in col("khata_limit_requests").where(filter=FieldFilter("ledger_id", "==", ledger_id)).stream()
    ]
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return jsonify(items)


@khata_bp.get("/vendors/khata/limit-requests")
@require_role("vendor")
def list_vendor_limit_requests():
    status_filter = request.args.get("status")
    items = []
    for d in col("khata_limit_requests").where(filter=FieldFilter("vendor_id", "==", g.user_id)).stream():
        item = to_dict(d)
        if status_filter and item.get("status") != status_filter:
            continue
        items.append(item)
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return jsonify(items)


@khata_bp.post("/vendors/khata/limit-requests/<request_id>/decision")
@require_role("vendor")
def decide_khata_limit_request(request_id):
    clean_req_id = _identifier(request_id, "request_id")
    payload = _payload()
    decision = payload.get("decision")
    if decision not in {"accepted", "rejected"}:
        raise KhataError("decision must be 'accepted' or 'rejected'")
    reason = _text(payload.get("reason"), "reason", 500)
    has_approved_override = "approved_additional_amount" in payload and payload.get("approved_additional_amount") is not None
    approved_override_paise = _money_paise(payload.get("approved_additional_amount")) if has_approved_override else None
    req_ref = doc("khata_limit_requests", clean_req_id)
    notif_ref = col(NOTIFICATIONS).document()
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def _decide(transaction):
        req_snap = req_ref.get(transaction=transaction)
        if not req_snap.exists:
            raise KhataError("Khata limit request not found", 404)
        req_data = req_snap.to_dict() or {}
        if req_data.get("vendor_id") != g.user_id:
            raise KhataError("Not your Khata limit request", 403)
        ledger_ref = doc(KHATA_LEDGERS, req_data["ledger_id"])
        ledger_snap = ledger_ref.get(transaction=transaction)
        if not ledger_snap.exists:
            raise KhataError("Ledger not found", 404)
        ledger = ledger_snap.to_dict() or {}
        if ledger.get("vendor_id") != g.user_id:
            raise KhataError("Not your ledger", 403)
        current_status = req_data.get("status")
        if current_status == decision:
            if (
                decision == "accepted"
                and approved_override_paise is not None
                and _money_paise(req_data.get("approved_additional_amount", 0), allow_zero=True) != approved_override_paise
            ):
                raise KhataError("Khata limit request already accepted with a different amount", 409)
            return {**req_data, "uid": clean_req_id}, 200, None
        if current_status != "pending":
            raise KhataError(f"Khata limit request already {current_status}", 409)

        timestamp = now_iso()
        if decision == "rejected":
            changes = {
                "status": "rejected",
                "approved_additional_amount": 0.0,
                "decision_reason": reason,
                "reviewed_by": g.user_id,
                "reviewed_at": timestamp,
                "updated_at": timestamp,
            }
            transaction.update(req_ref, changes)
            event = notification_data(
                req_data["customer_id"],
                "khata_limit_rejected",
                "Khata limit request declined",
                "Your request for additional Khata limit was declined.",
                clean_req_id,
            )
            transaction.set(notif_ref, event)
            return {**req_data, **changes, "uid": clean_req_id}, 200, event

        requested_paise = _money_paise(req_data.get("requested_additional_amount"))
        approved_paise = approved_override_paise if approved_override_paise is not None else requested_paise
        if approved_paise > requested_paise:
            raise KhataError("Approved amount cannot exceed requested additional amount")
        current_limit_paise = _money_paise(ledger.get("credit_limit", 0), allow_zero=True)
        new_limit_paise = current_limit_paise + approved_paise
        if new_limit_paise > _MAX_PAISE:
            raise KhataError("Approved Khata limit exceeds supported limit", 409)
        transaction.set(ledger_ref, {"credit_limit": new_limit_paise / 100, "updated_at": timestamp}, merge=True)
        changes = {
            "status": "accepted",
            "approved_additional_amount": approved_paise / 100,
            "previous_limit": current_limit_paise / 100,
            "new_limit": new_limit_paise / 100,
            "decision_reason": reason,
            "reviewed_by": g.user_id,
            "reviewed_at": timestamp,
            "updated_at": timestamp,
        }
        transaction.update(req_ref, changes)
        transaction.set(audit_ref, {
            "action": "khata_limit_request_accepted",
            "request_id": clean_req_id,
            "ledger_id": req_data["ledger_id"],
            "vendor_id": g.user_id,
            "customer_id": req_data["customer_id"],
            "previous_limit": current_limit_paise / 100,
            "approved_additional_amount": approved_paise / 100,
            "new_limit": new_limit_paise / 100,
            "reviewed_by": g.user_id,
            "created_at": timestamp,
        })
        event = notification_data(
            req_data["customer_id"],
            "khata_limit_accepted",
            "Khata limit increased",
            f"Your Khata limit was increased by INR {approved_paise / 100:.2f}.",
            clean_req_id,
        )
        transaction.set(notif_ref, event)
        return {**req_data, **changes, "uid": clean_req_id}, 200, event

    body, status, event = _decide(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(body), status
