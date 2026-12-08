"""Authoritative maintenance-mode state, schedule transitions, and idempotent notifications."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from firebase_admin import firestore

import db as _db_module
from db import APP_SETTINGS, NOTIFICATIONS, USERS, now_iso
from notification_delivery import deliver_push, notification_data

DEFAULT_TITLE = "Scheduled Maintenance"
DEFAULT_MESSAGE = "LocalShop is currently undergoing maintenance. We will be back shortly."
DEFAULT_TIMEZONE = "Asia/Kolkata"
ALLOWED_AUDIENCES = {"all_users", "all_customers"}
ELIGIBLE_ROLES = {"customer", "vendor", "service"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_timezone(tz_name: str | None = None) -> ZoneInfo:
    name = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def parse_utc(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def format_local_time(dt: datetime | None, tz_name: str = DEFAULT_TIMEZONE) -> str:
    if dt is None:
        return "soon"
    local_dt = dt.astimezone(resolve_timezone(tz_name))
    return local_dt.strftime("%d %b %Y, %I:%M %p %Z")


def format_local_window(
    starts_at: datetime | None,
    ends_at: datetime | None,
    tz_name: str = DEFAULT_TIMEZONE,
) -> str:
    tz = resolve_timezone(tz_name)
    if starts_at is None and ends_at is None:
        return "the scheduled window"
    if starts_at is not None and ends_at is not None:
        s_local = starts_at.astimezone(tz)
        e_local = ends_at.astimezone(tz)
        if s_local.date() == e_local.date():
            return (
                f"{s_local.strftime('%d %b %Y')} from "
                f"{s_local.strftime('%I:%M %p')} to {e_local.strftime('%I:%M %p %Z')}"
            )
        return f"{format_local_time(starts_at, tz_name)} to {format_local_time(ends_at, tz_name)}"
    if starts_at is not None:
        return format_local_time(starts_at, tz_name)
    return f"until {format_local_time(ends_at, tz_name)}"


def evaluate_maintenance_state(raw: dict | None, now: datetime | None = None) -> dict:
    """Compute authoritative maintenance status from stored config and server UTC time."""
    now = now or utc_now()
    data = dict(raw or {})
    manual_enabled = bool(data.get("maintenance_mode") is True)
    starts_at = parse_utc(data.get("starts_at"))
    ends_at = parse_utc(data.get("ends_at"))
    valid_schedule = bool(starts_at is not None and ends_at is not None and ends_at > starts_at)

    if manual_enabled and (ends_at is None or now < ends_at):
        status = "active"
        is_active = True
    elif valid_schedule and starts_at is not None and ends_at is not None:
        if now < starts_at:
            status = "scheduled"
            is_active = False
        elif now < ends_at:
            status = "active"
            is_active = True
        else:
            status = "completed"
            is_active = False
    elif manual_enabled and ends_at is not None and now >= ends_at:
        status = "completed"
        is_active = False
    else:
        status = "disabled"
        is_active = False

    title = (data.get("title") or "").strip() or DEFAULT_TITLE
    message = (data.get("message") or "").strip() or DEFAULT_MESSAGE
    reason = (data.get("reason") or "").strip() or None
    instructions = (data.get("instructions") or "").strip() or None
    event_id = (data.get("event_id") or "").strip() or None
    tz_name = (data.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE

    return {
        "maintenance_mode": is_active,
        "enabled": manual_enabled,
        "status": status,
        "is_active": is_active,
        "title": title,
        "message": message,
        "reason": reason,
        "instructions": instructions,
        "starts_at": starts_at.isoformat() if starts_at else None,
        "ends_at": ends_at.isoformat() if ends_at else None,
        "expected_end_at": ends_at.isoformat() if ends_at else None,
        "has_end_time": ends_at is not None,
        "timezone": tz_name,
        "server_time": now.isoformat(),
        "event_id": event_id,
        "audience": data.get("audience") or "all_users",
        "updated_at": data.get("updated_at"),
        "updated_by": data.get("updated_by"),
        "updated_by_email": data.get("updated_by_email"),
        "notification_status": {
            "advance": {
                "sent": bool(data.get("advance_notification_sent_at") and data.get("advance_notification_event_id") == event_id),
                "sent_at": data.get("advance_notification_sent_at"),
                "event_id": data.get("advance_notification_event_id"),
                "audience": data.get("advance_notification_audience"),
                "count": int(data.get("advance_notification_count") or 0),
                "fcm_attempted": int(data.get("advance_notification_fcm_attempted") or 0),
                "fcm_sent": int(data.get("advance_notification_fcm_sent") or 0),
                "failed": int(data.get("advance_notification_failed") or 0),
            },
            "start": {
                "sent": bool(data.get("start_notification_sent_at") and data.get("start_notification_event_id") == event_id),
                "sent_at": data.get("start_notification_sent_at"),
                "event_id": data.get("start_notification_event_id"),
                "count": int(data.get("start_notification_count") or 0),
                "fcm_attempted": int(data.get("start_notification_fcm_attempted") or 0),
                "fcm_sent": int(data.get("start_notification_fcm_sent") or 0),
                "failed": int(data.get("start_notification_failed") or 0),
            },
            "end": {
                "sent": bool(data.get("end_notification_sent_at") and data.get("end_notification_event_id") == event_id),
                "sent_at": data.get("end_notification_sent_at"),
                "event_id": data.get("end_notification_event_id"),
                "count": int(data.get("end_notification_count") or 0),
                "fcm_attempted": int(data.get("end_notification_fcm_attempted") or 0),
                "fcm_sent": int(data.get("end_notification_fcm_sent") or 0),
                "failed": int(data.get("end_notification_failed") or 0),
            },
        },
    }


def public_maintenance_payload(state: dict) -> dict:
    """Return customer-safe public maintenance status without admin metadata."""
    payload = {
        "maintenance_mode": bool(state.get("is_active")),
        "status": state.get("status", "disabled"),
        "title": state.get("title") or DEFAULT_TITLE,
        "message": state.get("message") or DEFAULT_MESSAGE,
        "reason": state.get("reason"),
        "instructions": state.get("instructions"),
        "starts_at": state.get("starts_at"),
        "ends_at": state.get("ends_at"),
        "expected_end_at": state.get("expected_end_at"),
        "has_end_time": bool(state.get("has_end_time")),
        "timezone": state.get("timezone") or DEFAULT_TIMEZONE,
        "server_time": state.get("server_time") or now_iso(),
    }
    if state.get("is_active"):
        payload["code"] = "MAINTENANCE_MODE_ACTIVE"
    return payload


def _target_users(audience: str, *, col_lookup=None) -> list[tuple[str, dict]]:
    col_fn = col_lookup or _db_module.col
    roles = {"customer"} if audience == "all_customers" else ELIGIBLE_ROLES
    seen_ids: set[str] = set()
    targets: list[tuple[str, dict]] = []
    for snap in col_fn(USERS).stream():
        if snap.id in seen_ids:
            continue
        user = snap.to_dict() or {}
        if user.get("is_suspended") or user.get("is_deleted") or user.get("deleted_at"):
            continue
        if user.get("role") not in roles:
            continue
        if user.get("notifications_enabled") is False or user.get("maintenance_notifications_enabled") is False:
            continue
        seen_ids.add(snap.id)
        targets.append((snap.id, user))
    return targets


def dispatch_maintenance_notifications(
    *,
    kind: str,
    event_id: str,
    title: str,
    body: str,
    audience: str = "all_users",
    extra: dict | None = None,
    lookup=None,
    col_lookup=None,
) -> dict:
    """Idempotently persist inbox notifications and attempt FCM push for eligible users."""
    doc_fn = lookup or _db_module.doc
    targets = _target_users(
        audience if audience in ALLOWED_AUDIENCES else "all_users",
        col_lookup=col_lookup,
    )
    created_count = 0
    fcm_attempted = 0
    fcm_sent = 0
    failed_count = 0
    for uid, user in targets:
        notif_id = f"maint_{kind}_{event_id}_{uid}"
        ref = doc_fn(NOTIFICATIONS, notif_id)
        try:
            snap = ref.get()
            if snap.exists:
                continue
            workspace = "vendor" if user.get("role") == "vendor" else "customer"
            event = notification_data(
                uid,
                f"maintenance_{kind}",
                title,
                body,
                event_id,
                workspace_type=workspace,
            )
            if extra:
                event.update(extra)
            ref.set(event)
            created_count += 1
            push_res = deliver_push(event, lookup=doc_fn)
            if isinstance(push_res, dict):
                fcm_attempted += int(push_res.get("attempted") or 0)
                fcm_sent += int(push_res.get("sent") or 0)
                failed_count += int(push_res.get("failed") or 0)
        except Exception:
            failed_count += 1
    return {
        "created": created_count,
        "fcm_attempted": fcm_attempted,
        "fcm_sent": fcm_sent,
        "failed": failed_count,
    }


def _claim_transition(
    kind: str,
    event_id: str,
    *,
    set_maintenance_mode: bool | None = None,
    lookup=None,
    db_lookup=None,
) -> bool:
    """Atomically claim an advance, start, or end transition once per event_id."""
    doc_fn = lookup or _db_module.doc
    db_fn = db_lookup or _db_module.db
    ref = doc_fn(APP_SETTINGS, "config")
    field_event = f"{kind}_notification_event_id"
    field_at = f"{kind}_notification_sent_at"

    @firestore.transactional
    def claim(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            return False
        data = snap.to_dict() or {}
        if data.get("event_id") != event_id:
            return False
        if data.get(field_event) == event_id:
            return False
        patch = {field_event: event_id, field_at: now_iso()}
        if set_maintenance_mode is not None:
            patch["maintenance_mode"] = set_maintenance_mode
        tx.set(ref, patch, merge=True)
        return True

    return claim(db_fn().transaction())


def sync_maintenance_transitions(
    now: datetime | None = None,
    *,
    lookup=None,
    col_lookup=None,
    db_lookup=None,
) -> dict:
    """Read maintenance config, apply due scheduled/start/end transitions once, and return state."""
    now = now or utc_now()
    doc_fn = lookup or _db_module.doc
    ref = doc_fn(APP_SETTINGS, "config")
    snap = ref.get()
    if not snap.exists:
        return evaluate_maintenance_state({}, now=now)
    raw = snap.to_dict() or {}
    state = evaluate_maintenance_state(raw, now=now)
    event_id = state.get("event_id")
    if not event_id:
        return state

    audience = state.get("audience") or "all_users"
    tz_name = state.get("timezone") or DEFAULT_TIMEZONE
    start_dt = parse_utc(state.get("starts_at"))
    end_dt = parse_utc(state.get("ends_at"))

    if state["status"] == "scheduled" and raw.get("advance_notification_event_id") != event_id:
        if _claim_transition("advance", event_id, lookup=doc_fn, db_lookup=db_lookup):
            window_label = format_local_window(start_dt, end_dt, tz_name)
            reason_note = f" ({state['reason']})" if state.get("reason") else ""
            stats = dispatch_maintenance_notifications(
                kind="scheduled",
                event_id=event_id,
                title=f"Upcoming Maintenance: {state['title']}",
                body=(
                    f"Scheduled maintenance{reason_note}: LocalShop will be temporarily unavailable on "
                    f"{window_label}. Please complete pending activities beforehand."
                ),
                audience=audience,
                extra={"deep_link": "/maintenance", "maintenance_status": "scheduled"},
                lookup=doc_fn,
                col_lookup=col_lookup,
            )
            ref.set(
                {
                    "advance_notification_audience": audience,
                    "advance_notification_count": stats["created"],
                    "advance_notification_fcm_attempted": stats["fcm_attempted"],
                    "advance_notification_fcm_sent": stats["fcm_sent"],
                    "advance_notification_failed": stats["failed"],
                },
                merge=True,
            )
            snap = ref.get()
            state = evaluate_maintenance_state(snap.to_dict() or {}, now=now)

    elif state["status"] == "active" and raw.get("start_notification_event_id") != event_id:
        if _claim_transition("start", event_id, set_maintenance_mode=True, lookup=doc_fn, db_lookup=db_lookup):
            end_note = (
                f" Expected reopening: {format_local_time(end_dt, tz_name)}."
                if end_dt
                else ""
            )
            stats = dispatch_maintenance_notifications(
                kind="start",
                event_id=event_id,
                title=f"Maintenance Started: {state['title']}",
                body=f"{state['message']}{end_note}",
                audience=audience,
                extra={"deep_link": "/maintenance", "maintenance_status": "active"},
                lookup=doc_fn,
                col_lookup=col_lookup,
            )
            ref.set(
                {
                    "start_notification_count": stats["created"],
                    "start_notification_fcm_attempted": stats["fcm_attempted"],
                    "start_notification_fcm_sent": stats["fcm_sent"],
                    "start_notification_failed": stats["failed"],
                },
                merge=True,
            )
            snap = ref.get()
            state = evaluate_maintenance_state(snap.to_dict() or {}, now=now)

    elif (
        state["status"] in {"completed", "disabled"}
        and (
            raw.get("start_notification_event_id") == event_id
            or raw.get("maintenance_mode") is True
            or raw.get("end_pending_for_event_id") == event_id
        )
        and raw.get("end_notification_event_id") != event_id
    ):
        if _claim_transition("end", event_id, set_maintenance_mode=False, lookup=doc_fn, db_lookup=db_lookup):
            stats = dispatch_maintenance_notifications(
                kind="end",
                event_id=event_id,
                title="LocalShop is back online",
                body="LocalShop is back online. You can now continue shopping and using our services.",
                audience=audience,
                extra={"deep_link": "/", "maintenance_status": "completed"},
                lookup=doc_fn,
                col_lookup=col_lookup,
            )
            ref.set(
                {
                    "end_pending_for_event_id": None,
                    "end_notification_count": stats["created"],
                    "end_notification_fcm_attempted": stats["fcm_attempted"],
                    "end_notification_fcm_sent": stats["fcm_sent"],
                    "end_notification_failed": stats["failed"],
                },
                merge=True,
            )
            snap = ref.get()
            state = evaluate_maintenance_state(snap.to_dict() or {}, now=now)

    return state


def extend_maintenance_window(
    minutes: int = 30,
    *,
    idempotency_key: str | None = None,
    actor_id: str = "",
    actor_email: str = "",
    now: datetime | None = None,
    lookup=None,
    col_lookup=None,
    db_lookup=None,
) -> tuple[dict, dict, bool]:
    """Atomically extend active maintenance end time by `minutes` without resetting start or event_id."""
    if minutes < 1 or minutes > 1440:
        raise ValueError("Extension minutes must be between 1 and 1440")
    now = now or utc_now()
    doc_fn = lookup or _db_module.doc
    db_fn = db_lookup or _db_module.db
    ref = doc_fn(APP_SETTINGS, "config")
    key = (idempotency_key or "").strip()

    @firestore.transactional
    def txn_extend(tx):
        snap = ref.get(transaction=tx)
        existing = snap.to_dict() or {} if snap.exists else {}
        before = evaluate_maintenance_state(existing, now=now)
        if not before["is_active"]:
            raise RuntimeError("Maintenance is not currently active")
        used_keys = list(existing.get("extend_keys") or [])
        if key and key in used_keys:
            return before, False
        current_end = parse_utc(existing.get("ends_at"))
        base_end = max(current_end, now) if current_end is not None else now
        new_end = base_end + timedelta(minutes=minutes)
        if key:
            used_keys.append(key)
            used_keys = used_keys[-20:]
        patch = {
            "maintenance_mode": True,
            "enabled": True,
            "ends_at": new_end.isoformat(),
            "extend_keys": used_keys,
            "updated_at": now.isoformat(),
            "updated_by": actor_id,
            "updated_by_email": actor_email,
        }
        tx.set(ref, patch, merge=True)
        return before, True

    before_state, applied = txn_extend(db_fn().transaction())
    after_state = sync_maintenance_transitions(
        now=now,
        lookup=doc_fn,
        col_lookup=col_lookup,
        db_lookup=db_fn,
    )
    return before_state, after_state, applied


def end_maintenance_window(
    *,
    actor_id: str = "",
    actor_email: str = "",
    now: datetime | None = None,
    lookup=None,
    col_lookup=None,
    db_lookup=None,
) -> tuple[dict, dict, bool]:
    """Immediately and completely end active or scheduled maintenance."""
    now = now or utc_now()
    doc_fn = lookup or _db_module.doc
    db_fn = db_lookup or _db_module.db
    ref = doc_fn(APP_SETTINGS, "config")

    @firestore.transactional
    def txn_end(tx):
        snap = ref.get(transaction=tx)
        existing = snap.to_dict() or {} if snap.exists else {}
        before = evaluate_maintenance_state(existing, now=now)
        was_active_or_scheduled = before["is_active"] or before["status"] == "scheduled"
        event_id = (existing.get("event_id") or "").strip() or new_event_id()
        patch = {
            "maintenance_mode": False,
            "enabled": False,
            "starts_at": None,
            "ends_at": None,
            "expected_end_at": None,
            "extend_keys": [],
            "event_id": event_id,
            "updated_at": now.isoformat(),
            "updated_by": actor_id,
            "updated_by_email": actor_email,
        }
        if before["is_active"] and existing.get("end_notification_event_id") != event_id:
            patch["end_pending_for_event_id"] = event_id
        tx.set(ref, patch, merge=True)
        return before, was_active_or_scheduled

    before_state, changed = txn_end(db_fn().transaction())
    after_state = sync_maintenance_transitions(
        now=now,
        lookup=doc_fn,
        col_lookup=col_lookup,
        db_lookup=db_fn,
    )
    return before_state, after_state, changed


def new_event_id() -> str:
    return uuid.uuid4().hex[:12]
