"""Private customer/shop/provider chat with atomic messages and notifications."""
import hashlib
import io
import json
import os
import re
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from firebase_admin import firestore, storage
from flask import Blueprint, Response, current_app, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter
from PIL import Image, UnidentifiedImageError
from auth_utils import require_role
from db import CHAT_ROOMS, MESSAGES, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from routes.khata import KhataError, _khata_error, _payload, _identifier, _text
from notification_delivery import notification_data, deliver_push

chat_bp = Blueprint("chat", __name__)
chat_bp.register_error_handler(KhataError, _khata_error)
CHAT_ATTACHMENTS = "chat_attachments"
MAX_CHAT_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_CHAT_ATTACHMENT_REQUEST_BYTES = MAX_CHAT_ATTACHMENT_BYTES + 64 * 1024

_DOC_TYPES = {
    "pdf": {"mimes": {"application/pdf"}, "canonical": "application/pdf"},
    "doc": {"mimes": {"application/msword", "application/octet-stream"}, "canonical": "application/msword"},
    "docx": {
        "mimes": {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/octet-stream",
            "application/zip",
        },
        "canonical": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    },
    "xls": {"mimes": {"application/vnd.ms-excel", "application/octet-stream"}, "canonical": "application/vnd.ms-excel"},
    "xlsx": {
        "mimes": {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/octet-stream",
            "application/zip",
        },
        "canonical": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    },
    "txt": {"mimes": {"text/plain", "application/octet-stream"}, "canonical": "text/plain"},
    "csv": {"mimes": {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"}, "canonical": "text/csv"},
}
_IMG_EXTS = {
    "jpg": ("JPEG", "image/jpeg"),
    "jpeg": ("JPEG", "image/jpeg"),
    "png": ("PNG", "image/png"),
    "webp": ("WEBP", "image/webp"),
}

_ROOM_FIELDS = {
    "uid", "customer_id", "vendor_id", "order_id", "shop_id", "order_reference",
    "customer_name", "vendor_name", "last_message", "last_message_at", "created_at",
    "customer_unread_count", "vendor_unread_count",
}
_MESSAGE_FIELDS = {
    "uid", "chat_room_id", "order_id", "sender_id", "text",
    "attachment_url", "attachment_type", "attachment_name",
    "attachment_size", "attachment_mime",
    "status", "delivered_at", "read_at", "created_at",
}
def _env_limit(name, default):
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


_ORDER_CHAT_DAILY_LIMIT = _env_limit("CHAT_CUSTOMER_ORDER_DAILY_LIMIT", 20)
_VENDOR_CHAT_DAILY_LIMIT = _env_limit("CHAT_VENDOR_DAILY_LIMIT", 50)
_GENERAL_CHAT_DAILY_LIMIT = _env_limit("CHAT_GENERAL_DAILY_LIMIT", 3)


def _quota_spec(room, user_id, day, room_id):
    as_customer = user_id == room.get("customer_id")
    room_order_id = room.get("order_id")
    if as_customer:
        if room_order_id:
            key_parts = [user_id, day, room_order_id]
            limit = _ORDER_CHAT_DAILY_LIMIT
        else:
            key_parts = [user_id, day]
            limit = _GENERAL_CHAT_DAILY_LIMIT
        role_label = "customer"
    else:
        key_parts = [user_id, day, "vendor"]
        limit = _VENDOR_CHAT_DAILY_LIMIT
        role_label = "vendor"
    quota_key = hashlib.sha256(json.dumps(key_parts).encode()).hexdigest()
    return as_customer, role_label, quota_key, limit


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


def _validate_chat_attachment(raw, filename, declared_mime):
    if not raw:
        raise KhataError("Attachment file is empty", 422)
    if len(raw) > MAX_CHAT_ATTACHMENT_BYTES:
        raise KhataError("Attachment exceeds 10 MiB limit", 413)
    base = os.path.basename((filename or "").strip())
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    safe_base = re.sub(r"[^A-Za-z0-9._ -]", "_", base)[:160] or (f"attachment.{ext}" if ext else "attachment.bin")
    mime = (declared_mime or "").split(";")[0].strip().lower()

    if ext in _IMG_EXTS:
        expected_fmt, canonical_mime = _IMG_EXTS[ext]
        if mime and mime not in {canonical_mime, "image/jpg", "application/octet-stream"}:
            raise KhataError("Image MIME type does not match extension", 415)
        try:
            with Image.open(io.BytesIO(raw)) as img:
                if img.format != expected_fmt:
                    raise KhataError("Image content does not match its extension", 415)
                img.verify()
        except (UnidentifiedImageError, OSError, ValueError):
            raise KhataError("Invalid image attachment", 415) from None
        return safe_base, canonical_mime, "image"

    if ext not in _DOC_TYPES:
        raise KhataError("Unsupported file type. Allowed: PDF, DOC, DOCX, XLS, XLSX, TXT, CSV, JPG, PNG, WEBP", 415)
    spec = _DOC_TYPES[ext]
    if mime and mime not in spec["mimes"]:
        raise KhataError("File MIME type does not match its extension", 415)

    if ext == "pdf":
        if not raw.startswith(b"%PDF-"):
            raise KhataError("Invalid PDF file signature", 415)
    elif ext in {"docx", "xlsx"}:
        if not (raw.startswith(b"PK\x03\x04") or raw.startswith(b"PK\x05\x06")):
            raise KhataError(f"Invalid {ext.upper()} archive signature", 415)
    elif ext in {"doc", "xls"}:
        if not raw.startswith(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"):
            raise KhataError(f"Invalid {ext.upper()} document signature", 415)
    elif ext in {"txt", "csv"}:
        if b"\x00" in raw:
            raise KhataError(f"Binary content is not allowed in {ext.upper()} files", 415)
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            raise KhataError(f"{ext.upper()} file must be valid UTF-8 text", 415) from None
    return safe_base, spec["canonical"], "file"


@chat_bp.post("/chat/rooms/<room_id>/attachments")
@require_role("customer", "vendor", "service")
def upload_chat_attachment(room_id):
    room_id = _room_identifier(room_id)
    _owned_room(room_id)
    if request.mimetype != "multipart/form-data":
        raise KhataError("Use multipart/form-data with one file field named file", 415)
    if request.content_length is not None and request.content_length > MAX_CHAT_ATTACHMENT_REQUEST_BYTES:
        raise KhataError("Attachment upload exceeds 10 MiB limit", 413)
    if set(request.files) != {"file"} or len(request.files.getlist("file")) != 1:
        raise KhataError("Provide exactly one file field named file", 422)
    upload = request.files["file"]
    try:
        raw = upload.stream.read(MAX_CHAT_ATTACHMENT_BYTES + 1)
    finally:
        upload.close()
    safe_name, canonical_mime, att_type = _validate_chat_attachment(
        raw, upload.filename, upload.mimetype
    )
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip()
    if not bucket_name or "/" in bucket_name or ":" in bucket_name:
        raise KhataError("Attachment storage is not configured", 503)
    attachment_id = f"att_{uuid.uuid4().hex}"
    ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else "bin"
    storage_path = f"chat_attachments/{room_id}/{attachment_id}.{ext}"
    try:
        bucket = storage.bucket(name=bucket_name)
        blob = bucket.blob(storage_path)
        blob.metadata = {"room_id": room_id, "uploader_id": g.user_id}
        blob.cache_control = "private, max-age=300"
        blob.upload_from_string(raw, content_type=canonical_mime, if_generation_match=0, timeout=30)
    except Exception:
        current_app.logger.warning("Chat attachment upload failed", exc_info=False)
        raise KhataError("Attachment storage is temporarily unavailable", 503) from None

    created_at = now_iso()
    attachment_url = f"/chat/rooms/{room_id}/attachments/{attachment_id}"
    doc(CHAT_ATTACHMENTS, attachment_id).set({
        "uid": attachment_id,
        "chat_room_id": room_id,
        "uploader_id": g.user_id,
        "storage_path": storage_path,
        "filename": safe_name,
        "content_type": canonical_mime,
        "size_bytes": len(raw),
        "attachment_type": att_type,
        "created_at": created_at,
    })
    return jsonify({
        "attachment_id": attachment_id,
        "attachment_url": attachment_url,
        "attachment_type": att_type,
        "attachment_name": safe_name,
        "attachment_mime": canonical_mime,
        "attachment_size": len(raw),
    }), 201


@chat_bp.get("/chat/rooms/<room_id>/attachments/<attachment_id>")
@require_role("customer", "vendor", "service")
def download_chat_attachment(room_id, attachment_id):
    room_id = _room_identifier(room_id)
    attachment_id = _identifier(attachment_id, "attachment_id")
    _owned_room(room_id)
    snap = doc(CHAT_ATTACHMENTS, attachment_id).get()
    if not snap.exists:
        raise KhataError("Attachment not found", 404)
    meta = snap.to_dict() or {}
    if meta.get("chat_room_id") != room_id:
        raise KhataError("Attachment does not belong to this room", 403)
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET", "").strip()
    if not bucket_name or "/" in bucket_name or ":" in bucket_name:
        raise KhataError("Attachment storage is not configured", 503)
    try:
        raw = storage.bucket(name=bucket_name).blob(meta["storage_path"]).download_as_bytes(timeout=30)
    except Exception:
        current_app.logger.warning("Chat attachment download failed", exc_info=False)
        raise KhataError("Attachment could not be retrieved", 503) from None
    safe_name = re.sub(r'["\\\r\n]', "_", str(meta.get("filename") or "attachment"))[:160]
    return Response(
        raw,
        mimetype=meta.get("content_type") or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        },
    )


@chat_bp.get("/chat/rooms/<room_id>/quota")
@require_role("customer", "vendor", "service")
def get_room_quota(room_id):
    room_id = _room_identifier(room_id)
    _, room_snap = _owned_room(room_id)
    room = room_snap.to_dict() or {}
    day = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    _, role_label, quota_key, limit = _quota_spec(room, g.user_id, day, room_id)
    quota_snap = doc("chat_daily_usage", quota_key).get()
    used = int((quota_snap.to_dict() or {}).get("count", 0)) if quota_snap.exists else 0
    return jsonify({
        "role": role_label,
        "limit": limit,
        "used": max(0, used),
        "remaining": max(0, limit - max(0, used)),
        "day": day,
        "order_id": room.get("order_id"),
    })


@chat_bp.post("/chat/rooms/<room_id>/messages")
@require_role("customer", "vendor", "service")
def send_message(room_id):
    payload = _payload()
    text = _text(payload.get("text"), "text", 4000) if payload.get("text") is not None else ""
    attachment_url = (payload.get("attachment_url") or "").strip() or None
    attachment_type = (payload.get("attachment_type") or "").strip().lower() or None
    attachment_name = _text(payload.get("attachment_name"), "attachment_name", 200) if payload.get("attachment_name") else None
    attachment_mime = _text(payload.get("attachment_mime"), "attachment_mime", 150) if payload.get("attachment_mime") else None
    attachment_size = payload.get("attachment_size")
    if attachment_size is not None:
        if isinstance(attachment_size, bool) or not isinstance(attachment_size, int) or attachment_size < 0:
            raise KhataError("attachment_size must be a nonnegative integer", 422)

    room_id = _room_identifier(room_id)
    if attachment_url is not None:
        valid_private_prefix = f"/chat/rooms/{room_id}/attachments/"
        is_https = attachment_url.startswith("https://")
        is_private = attachment_url.startswith(valid_private_prefix) and ".." not in attachment_url
        if (not is_https and not is_private) or len(attachment_url) > 2048:
            raise KhataError("attachment_url must be a valid HTTPS URL or room attachment path", 422)
        if attachment_type not in {"image", "file"}:
            attachment_type = "file" if is_private else "image"
    if not text and not attachment_url:
        raise KhataError("text is required")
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
        as_customer, role_label, quota_key, limit = _quota_spec(room, g.user_id, day, room_id)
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
        quota = quota_ref.get(transaction=tx)
        count = (quota.to_dict() or {}).get("count", 0)
        if type(count) is not int or count < 0:
            raise KhataError("Message allowance needs reconciliation", 409)
        if count >= limit:
            who = "Customer" if as_customer else "Vendor"
            raise KhataError(
                f"{who} message limit reached ({limit} messages per day)", 429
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
            "attachment_size": attachment_size,
            "attachment_mime": attachment_mime,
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
        tx.set(quota_ref, {
            "user_id": g.user_id,
            "role": role_label,
            "day": day,
            "order_id": room_order_id if as_customer else None,
            "count": count + 1,
            "updated_at": timestamp,
        })
        payload_out = {key: value for key, value in {**data, "uid": msg_ref.id}.items() if key in _MESSAGE_FIELDS}
        payload_out["quota"] = {
            "role": role_label,
            "limit": limit,
            "used": count + 1,
            "remaining": max(0, limit - (count + 1)),
        }
        return payload_out, 201, event
    body, status, event = send(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body), status
