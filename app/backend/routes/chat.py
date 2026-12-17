"""Private customer/shop/provider chat with atomic messages and notifications."""
import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter
from auth_utils import require_role
from db import CHAT_ROOMS, MESSAGES, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from routes.khata import KhataError, _khata_error, _payload, _identifier, _text
from notification_delivery import notification_data, deliver_push

chat_bp = Blueprint("chat", __name__)
chat_bp.register_error_handler(KhataError, _khata_error)
_ROOM_FIELDS = {
    "uid", "customer_id", "vendor_id", "order_id", "shop_id", "order_reference",
    "customer_name", "vendor_name", "last_message", "last_message_at", "created_at",
    "customer_unread_count", "vendor_unread_count",
}
_MESSAGE_FIELDS = {
    "uid", "chat_room_id", "order_id", "sender_id", "text",
    "attachment_url", "attachment_type", "attachment_name",
    "status", "delivered_at", "read_at", "created_at",
}
_ORDER_CHAT_DAILY_LIMIT = 20


def _room_identifier(value):
    # Legacy room IDs concatenate two account IDs and can exceed 200 chars.
    if not isinstance(value, str) or not value or "/" in value or len(value) > 500:
        raise KhataError("room_id must be a valid identifier")
    return value


def _public(snapshot, fields):
    return {key: value for key, value in to_dict(snapshot).items() if key in fields}


def _parties(room, tx=None):
    if room.get("customer_id") == room.get("vendor_id"):
        raise KhataError("A chat requires two different participants")
    parties = []
    # Every ordinary account can buy; customer accounts can also activate a
    # provider capability without changing their primary account role.
    for field, roles in (("customer_id", {"customer", "vendor", "service"}), ("vendor_id", {"vendor", "service", "customer"})):
        identifier = _identifier(room.get(field), field)
        snap = doc(USERS, identifier).get(transaction=tx) if tx else doc(USERS, identifier).get()
        data = snap.to_dict() or {}
        if not snap.exists or data.get("role") not in roles or data.get("is_suspended"):
            raise KhataError("Chat participant is unavailable", 403)
        if field == "vendor_id" and data.get("role") == "customer":
            profile = doc("provider_profiles", identifier).get(transaction=tx) if tx else doc("provider_profiles", identifier).get()
            if not profile.exists or (profile.to_dict() or {}).get("is_active") is False:
                raise KhataError("Provider capability is unavailable", 403)
        parties.append(data)
    return parties


def _owned_room(room_id, tx=None):
    ref = doc(CHAT_ROOMS, _room_identifier(room_id))
    snap = ref.get(transaction=tx) if tx else ref.get()
    if not snap.exists:
        raise KhataError("Chat room not found", 404)
    room = snap.to_dict() or {}
    if g.user_id not in {room.get("customer_id"), room.get("vendor_id")}:
        raise KhataError("Not a participant", 403)
    _parties(room, tx)
    return ref, snap


@chat_bp.get("/chat/rooms")
@require_role("customer", "vendor", "service")
def list_rooms():
    fields = ("vendor_id", "customer_id")
    selected = {}
    for field in fields:
        for snap in col(CHAT_ROOMS).where(filter=FieldFilter(field, "==", g.user_id)).stream():
            try:
                _parties(snap.to_dict() or {})
            except KhataError:
                continue
            selected[snap.id] = _public(snap, _ROOM_FIELDS)
    rooms = list(selected.values())
    rooms.sort(key=lambda item: item.get("last_message_at") or item.get("created_at") or "", reverse=True)
    return jsonify(rooms)


@chat_bp.post("/chat/rooms")
@require_role("customer", "vendor", "service")
def get_or_create_room():
    payload = _payload()
    raw_order_id = payload.get("order_id")
    order_id = _identifier(raw_order_id, "order_id") if raw_order_id else None
    raw_shop_id = payload.get("shop_id")
    shop_id = _identifier(raw_shop_id, "shop_id") if raw_shop_id else None

    if order_id:
        from db import CUSTOMER_ORDERS
        order_snap = doc(CUSTOMER_ORDERS, order_id).get()
        if not order_snap.exists:
            raise KhataError("Order not found", 404)
        order_data = order_snap.to_dict() or {}
        customer_id = _identifier(order_data.get("customer_id"), "customer_id")
        vendor_id = _identifier(order_data.get("vendor_id"), "vendor_id")
        if g.user_id not in {customer_id, vendor_id}:
            raise KhataError("Not authorized for this order chat", 403)
        shop_id = shop_id or order_data.get("shop_id") or vendor_id
        order_reference = order_data.get("order_reference")
        ref = doc(CHAT_ROOMS, f"{customer_id}__{vendor_id}__{order_id}")
    else:
        vendor_id = _identifier(payload.get("vendor_id"), "vendor_id")
        customer_id = g.user_id
        order_reference = None
        ref = doc(CHAT_ROOMS, f"{customer_id}__{vendor_id}")

    @firestore.transactional
    def create(tx):
        snap = ref.get(transaction=tx)
        room = {"customer_id": customer_id, "vendor_id": vendor_id}
        if order_id:
            room["order_id"] = order_id
        if shop_id:
            room["shop_id"] = shop_id
        customer, vendor = _parties(room, tx)
        if snap.exists:
            saved = snap.to_dict() or {}
            if saved.get("customer_id") != customer_id or saved.get("vendor_id") != vendor_id:
                raise KhataError("Chat room participants do not match", 409)
            if order_id and saved.get("order_id") != order_id:
                raise KhataError("Chat room order does not match", 409)
            return {key: value for key, value in {**saved, "uid": ref.id}.items() if key in _ROOM_FIELDS}
        data = {
            **room,
            "order_reference": order_reference,
            "customer_name": customer.get("full_name") or customer.get("username"),
            "vendor_name": vendor.get("shop_name") or vendor.get("full_name"),
            "last_message": None,
            "last_message_at": None,
            "customer_unread_count": 0,
            "vendor_unread_count": 0,
            "created_at": now_iso(),
        }
        tx.set(ref, data)
        return {key: value for key, value in {**data, "uid": ref.id}.items() if key in _ROOM_FIELDS}
    return jsonify(create(db().transaction()))


@chat_bp.get("/chat/rooms/<room_id>/messages")
@require_role("customer", "vendor", "service")
def list_messages(room_id):
    _owned_room(room_id)
    query = col(MESSAGES).where(filter=FieldFilter("chat_room_id", "==", room_id))
    messages = []
    for snap in query.stream():
        raw = snap.to_dict() or {}
        if g.user_id in (raw.get("deleted_for") or []):
            continue
        messages.append(_public(snap, _MESSAGE_FIELDS))
    messages.sort(key=lambda item: item.get("created_at") or "")
    return jsonify(messages)


@chat_bp.post("/chat/rooms/<room_id>/read")
@require_role("customer", "vendor", "service")
def mark_room_read(room_id):
    room_id = _room_identifier(room_id)
    room_ref, room_snap = _owned_room(room_id)
    room = room_snap.to_dict() or {}
    unread_field = "customer_unread_count" if g.user_id == room.get("customer_id") else "vendor_unread_count"
    read_ts = now_iso()

    @firestore.transactional
    def mark(tx):
        msg_snaps = list(tx.get(col(MESSAGES).where(filter=FieldFilter("chat_room_id", "==", room_id))))
        marked = 0
        for snap in msg_snaps:
            m = snap.to_dict() or {}
            if m.get("sender_id") != g.user_id and not m.get("read_at"):
                tx.update(snap.reference, {"status": "read", "read_at": read_ts})
                marked += 1
        tx.update(room_ref, {unread_field: 0})
        return {"marked_read": marked, "read_at": read_ts}

    return jsonify(mark(db().transaction()))


@chat_bp.delete("/chat/rooms/<room_id>/messages/<message_id>")
@require_role("customer", "vendor", "service")
def delete_message_for_me(room_id, message_id):
    room_id = _room_identifier(room_id)
    message_id = _identifier(message_id, "message_id")
    _owned_room(room_id)
    msg_ref = doc(MESSAGES, message_id)

    @firestore.transactional
    def soft_delete(tx):
        snap = msg_ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Message not found", 404)
        m = snap.to_dict() or {}
        if m.get("chat_room_id") != room_id:
            raise KhataError("Message does not belong to this room", 403)
        deleted_for = list(m.get("deleted_for") or [])
        if g.user_id not in deleted_for:
            deleted_for.append(g.user_id)
            tx.update(msg_ref, {"deleted_for": deleted_for, "updated_at": now_iso()})
        return {"deleted": True, "uid": message_id}

    return jsonify(soft_delete(db().transaction()))


@chat_bp.post("/chat/rooms/<room_id>/messages")
@require_role("customer", "vendor", "service")
def send_message(room_id):
    payload = _payload()
    text = _text(payload.get("text"), "text", 4000) if payload.get("text") is not None else ""
    attachment_url = (payload.get("attachment_url") or "").strip() or None
    attachment_type = (payload.get("attachment_type") or "").strip().lower() or None
    attachment_name = _text(payload.get("attachment_name"), "attachment_name", 200) if payload.get("attachment_name") else None

    if attachment_url is not None:
        if not attachment_url.startswith("https://") or len(attachment_url) > 2048:
            raise KhataError("attachment_url must be a valid HTTPS URL", 422)
        if attachment_type not in {"image", "file"}:
            attachment_type = "image"
    if not text and not attachment_url:
        raise KhataError("text is required")

    room_id = _room_identifier(room_id)
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key")
    if key is not None:
        key = _text(key, "idempotency_key", 200)
        if not key:
            raise KhataError("idempotency_key must not be empty")
        identifier = "message_" + hashlib.sha256(json.dumps([room_id, g.user_id, key]).encode()).hexdigest()
        msg_ref = doc(MESSAGES, identifier)
    else:
        msg_ref = col(MESSAGES).document()
    notification_ref = col(NOTIFICATIONS).document()
    day = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()

    @firestore.transactional
    def send(tx):
        room_ref, room_snap = _owned_room(room_id, tx)
        room = room_snap.to_dict() or {}
        room_order_id = room.get("order_id")
        if room_order_id:
            quota_key = hashlib.sha256(json.dumps([g.user_id, day, room_order_id]).encode()).hexdigest()
            limit = _ORDER_CHAT_DAILY_LIMIT
        else:
            quota_key = hashlib.sha256(json.dumps([g.user_id, day]).encode()).hexdigest()
            limit = 3
        quota_ref = doc("chat_daily_usage", quota_key)

        previous = msg_ref.get(transaction=tx)
        if previous.exists:
            data = previous.to_dict() or {}
            if (
                data.get("text") != text
                or data.get("attachment_url") != attachment_url
                or data.get("sender_id") != g.user_id
                or data.get("chat_room_id") != room_id
            ):
                raise KhataError("Idempotency key belongs to a different message", 409)
            return _public(previous, _MESSAGE_FIELDS), 200, None
        count = 0
        as_customer = g.user_id == room["customer_id"]
        if as_customer:
            quota = quota_ref.get(transaction=tx)
            count = (quota.to_dict() or {}).get("count", 0)
            if type(count) is not int or count < 0:
                raise KhataError("Message allowance needs reconciliation", 409)
            if count >= limit:
                raise KhataError(
                    f"Customer message limit reached ({limit} messages per day)", 429
                )
        recipient = room["vendor_id"] if as_customer else room["customer_id"]
        recipient_ws = "vendor" if as_customer else "customer"
        recipient_unread_field = "vendor_unread_count" if as_customer else "customer_unread_count"
        recipient_unread = int(room.get(recipient_unread_field) or 0) + 1
        timestamp = now_iso()
        preview = text or (f"[{attachment_type or 'attachment'}]" if attachment_url else "")
        data = {
            "chat_room_id": room_id,
            "order_id": room_order_id,
            "sender_id": g.user_id,
            "text": text,
            "attachment_url": attachment_url,
            "attachment_type": attachment_type,
            "attachment_name": attachment_name,
            "status": "delivered",
            "delivered_at": timestamp,
            "read_at": None,
            "created_at": timestamp,
        }
        event = notification_data(
            recipient, "chat_message", "New message", preview[:140], room_id, workspace_type=recipient_ws
        )
        tx.set(msg_ref, data)
        tx.update(room_ref, {
            "last_message": preview,
            "last_message_at": timestamp,
            recipient_unread_field: recipient_unread,
        })
        tx.set(notification_ref, event)
        if as_customer:
            tx.set(quota_ref, {
                "user_id": g.user_id,
                "day": day,
                "order_id": room_order_id,
                "count": count + 1,
                "updated_at": timestamp,
            })
        return {key: value for key, value in {**data, "uid": msg_ref.id}.items() if key in _MESSAGE_FIELDS}, 201, event
    body, status, event = send(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body), status
