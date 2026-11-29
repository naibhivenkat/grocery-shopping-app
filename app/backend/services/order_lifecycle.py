"""Pure lifecycle projection and legacy-write reconciliation.

The caller must use a current order snapshot and include the returned fields in
its existing transaction. This module neither performs writes nor grants access.
"""

from copy import deepcopy

_STATUS_STAGE = {
    "pending": "placed", "confirmed": "accepted", "accepted": "accepted",
    "packed": "ready", "delivered": "delivered", "completed": "delivered",
    "cancelled": "cancelled", "rejected": "rejected", "removed": "removed",
}
_RANK = {"placed": 0, "accepted": 1, "preparing": 2, "ready": 3}
_ACTIONS = {"placed": "accept", "accepted": "start_preparing", "preparing": "mark_ready"}
_TRANSITIONS = {
    "accept": ("placed", "accepted", "confirmed"),
    "start_preparing": ("accepted", "preparing", "confirmed"),
    "mark_ready": ("preparing", "ready", "packed"),
}


def project(order):
    """Return lifecycle facts, without writing a projection to old orders."""
    lifecycle = order.get("lifecycle")
    if isinstance(lifecycle, dict):
        return deepcopy(lifecycle)
    return {"version": 2, "stage": _STATUS_STAGE.get(order.get("status"), "unknown"),
            "revision": 0, "provenance": "legacy_unknown"}


def native_lifecycle():
    return {"version": 2, "stage": "placed", "revision": 0, "provenance": "native"}


def legacy_patch(order, changes):
    """Reconcile one effective legacy order write against its current snapshot.

    The caller coalesces multiple writes to the same identity within a commit.
    Missing lifecycle is deliberately not migrated. Preserve unknown fields and
    intermediate progress when an old status is less specific.
    """
    if not isinstance(order.get("lifecycle"), dict):
        return dict(changes)
    lifecycle = deepcopy(order["lifecycle"])
    revision = lifecycle.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Invalid lifecycle revision")
    lifecycle["revision"] = revision + 1
    if "status" in changes:
        mapped = _STATUS_STAGE.get(changes["status"])
        old = lifecycle.get("stage")
        if mapped and (mapped not in _RANK or old not in _RANK or _RANK[mapped] > _RANK[old]):
            lifecycle["stage"] = mapped
    return {**changes, "lifecycle": lifecycle}


def correction_patch(order, target_status, changes):
    """Apply an authorized backward status correction and reconcile lifecycle."""
    if not isinstance(order.get("lifecycle"), dict):
        return dict(changes)
    lifecycle = deepcopy(order["lifecycle"])
    revision = lifecycle.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Invalid lifecycle revision")
    mapped = _STATUS_STAGE.get(target_status)
    if mapped not in _RANK:
        raise ValueError("Target status cannot be corrected in lifecycle")
    lifecycle["stage"] = mapped
    lifecycle["revision"] = revision + 1
    return {**changes, "lifecycle": lifecycle}


def action_for(order):
    return _ACTIONS.get(project(order).get("stage"))


def transition(lifecycle, action):
    """Return the new snapshot and legacy status, or reject a skipped action."""
    spec = _TRANSITIONS.get(action)
    if not spec or lifecycle.get("stage") != spec[0]:
        raise ValueError("Order lifecycle transition is not allowed")
    revision = lifecycle.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Invalid lifecycle revision")
    updated = deepcopy(lifecycle)
    updated.update(stage=spec[1], revision=revision + 1)
    return updated, spec[2]


def normalize_financials(order: dict) -> dict:
    """Normalize financial and payment fields for authoritative representation.

    Guarantees consistent payment status across all customer, vendor, and invoice endpoints:
    - `total_price`: float (total payable in INR)
    - `partial_amount_paid`: float (amount actually paid in INR)
    - `due_amount`: float (outstanding amount in INR)
    - `payment_status`: 'paid' | 'partially_paid' | 'pending'

    Strict reconciliation rules:
    - Fully paid: due_amount <= 0.005 -> payment_status = 'paid', due_amount = 0.0
    - Partially paid: due_amount > 0.005 and partial_amount_paid > 0.005 -> payment_status = 'partially_paid'
    - Unpaid: partial_amount_paid <= 0.005 and due_amount > 0.005 -> payment_status = 'pending'
    - Zero-value orders (total_price <= 0.005):
        if payment_exempt is True or raw payment_status == 'paid':
            payment_status = 'paid', due_amount = 0.0, partial_amount_paid = 0.0
        else:
            payment_status = raw payment_status or 'pending', due_amount = 0.0, partial_amount_paid = 0.0
    - Legacy 'paid' records with explicit positive due_amount are normalized to 'partially_paid'.
    - Legacy 'paid' records without explicit due or paid amounts are treated as fully paid.
    """
    if not isinstance(order, dict):
        return order
    res = dict(order)

    # 1. Total payable in paise
    raw_total = res.get("total_price")
    if raw_total is None:
        raw_total = res.get("total_paise", 0) / 100 if "total_paise" in res else res.get("total", 0)
    try:
        total_paise = max(0, round(float(raw_total or 0) * 100))
    except (ValueError, TypeError):
        total_paise = 0

    # 2. Paid amount in paise
    raw_paid = res.get("partial_amount_paid")
    if raw_paid is None:
        raw_paid = res.get("paid_amount")
    has_explicit_paid = raw_paid is not None
    try:
        paid_paise = max(0, round(float(raw_paid or 0) * 100)) if has_explicit_paid else 0
    except (ValueError, TypeError):
        paid_paise = 0

    # 3. Due amount in paise
    raw_due = res.get("due_amount")
    has_explicit_due = raw_due is not None
    try:
        due_paise = max(0, round(float(raw_due or 0) * 100)) if has_explicit_due else None
    except (ValueError, TypeError):
        due_paise = None

    raw_status = (str(res.get("payment_status") or "")).strip().lower()
    is_exempt = res.get("payment_exempt") is True

    # 4. Authoritative reconciliation
    if is_exempt or total_paise == 0:
        paid_paise = 0
        due_paise = 0
        payment_status = "paid" if (is_exempt or raw_status == "paid") else (raw_status or "pending")
    else:
        # Legacy record with raw_status == "paid" and no explicit due/paid fields:
        if raw_status == "paid" and not has_explicit_due and not has_explicit_paid:
            paid_paise = total_paise
            due_paise = 0
            payment_status = "paid"
        else:
            if due_paise is not None:
                if not has_explicit_paid:
                    paid_paise = max(0, total_paise - due_paise)
            else:
                due_paise = max(0, total_paise - paid_paise)

            if due_paise <= 0:
                payment_status = "paid"
                due_paise = 0
                if paid_paise < total_paise:
                    paid_paise = total_paise
            elif paid_paise > 0 and due_paise > 0:
                payment_status = "partially_paid"
                if total_paise >= paid_paise and abs(total_paise - (paid_paise + due_paise)) > 0:
                    due_paise = total_paise - paid_paise
            else:
                payment_status = "pending"
                paid_paise = 0
                due_paise = total_paise

    res["total_price"] = total_paise / 100
    res["partial_amount_paid"] = paid_paise / 100
    res["due_amount"] = due_paise / 100
    res["payment_status"] = payment_status
    return res
