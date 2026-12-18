"""`/vendors/*` endpoints consumed by `VendorRemoteDataSource`."""

import hashlib
import math

from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_role
from db import AUDIT_LOGS, CUSTOMER_ORDERS, SHOP_ITEMS, USERS, NOTIFICATIONS, KHATA_LEDGERS, KHATA_TRANSACTIONS, col, db, doc, now_iso, to_dict
from routes.khata import KhataError, _MAX_PAISE, _khata_error, _name, _parties_txn, _payload, _identifier, _text, _money_paise, lookup_ledger_txn
from notification_delivery import notification_data, deliver_push
from routes.measurement import FIELDS as UNIT_FIELDS, metadata, explicit, acknowledge, quantity_label
from routes.order_amendments import guard_order_mutation, cash_collection_plan
from services.order_lifecycle import action_for, correction_patch, legacy_patch, normalize_financials, project, transition
import subscription_service as subscriptions
from routes.subscriptions import subscription_error


vendors_bp = Blueprint("vendors", __name__)
vendors_bp.register_error_handler(KhataError, _khata_error)
vendors_bp.register_error_handler(subscriptions.SubscriptionError, subscription_error)


def _stock(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        raise KhataError("Stock must be a nonnegative whole number")
    number = int(value)
    if not 0 <= number <= 10_000_000:
        raise KhataError("Stock must be between 0 and 10000000")
    return number


def _item_patch(payload, creating=False):
    allowed = {
        "name", "description", "price", "category", "stock_quantity",
        "track_stock", "image_urls", "is_available", "low_stock_threshold",
    } | UNIT_FIELDS
    if set(payload) - allowed:
        raise KhataError("Unsupported item fields")
    if not payload:
        raise KhataError("Item fields required")
    data = {}
    if creating and set(payload) & UNIT_FIELDS:
        data.update(metadata(payload))
    elif not creating:
        data.update({key: payload[key] for key in UNIT_FIELDS if key in payload})
    for field, limit in (("name", 200), ("description", 4000), ("category", 200)):
        if field in payload or creating:
            data[field] = _text(payload.get(field), field, limit)
            if field == "name" and not data[field]:
                raise KhataError("name is required")
    if "price" in payload or creating:
        data["price"] = _money_paise(payload.get("price")) / 100

    if "track_stock" in payload:
        if not isinstance(payload["track_stock"], bool):
            raise KhataError("track_stock must be boolean")
        track_stock = payload["track_stock"]
        data["track_stock"] = track_stock
        if not track_stock:
            if payload.get("stock_quantity") is not None:
                raise KhataError("Cannot set stock_quantity when track_stock is false")
            data["stock_quantity"] = None
        else:
            if "stock_quantity" in payload or creating:
                data["stock_quantity"] = _stock(payload.get("stock_quantity", 0))
    else:
        if "stock_quantity" in payload and payload.get("stock_quantity") is None:
            data["track_stock"] = False
            data["stock_quantity"] = None
        elif "stock_quantity" in payload or creating:
            data["stock_quantity"] = _stock(payload.get("stock_quantity", 0))
            if creating:
                data["track_stock"] = True

    if "low_stock_threshold" in payload:
        if payload.get("low_stock_threshold") is None:
            data["low_stock_threshold"] = None
        else:
            data["low_stock_threshold"] = _stock(payload.get("low_stock_threshold"))

    if "is_available" in payload:
        if not isinstance(payload["is_available"], bool):
            raise KhataError("is_available must be boolean")
        data["is_available"] = payload["is_available"]
    elif "stock_quantity" in data:
        data["is_available"] = True if data["stock_quantity"] is None else (data["stock_quantity"] > 0)
    if "image_urls" in payload or creating:
        urls = payload.get("image_urls", [])
        if not isinstance(urls, list) or len(urls) > 10 or any(not isinstance(url, str) or len(url) > 2048 or not url.startswith(("https://", "http://")) for url in urls):
            raise KhataError("image_urls must contain at most 10 HTTP image URLs")
        data["image_urls"] = urls
    return data


def _vendor_profile_fields():
    snap = doc(USERS, g.user_id).get()
    if not snap.exists:
        return {}
    data = snap.to_dict() or {}
    return {
        "vendor_id": g.user_id,
        "vendor_name": data.get("shop_name") or data.get("full_name"),
        "vendor_owner_name": data.get("full_name"),
        "vendor_phone": data.get("phone"),
        "vendor_email": data.get("email"),
        "vendor_latitude": data.get("latitude"),
        "vendor_longitude": data.get("longitude"),
        "vendor_shop_description": data.get("shop_address"),
        "vendor_address_details": data.get("shop_address_details"),
        "city_id": data.get("city_id"),
    }


@vendors_bp.get("/vendors/items")
@require_role("vendor")
def list_items():
    query = col(SHOP_ITEMS).where(
        filter=FieldFilter("vendor_id", "==", g.user_id)
    )
    return jsonify([to_dict(d) for d in query.stream()])


@vendors_bp.post("/vendors/items")
@require_role("vendor")
def add_item():
    data = _item_patch(_payload(), creating=True)
    if data.get("is_available") and data.get("track_stock", True) and data.get("stock_quantity") == 0:
        raise KhataError("An item with no stock cannot be available")
    ref = col(SHOP_ITEMS).document()
    data = {**_vendor_profile_fields(), **data, "created_at": now_iso()}
    @firestore.transactional
    def create(tx):
        apply_usage = subscriptions.catalog_change_plan(tx, g.user_id, delta=1, lookup=doc)
        tx.create(ref, data)
        apply_usage()
    create(db().transaction())
    return jsonify({**data, "uid": ref.id}), 201


@vendors_bp.put("/vendors/items/<item_id>")
@require_role("vendor")
def update_item(item_id):
    item_id = _identifier(item_id, "item_id")
    changes = _item_patch(_payload())
    ref = doc(SHOP_ITEMS, item_id)

    @firestore.transactional
    def update(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Item not found", 404)
        current = snap.to_dict() or {}
        if current.get("vendor_id") != g.user_id:
            raise KhataError("Not your item", 403)
        if current.get("disabled_by_admin") is True and changes.get("is_available") is True and "stock_quantity" not in changes:
            raise KhataError("Only an admin can enable this item", 403)
        combined = {**current, **changes}
        metadata(combined)
        if metadata(current)["stock_unit"] != metadata(combined)["stock_unit"]:
            raise KhataError("Create a new product to change its inventory measurement", 409)
        if any(field in changes for field in ("stock_quantity", "low_stock_threshold")):
            acknowledge(current, changes.get("stock_unit"))
        track_stock = changes.get("track_stock", current.get("track_stock", True))
        stock = changes["stock_quantity"] if "stock_quantity" in changes else current.get("stock_quantity", 0)
        if changes.get("is_available") is True and track_stock is not False and stock is not None and _stock(stock) == 0:
            raise KhataError("An item with no stock cannot be available")
        data = {**changes, "updated_at": now_iso()}
        if current.get("disabled_by_admin") is True:
            # Stock edits remain available while administrative visibility stays off.
            data["is_available"] = False
        tx.update(ref, data)
        return {**current, **data, "uid": ref.id}
    return jsonify(update(db().transaction()))


@vendors_bp.delete("/vendors/items/<item_id>")
@require_role("vendor")
def delete_item(item_id):
    ref = doc(SHOP_ITEMS, _identifier(item_id, "item_id"))
    @firestore.transactional
    def remove(tx):
        snapshot = ref.get(transaction=tx)
        if not snapshot.exists:
            raise KhataError("Item not found", 404)
        if (snapshot.to_dict() or {}).get("vendor_id") != g.user_id:
            raise KhataError("Not your item", 403)
        orders = tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("item_id", "==", item_id)))
        if any((snap.to_dict() or {}).get("status") in {"pending", "confirmed", "accepted", "packed"} for snap in orders):
            raise KhataError("Fulfill or cancel active orders before deleting this item", 409)
        proposals = tx.get(col("order_amendments").where(filter=FieldFilter("vendor_id", "==", g.user_id)))
        if any(((proposal.to_dict() or {}).get("status") in {"pending", "awaiting_payment"} or (proposal.to_dict() or {}).get("stock_reserved"))
               and any(line.get("item_id") == item_id for line in (proposal.to_dict() or {}).get("lines", []))
               for proposal in proposals):
            raise KhataError("Resolve the pending order amendment before deleting this reserved product", 409)
        apply_usage = subscriptions.catalog_change_plan(tx, g.user_id, delta=-1, lookup=doc)
        tx.delete(ref)
        apply_usage()
    remove(db().transaction())
    return jsonify({"ok": True})


@vendors_bp.get("/vendors/orders")
@require_role("vendor")
def list_orders():
    query = col(CUSTOMER_ORDERS).where(
        filter=FieldFilter("vendor_id", "==", g.user_id)
    )
    snap_cache = {}

    class _CachedRef:
        def __init__(self, collection_name, doc_id):
            self._key = (collection_name, doc_id)

        def get(self, transaction=None):
            if self._key not in snap_cache:
                snap_cache[self._key] = doc(*self._key).get()
            return snap_cache[self._key]

    def cached_lookup(collection_name, doc_id):
        return _CachedRef(collection_name, doc_id)

    items = []
    for d in query.stream():
        order = d.to_dict() or {}
        if order.get("vendor_id") != g.user_id:
            continue
        result = to_dict(d)
        result.pop("lifecycle_receipts", None)
        result["lifecycle"] = project(order)
        result["allowed_actions"] = []
        try:
            if order.get("khata_approval_status") in {"pending", "rejected"}:
                raise KhataError("Khata order request must be approved by the vendor first", 409)
            if order.get("refund_status") in {"processing", "retryable", "submitted", "requires_review", "completed"}:
                raise KhataError("Refund is in progress or already processed", 409)
            guard_order_mutation(None, order, lookup=cached_lookup)
            if order.get("payment_method") in {"razorpay", "upi"} and order.get("payment_status") != "paid":
                raise KhataError("Online payment must be captured before fulfillment", 409)
            if order.get("status") not in {"pending", "confirmed", "accepted", "packed"}:
                raise KhataError("Order is no longer eligible for preparation", 409)
            action = action_for(order)
            if action:
                result["allowed_actions"] = [action]
        except KhataError:
            pass
        items.append(normalize_financials(result))
    return jsonify(items)


def _lifecycle_guards(tx, order):
    if order.get("khata_approval_status") in {"pending", "rejected"}:
        raise KhataError("Khata order request must be approved by the vendor first", 409)
    if order.get("refund_status") in {"processing", "retryable", "submitted", "requires_review", "completed"}:
        raise KhataError("Refund is in progress or already processed", 409)
    guard_order_mutation(tx, order, lookup=doc)
    if order.get("payment_method") in {"razorpay", "upi"} and order.get("payment_status") != "paid":
        raise KhataError("Online payment must be captured before fulfillment", 409)
    if order.get("status") not in {"pending", "confirmed", "accepted", "packed"}:
        raise KhataError("Order is no longer eligible for preparation", 409)


@vendors_bp.post("/vendors/orders/<order_id>/lifecycle-actions")
@require_role("vendor")
def lifecycle_action(order_id):
    payload = _payload()
    if set(payload) != {"action", "expected_revision", "request_id"}:
        raise KhataError("action, expected_revision and request_id are required")
    action = payload["action"]
    revision = payload["expected_revision"]
    request_id = payload["request_id"]
    if action not in ("accept", "start_preparing", "mark_ready") or type(revision) is not int or revision < 0:
        raise KhataError("Invalid action or expected_revision")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise KhataError("Invalid request_id")
    ref = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id"))
    try:
        key = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise KhataError("Invalid request_id") from None

    @firestore.transactional
    def apply(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Order not found", 404)
        order = snap.to_dict() or {}
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        _lifecycle_guards(tx, order)
        receipts = dict(order.get("lifecycle_receipts") or {})
        previous = receipts.get(key)
        fingerprint = {"request_id": request_id, "actor_id": g.user_id,
                       "action": action, "expected_revision": revision}
        if previous:
            if any(previous.get(k) != v for k, v in fingerprint.items()):
                raise KhataError("Request id already used with different input", 409)
            return previous["result"], None
        current = project(order)
        if current.get("revision") != revision:
            raise KhataError("Stale lifecycle revision", 409)
        try:
            lifecycle, status = transition(current, action)
        except ValueError as exc:
            raise KhataError(str(exc), 409) from None
        result = {"status": status, "lifecycle": lifecycle}
        receipts[key] = {**fingerprint, "result": result}
        tx.update(ref, {"status": status, "lifecycle": lifecycle,
                        "lifecycle_receipts": receipts, "updated_at": now_iso()})
        event = notification_data(order["customer_id"], "order_status", "Order status updated",
                                  f"Your order is {status}.", order_id)
        tx.set(col(NOTIFICATIONS).document(), event)
        return result, event
    result, event = apply(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(result)


@vendors_bp.post("/vendors/orders/bulk-lifecycle-actions")
@require_role("vendor")
def bulk_lifecycle_action():
    payload = _payload()
    order_ids = payload.get("order_ids")
    action = payload.get("action") or "advance"
    request_id = payload.get("request_id")
    expected_revisions = payload.get("expected_revisions") or {}
    if not isinstance(order_ids, list) or not order_ids or len(order_ids) > 50:
        raise KhataError("order_ids must be a non-empty list of at most 50 order IDs")
    if action not in ("advance", "accept", "start_preparing", "mark_ready", "deliver"):
        raise KhataError("Invalid bulk action")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise KhataError("Invalid request_id")
    if not isinstance(expected_revisions, dict):
        raise KhataError("expected_revisions must be an object")

    clean_ids = []
    seen_ids = set()
    for oid in order_ids:
        cid = _identifier(oid, "order_id")
        if cid not in seen_ids:
            seen_ids.add(cid)
            clean_ids.append(cid)

    try:
        key = hashlib.sha256(f"bulk:{request_id}".encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise KhataError("Invalid request_id") from None

    refs = [doc(CUSTOMER_ORDERS, cid) for cid in clean_ids]
    stage_to_next = {
        "placed": "accept",
        "accepted": "start_preparing",
        "preparing": "mark_ready",
        "ready": "deliver",
    }

    @firestore.transactional
    def apply(tx):
        snaps = [ref.get(transaction=tx) for ref in refs]
        updates = []
        events = []
        ts = now_iso()
        aliases = {"accepted": "confirmed", "completed": "delivered"}
        for ref, snap in zip(refs, snaps):
            if not snap.exists:
                raise KhataError(f"Order {ref.id} not found", 404)
            order = snap.to_dict() or {}
            if order.get("vendor_id") != g.user_id:
                raise KhataError("Not your order", 403)
            _lifecycle_guards(tx, order)
            receipts = dict(order.get("lifecycle_receipts") or {})
            fingerprint = {
                "request_id": request_id,
                "actor_id": g.user_id,
                "action": action,
                "order_ids": clean_ids,
            }
            previous = receipts.get(key)
            if previous:
                if any(previous.get(k) != v for k, v in fingerprint.items()):
                    raise KhataError("Request id already used with different input", 409)
                updates.append({"order_id": ref.id, **previous["result"]})
                continue
            current = project(order)
            if ref.id in expected_revisions:
                exp_rev = expected_revisions[ref.id]
                if type(exp_rev) is not int or current.get("revision") != exp_rev:
                    raise KhataError(f"Stale lifecycle revision for {ref.id}", 409)
            step_action = stage_to_next.get(current.get("stage")) if action == "advance" else action
            if not step_action:
                raise KhataError(f"Order {ref.id} cannot advance from stage {current.get('stage')}", 409)
            extra_changes = {}
            cash_writes = []
            if step_action == "deliver":
                if current.get("stage") != "ready":
                    raise KhataError(f"{ref.id}: Order lifecycle transition is not allowed", 409)
                if order.get("payment_method") in {"razorpay", "upi"} and order.get("payment_status") != "paid":
                    raise KhataError("Online payment must be captured before fulfillment", 409)
                for item in order.get("items") or []:
                    if isinstance(item, dict):
                        item_status = (item.get("preparation_status") or item.get("status") or "").strip().lower()
                        if item_status and item_status not in {"packed", "ready", "delivered", "completed"}:
                            raise KhataError("All items in this order must be packed/ready before confirming delivery", 409)
                batch_id = order.get("batch_id")
                if batch_id:
                    siblings = tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id)))
                    for sib_snap in siblings:
                        if sib_snap.id == ref.id or sib_snap.id in seen_ids:
                            continue
                        sib = sib_snap.to_dict() or {}
                        if sib.get("vendor_id") != order.get("vendor_id") or sib.get("customer_id") != order.get("customer_id"):
                            continue
                        sib_status = aliases.get((sib.get("status") or "").strip().lower(), (sib.get("status") or "").strip().lower())
                        if sib_status in {"cancelled", "rejected", "removed"}:
                            continue
                        sib_stage = project(sib).get("stage")
                        if sib_status not in {"packed", "delivered"} or sib_stage in {"placed", "accepted", "preparing"}:
                            raise KhataError("All items in this order must be packed/ready before confirming delivery", 409)
                status = "delivered"
                if order.get("payment_method") == "cash":
                    extra_changes.update({
                        "payment_status": "paid",
                        "partial_amount_paid": order.get("total_price", 0),
                        "due_amount": 0.0,
                    })
                    cash_writes = cash_collection_plan(tx, order, lookup=doc, collection=col)
                patched = legacy_patch(order, {"status": "delivered", **extra_changes})
                lifecycle = patched.get("lifecycle") or {
                    "version": 2,
                    "stage": "delivered",
                    "revision": int(current.get("revision") or 0) + 1,
                    "provenance": current.get("provenance") or "legacy_unknown",
                }
            else:
                try:
                    lifecycle, status = transition(current, step_action)
                except ValueError as exc:
                    raise KhataError(f"{ref.id}: {exc}", 409) from None
            result = {"status": status, "lifecycle": lifecycle}
            receipts[key] = {**fingerprint, "result": result}
            updates.append({"order_id": ref.id, **result})
            events.append((ref, order, status, lifecycle, receipts, extra_changes, cash_writes))

        out_events = []
        notified_groups = set()
        for ref, order, status, lifecycle, receipts, extra_changes, cash_writes in events:
            tx.update(ref, {
                "status": status,
                "lifecycle": lifecycle,
                "lifecycle_receipts": receipts,
                "updated_at": ts,
                **extra_changes,
            })
            for batch_ref, batch_changes in cash_writes:
                tx.set(batch_ref, batch_changes, merge=True)
            group_key = (order["customer_id"], order.get("batch_id") or ref.id)
            if group_key not in notified_groups:
                notified_groups.add(group_key)
                event = notification_data(
                    order["customer_id"],
                    "order_status",
                    "Order status updated",
                    f"Your order is {status}.",
                    ref.id,
                    workspace_type="customer",
                )
                tx.set(col(NOTIFICATIONS).document(), event)
                out_events.append(event)
        return {"updated": updates, "count": len(updates), "action": action}, out_events

    result, events = apply(db().transaction())
    for event in events:
        deliver_push(event, lookup=doc)
    return jsonify(result)


@vendors_bp.put("/vendors/orders/<order_id>/status")
@require_role("vendor")
def update_order_status(order_id):
    payload = _payload()
    status = payload.get("status")
    if not isinstance(status, str):
        raise KhataError("status is required")
    aliases = {"accepted": "confirmed", "completed": "delivered"}
    status = aliases.get(status, status)
    if status not in {"confirmed", "packed", "delivered", "cancelled"}:
        raise KhataError("Unsupported order status")
    order_id = _identifier(order_id, "order_id")
    if status == "cancelled":
        reason = (payload.get("reason") or "").strip()
        if not reason or len(reason) < 3:
            raise KhataError("A valid cancellation reason is required", 400)
        from routes.shops import cancel_order_atomic
        try:
            cancel_order_atomic(order_id, g.user_id, vendor=True, reason=reason)
        except PermissionError as exc:
            raise KhataError(str(exc), 403) from None
        except ValueError as exc:
            raise KhataError(str(exc), 409) from None
        return jsonify({"ok": True, "cancellation_reason": reason})
    ref = doc(CUSTOMER_ORDERS, order_id)

    @firestore.transactional
    def update(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Order not found", 404)
        order = snap.to_dict() or {}
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        if order.get("khata_approval_status") in {"pending", "rejected"}:
            raise KhataError("Khata order request must be approved by the vendor first", 409)
        if order.get("refund_status") in {"processing", "retryable", "submitted", "requires_review", "completed"}:
            raise KhataError("Refund is in progress or already processed", 409)
        guard_order_mutation(tx, order, lookup=doc)
        current = aliases.get(order.get("status"), order.get("status"))
        if current == status:
            return None
        include_prereqs = payload.get("include_prerequisites") is True
        if include_prereqs:
            allowed_forward = {
                "pending": {"confirmed", "packed", "delivered"},
                "confirmed": {"packed", "delivered"},
                "packed": {"delivered"},
            }
            if status not in allowed_forward.get(current, set()):
                raise KhataError("Order status transition is not allowed", 409)
        else:
            if {"pending": "confirmed", "confirmed": "packed", "packed": "delivered"}.get(current) != status:
                raise KhataError("Order status transition is not allowed", 409)
        if order.get("payment_method") in {"razorpay", "upi"} and order.get("payment_status") != "paid":
            raise KhataError("Online payment must be captured before fulfillment", 409)
        if status == "delivered":
            for item in order.get("items") or []:
                if isinstance(item, dict):
                    item_status = (item.get("preparation_status") or item.get("status") or "").strip().lower()
                    if item_status and item_status not in {"packed", "ready", "delivered", "completed"}:
                        raise KhataError("All items in this order must be packed/ready before confirming delivery", 409)
            batch_id = order.get("batch_id")
            if batch_id:
                siblings = tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id)))
                for sib_snap in siblings:
                    if sib_snap.id == order_id:
                        continue
                    sib = sib_snap.to_dict() or {}
                    if sib.get("vendor_id") != order.get("vendor_id") or sib.get("customer_id") != order.get("customer_id"):
                        continue
                    sib_status = aliases.get((sib.get("status") or "").strip().lower(), (sib.get("status") or "").strip().lower())
                    if sib_status in {"cancelled", "rejected", "removed"}:
                        continue
                    sib_stage = project(sib).get("stage")
                    if sib_status not in {"packed", "delivered"} or sib_stage in {"placed", "accepted", "preparing"}:
                        raise KhataError("All items in this order must be packed/ready before confirming delivery", 409)
        changes = {"status": status, "updated_at": now_iso()}
        if status == "delivered" and order.get("payment_method") == "cash":
            changes.update({"payment_status": "paid", "partial_amount_paid": order.get("total_price", 0), "due_amount": 0.0})
        cash_writes = cash_collection_plan(tx, order, lookup=doc, collection=col) if status == "delivered" and order.get("payment_method") == "cash" else []
        tx.update(ref, legacy_patch(order, changes))
        for batch_ref, batch_changes in cash_writes:
            tx.set(batch_ref, batch_changes, merge=True)
        order_label = order.get("order_reference") or order_id
        event = notification_data(
            order["customer_id"],
            "order_status",
            "Order status updated",
            f"Order {order_label} is {status}.",
            order_id,
            workspace_type="customer",
        )
        tx.set(col(NOTIFICATIONS).document(), event)
        return event
    deliver_push(update(db().transaction()), lookup=doc)
    return jsonify({"ok": True})


@vendors_bp.post("/vendors/orders/<order_id>/status-correction")
@require_role("vendor")
def correct_order_status(order_id):
    """Controlled, audited status correction for non-terminal vendor orders."""
    payload = _payload()
    target = payload.get("status")
    reason = payload.get("reason")
    expected_revision = payload.get("expected_revision")
    request_id = payload.get("request_id")
    if not isinstance(target, str):
        raise KhataError("status is required")
    aliases = {"accepted": "confirmed", "ready": "packed"}
    target = aliases.get(target.strip().lower(), target.strip().lower())
    if not isinstance(reason, str) or len(reason.strip()) < 3 or len(reason.strip()) > 300:
        raise KhataError("A correction reason between 3 and 300 characters is required")
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise KhataError("Invalid expected_revision")
    req_key = None
    if request_id is not None:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise KhataError("Invalid request_id")
        try:
            req_key = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            raise KhataError("Invalid request_id") from None
    clean_reason = reason.strip()
    order_id = _identifier(order_id, "order_id")
    ref = doc(CUSTOMER_ORDERS, order_id)
    allowed_corrections = {"packed": {"confirmed"}, "confirmed": {"pending"}}
    terminal_statuses = {"delivered", "completed", "cancelled", "rejected", "payment_failed", "removed"}
    terminal_stages = {"delivered", "cancelled", "rejected", "removed"}

    @firestore.transactional
    def correct(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Order not found", 404)
        order = snap.to_dict() or {}
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        if order.get("khata_approval_status") in {"pending", "rejected"}:
            raise KhataError("Khata order request must be approved by the vendor first", 409)
        if order.get("refund_status") in {"processing", "retryable", "submitted", "requires_review", "completed"}:
            raise KhataError("Refund is in progress or already processed", 409)
        guard_order_mutation(tx, order, lookup=doc)
        receipts = dict(order.get("correction_receipts") or {})
        fingerprint = {
            "request_id": request_id,
            "actor_id": g.user_id,
            "status": target,
            "reason": clean_reason,
            "expected_revision": expected_revision,
        }
        if req_key and req_key in receipts:
            previous = receipts[req_key]
            if any(previous.get(k) != v for k, v in fingerprint.items()):
                raise KhataError("Request id already used with different input", 409)
            return previous["result"], None
        current_lifecycle = project(order)
        current_stage = current_lifecycle.get("stage")
        if expected_revision is not None and current_lifecycle.get("revision") != expected_revision:
            raise KhataError("Stale lifecycle revision", 409)
        current = aliases.get(
            (order.get("status") or "").strip().lower(),
            (order.get("status") or "").strip().lower(),
        )
        if current in terminal_statuses or current_stage in terminal_stages:
            raise KhataError("Completed or cancelled orders cannot be corrected", 409)
        if target not in allowed_corrections.get(current, set()):
            raise KhataError("Status correction is not allowed from current status", 409)
        if target == "pending":
            if order.get("payment_status") == "paid" or float(order.get("partial_amount_paid") or 0) > 0:
                raise KhataError("Paid or partially paid orders cannot be reverted to pending", 409)
            if current_stage == "preparing":
                raise KhataError("Orders already in preparation cannot be reverted to pending", 409)
        now = now_iso()
        changes = {"status": target, "updated_at": now}
        patched = correction_patch(order, target, changes)
        to_stage = patched.get("lifecycle", {}).get("stage")
        history = list(order.get("status_corrections") or [])
        history.append({
            "from_status": current,
            "to_status": target,
            "from_stage": current_stage,
            "to_stage": to_stage,
            "reason": clean_reason,
            "actor_id": g.user_id,
            "corrected_at": now,
        })
        patched["status_corrections"] = history
        result = {"ok": True, "status": target, **({"lifecycle": patched["lifecycle"]} if "lifecycle" in patched else {})}
        if req_key:
            receipts[req_key] = {**fingerprint, "result": result}
            patched["correction_receipts"] = receipts
        tx.update(ref, patched)
        event = notification_data(
            order["customer_id"],
            "order_status",
            "Order status updated",
            f"Your order status was updated to {target}.",
            order_id,
        )
        tx.set(col(NOTIFICATIONS).document(), event)
        return result, event

    result, event = correct(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(result)


@vendors_bp.post("/vendors/orders/<order_id>/payment/confirm")
@require_role("vendor")
def confirm_cash_payment(order_id):
    """Only the recipient shop can confirm money actually collected in cash."""
    ref = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id"))

    @firestore.transactional
    def confirm(tx):
        snap = ref.get(transaction=tx)
        order = snap.to_dict() or {}
        if not snap.exists:
            raise KhataError("Order not found", 404)
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        if order.get("khata_approval_status") in {"pending", "rejected"}:
            raise KhataError("Khata order request must be approved by the vendor first", 409)
        guard_order_mutation(tx, order, lookup=doc)
        is_post_amendment_online_balance = (
            order.get("payment_method") in {"razorpay", "upi"}
            and _money_paise(order.get("partial_amount_paid", 0), allow_zero=True) > 0
            and _money_paise(order.get("due_amount", 0), allow_zero=True) > 0
        )
        if order.get("payment_method") not in {"cash", "khata", "credit"} and not is_post_amendment_online_balance:
            raise KhataError("Online payments require provider verification", 409)
        if order.get("status") in {"cancelled", "rejected"} or order.get("refund_status"):
            raise KhataError("Order is no longer payable", 409)
        batch_id = order.get("batch_id")
        targets = [snap]
        if batch_id:
            targets = list(tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id))))

        def _is_line_settled(s_order):
            s_amt = _money_paise(s_order.get("total_price"), allow_zero=True)
            s_paid = _money_paise(s_order.get("partial_amount_paid", 0), allow_zero=True)
            if s_order.get("payment_exempt") is True or s_amt == 0:
                return s_order.get("payment_status") == "paid"
            return s_order.get("payment_status") == "paid" and s_paid >= s_amt

        stable_targets = sorted(
            [
                (
                    s.reference.id,
                    int((s.to_dict() or {}).get("pricing_revision") or 0),
                    _money_paise((s.to_dict() or {}).get("total_price"), allow_zero=True),
                )
                for s in targets
                if (s.to_dict() or {}).get("vendor_id") == g.user_id
                and (s.to_dict() or {}).get("status") not in {"cancelled", "rejected", "removed"}
            ],
            key=lambda x: x[0],
        )
        stable_order_ids = [oid for oid, _, _ in stable_targets]
        stable_revisions = {oid: rev_v for oid, rev_v, _ in stable_targets}
        canonical_order_id = stable_order_ids[0] if stable_order_ids else ref.id
        req_payload = request.get_json(silent=True)
        caller_key = request.headers.get("Idempotency-Key") or (
            (req_payload.get("idempotency_key") or req_payload.get("attempt_id"))
            if isinstance(req_payload, dict)
            else None
        )
        if caller_key and isinstance(caller_key, str) and caller_key.strip():
            op_key = hashlib.sha256(
                f"{batch_id or ref.id}:{caller_key.strip()}".encode()
            ).hexdigest()[:24]
        else:
            stable_sig = ",".join(f"{oid}:{rev_v}:{amt_v}" for oid, rev_v, amt_v in stable_targets)
            op_key = hashlib.sha256(
                f"{batch_id or ref.id}:{stable_sig}".encode()
            ).hexdigest()[:24]
        op_ref = doc("cash_payment_confirmations", f"confirm_{op_key}")
        op_snap = op_ref.get(transaction=tx)

        if order.get("payment_status") == "paid" and _is_line_settled(order):
            has_unsettled_sibling = any(
                (s.to_dict() or {}).get("vendor_id") == g.user_id
                and (s.to_dict() or {}).get("status") not in {"cancelled", "rejected", "removed"}
                and not _is_line_settled(s.to_dict() or {})
                for s in targets
            )
            if not has_unsettled_sibling:
                target_map = {
                    s.reference.id: (s.to_dict() or {})
                    for s in targets
                    if (s.to_dict() or {}).get("vendor_id") == g.user_id
                    and (s.to_dict() or {}).get("status") not in {"cancelled", "rejected", "removed"}
                }
                payable_target_ids = sorted(
                    oid
                    for oid, t_o in target_map.items()
                    if t_o.get("payment_exempt") is not True
                    and _money_paise(t_o.get("total_price"), allow_zero=True) > 0
                )
                if not payable_target_ids:
                    if any(
                        _money_paise(t_o.get("total_price"), allow_zero=True) == 0
                        and t_o.get("payment_exempt") is not True
                        for t_o in target_map.values()
                    ):
                        raise KhataError("Zero payment requires a verified order discount", 409)
                    return None, None
                if not op_snap.exists:
                    raise KhataError(
                        "Whole-operation cash confirmation record is missing for paid order; reconciliation required",
                        409,
                    )
                op_data = op_snap.to_dict() or {}
                op_receipt = op_data.get("receipt_number")
                op_order_ids = op_data.get("order_ids")
                valid_op_order_ids = (
                    isinstance(op_order_ids, list)
                    and all(isinstance(oid, str) and bool(oid) for oid in op_order_ids)
                    and len(set(op_order_ids)) == len(op_order_ids)
                )
                # Independently derive the exact expected target order set settled by this operation.
                expected_paid_order_ids = []
                for oid in payable_target_ids:
                    t_o = target_map[oid]
                    t_rec = t_o.get("receipt_number")
                    if not t_rec:
                        raise KhataError(
                            "Order receipt evidence is missing on paid order; reconciliation required",
                            409,
                        )
                    if t_rec == op_receipt:
                        expected_paid_order_ids.append(oid)
                    elif not _is_line_settled(t_o):
                        raise KhataError(
                            "Sibling order settlement state is inconsistent; reconciliation required",
                            409,
                        )
                expected_paid_order_ids.sort()
                if (
                    op_data.get("batch_id") != (batch_id or ref.id)
                    or op_data.get("order_id") != canonical_order_id
                    or op_data.get("vendor_id") != order.get("vendor_id")
                    or op_data.get("customer_id") != order.get("customer_id")
                    or op_data.get("stable_revisions") != stable_revisions
                    or op_data.get("stable_order_ids") != stable_order_ids
                    or not op_receipt
                    or not expected_paid_order_ids
                    or not valid_op_order_ids
                    or sorted(op_order_ids) != expected_paid_order_ids
                ):
                    raise KhataError("Idempotency conflict on cash payment confirmation", 409)

                recon_revisions = {}
                recon_khata_paise_by_ledger = {}
                recon_non_khata_cash_paise = 0
                for oid in expected_paid_order_ids:
                    t_o = target_map.get(oid)
                    if not t_o or t_o.get("receipt_number") != op_receipt:
                        raise KhataError(
                            "Order receipt evidence does not match confirmation record; reconciliation required",
                            409,
                        )
                    t_amt_v = _money_paise(t_o.get("total_price"), allow_zero=True)
                    raw_prior_paid = t_o.get("prior_partial_paid_paise")
                    if not isinstance(raw_prior_paid, int) or not 0 <= raw_prior_paid <= t_amt_v:
                        raise KhataError(
                            "Prior partial payment evidence is missing on paid order; reconciliation required",
                            409,
                        )
                    t_rem_orig = t_amt_v - raw_prior_paid
                    recon_revisions[oid] = int(t_o.get("pricing_revision") or 0)
                    t_lid = t_o.get("khata_ledger_id")
                    if t_lid and t_o.get("payment_method") in {"khata", "credit"}:
                        raw_kc = t_o.get("khata_credited_paise")
                        if isinstance(raw_kc, int) and raw_kc >= 0:
                            k_due_v = min(t_rem_orig, raw_kc)
                        else:
                            orig_c_snap = doc(KHATA_TRANSACTIONS, f"order_{oid}").get(transaction=tx)
                            orig_c = orig_c_snap.to_dict() if orig_c_snap.exists else None
                            allocs_map = (orig_c or {}).get("order_allocations") or {}
                            if (
                                orig_c
                                and raw_prior_paid == 0
                                and int(t_o.get("pricing_revision") or 0) == 0
                                and orig_c.get("ledger_id") == t_lid
                                and orig_c.get("type") == "credit"
                                and orig_c.get("status") == "confirmed"
                            ):
                                if oid in allocs_map:
                                    k_due_v = min(t_rem_orig, _money_paise(allocs_map[oid], allow_zero=True))
                                elif orig_c.get("order_id") == oid:
                                    k_due_v = min(t_rem_orig, _money_paise(orig_c.get("amount", 0), allow_zero=True))
                                else:
                                    raise KhataError(
                                        "Cannot independently verify legacy Khata allocation on paid order; reconciliation required",
                                        409,
                                    )
                            else:
                                raise KhataError(
                                    "Cannot independently verify legacy Khata allocation on paid order; reconciliation required",
                                    409,
                                )
                        cash_due_v = max(t_rem_orig - k_due_v, 0)
                        if k_due_v > 0:
                            l_map = recon_khata_paise_by_ledger.setdefault(t_lid, {})
                            l_map[oid] = k_due_v
                        recon_non_khata_cash_paise += cash_due_v
                    else:
                        recon_non_khata_cash_paise += t_rem_orig

                recon_khata_allocs = {
                    lid: {oid: amt / 100 for oid, amt in sorted(amap.items())}
                    for lid, amap in sorted(recon_khata_paise_by_ledger.items())
                }
                recon_khata_paise = sum(sum(amap.values()) for amap in recon_khata_paise_by_ledger.values())
                for k_lid, amap in recon_khata_paise_by_ledger.items():
                    a_sig = ",".join(
                        f"{oid}:{recon_revisions.get(oid, 0)}:{amt}"
                        for oid, amt in sorted(amap.items())
                    )
                    ck_key = hashlib.sha256(f"{batch_id or ref.id}:{k_lid}:{a_sig}".encode()).hexdigest()[:24]
                    pt_snap = doc(KHATA_TRANSACTIONS, f"order_cash_khata_{ck_key}").get(transaction=tx)
                    pt_data = pt_snap.to_dict() if pt_snap.exists else None
                    if (
                        not pt_data
                        or pt_data.get("receipt_number") != op_receipt
                        or _money_paise(pt_data.get("amount", 0), allow_zero=True) != sum(amap.values())
                    ):
                        raise KhataError(
                            "Khata debit receipt evidence missing or mismatched for paid order; reconciliation required",
                            409,
                        )

                expected_collected = recon_non_khata_cash_paise + recon_khata_paise
                if (
                    op_data.get("target_revisions") != recon_revisions
                    or op_data.get("khata_allocations") != recon_khata_allocs
                    or op_data.get("newly_deducted_khata_paise") != recon_khata_paise
                    or op_data.get("non_khata_cash_paise") != recon_non_khata_cash_paise
                    or op_data.get("cash_collected_paise") != expected_collected
                ):
                    raise KhataError("Idempotency conflict on cash payment confirmation", 409)

                if batch_id and expected_collected > 0:
                    b_snap = doc("order_batches", batch_id).get(transaction=tx)
                    b_data = b_snap.to_dict() if b_snap.exists else None
                    b_receipts = list((b_data or {}).get("cash_receipts") or [])
                    matched_receipt = next(
                        (
                            r for r in b_receipts
                            if isinstance(r, dict)
                            and r.get("op_key") == op_key
                            and r.get("receipt_number") == op_receipt
                            and r.get("amount_paise") == expected_collected
                        ),
                        None,
                    )
                    if not b_data or matched_receipt is None:
                        raise KhataError(
                            "Batch cash receipt evidence missing or mismatched; reconciliation required",
                            409,
                        )

                return None, op_receipt

        amount = _money_paise(order.get("total_price"), allow_zero=True)
        order_exempt = order.get("payment_exempt") is True
        if amount == 0 and not order_exempt:
            raise KhataError("Zero payment requires a verified order discount", 409)

        if (order_exempt or amount == 0) and not _is_line_settled(order):
            exempt_targets = [(ref, order)]
            for s in targets:
                if s.reference.id == ref.id:
                    continue
                s_order = s.to_dict() or {}
                if s_order.get("vendor_id") != g.user_id:
                    continue
                if s_order.get("status") in {"cancelled", "rejected", "removed"}:
                    continue
                if _is_line_settled(s_order):
                    continue
                s_amt = _money_paise(s_order.get("total_price"), allow_zero=True)
                if s_order.get("payment_exempt") is True or s_amt == 0:
                    if s_amt == 0 and s_order.get("payment_exempt") is not True:
                        raise KhataError("Zero payment requires a verified order discount", 409)
                    exempt_targets.append((s.reference, s_order))
            for t_ref, t_order in exempt_targets:
                tx.update(t_ref, legacy_patch(t_order, {
                    "payment_status": "paid",
                    "partial_amount_paid": 0,
                    "due_amount": 0,
                    "updated_at": now_iso()
                }))
            return None, None

        valid_payable_targets = []
        valid_exempt_targets = []
        total_payable_amount = 0
        for s in targets:
            s_order = s.to_dict() or {}
            if s_order.get("vendor_id") != g.user_id:
                continue
            if s_order.get("status") in {"cancelled", "rejected", "removed"}:
                continue
            if _is_line_settled(s_order):
                continue
            amt = _money_paise(s_order.get("total_price"), allow_zero=True)
            already_paid = _money_paise(s_order.get("partial_amount_paid", 0), allow_zero=True)
            remaining = max(amt - already_paid, 0)
            is_exempt = s_order.get("payment_exempt") is True
            if amt == 0:
                if not is_exempt:
                    raise KhataError("Zero payment requires a verified order discount", 409)
                valid_exempt_targets.append((s.reference, s_order))
            elif is_exempt:
                valid_exempt_targets.append((s.reference, s_order))
            elif remaining > 0:
                valid_payable_targets.append((s.reference, s_order, amt))
                total_payable_amount += remaining

        if not valid_payable_targets and not valid_exempt_targets:
            return None, order.get("receipt_number")

        if total_payable_amount == 0:
            for t_ref, t_order in valid_exempt_targets:
                tx.update(t_ref, legacy_patch(t_order, {
                    "payment_status": "paid",
                    "partial_amount_paid": 0,
                    "due_amount": 0,
                    "updated_at": now_iso()
                }))
            return None, None

        timestamp = now_iso()
        receipt_target_ref = valid_payable_targets[0][0]
        receipt_no = f"REC-{timestamp[:7].replace('-', '')}-{receipt_target_ref.id[:6].upper()}"
        khata_allocations_by_ledger = {}
        non_khata_cash_paise = 0
        for t_ref, t_order, t_amt in valid_payable_targets:
            t_paid = _money_paise(t_order.get("partial_amount_paid", 0), allow_zero=True)
            t_rem = max(t_amt - t_paid, 0)
            if t_rem <= 0:
                continue
            t_ledger_id = t_order.get("khata_ledger_id")
            if t_ledger_id and t_order.get("payment_method") in {"khata", "credit"}:
                raw_khata_credited = t_order.get("khata_credited_paise")
                if isinstance(raw_khata_credited, int) and raw_khata_credited >= 0:
                    khata_due = min(t_rem, raw_khata_credited)
                else:
                    # Legacy order without khata_credited_paise: only accept authoritative order_<id> credit txn
                    # when unamended (pricing_revision == 0), zero prior partial payment (t_paid == 0), and exact amount match.
                    orig_credit_snap = doc(KHATA_TRANSACTIONS, f"order_{t_ref.id}").get(transaction=tx)
                    orig_credit = orig_credit_snap.to_dict() if orig_credit_snap.exists else None
                    if (
                        orig_credit
                        and t_paid == 0
                        and int(t_order.get("pricing_revision") or 0) == 0
                        and orig_credit.get("ledger_id") == t_ledger_id
                        and orig_credit.get("order_id") == t_ref.id
                        and orig_credit.get("type") == "credit"
                        and orig_credit.get("status") == "confirmed"
                        and _money_paise(orig_credit.get("amount", 0), allow_zero=True) == t_amt
                    ):
                        khata_due = t_amt
                    else:
                        raise KhataError(
                            "Order-specific Khata allocation is missing; reconciliation required",
                            409,
                        )
                cash_due = max(t_rem - khata_due, 0)
                if khata_due > 0:
                    ledger_allocs = khata_allocations_by_ledger.setdefault(t_ledger_id, {})
                    ledger_allocs[t_ref.id] = ledger_allocs.get(t_ref.id, 0) + khata_due
                non_khata_cash_paise += cash_due
            else:
                non_khata_cash_paise += t_rem

        expected_target_revisions = {
            t_ref.id: int(t_order.get("pricing_revision") or 0)
            for t_ref, t_order, _ in valid_payable_targets
        }
        expected_cash_collected_paise = non_khata_cash_paise + sum(
            sum(amap.values()) for amap in khata_allocations_by_ledger.values()
        )
        expected_khata_allocs = {
            lid: {oid: amt / 100 for oid, amt in sorted(amap.items())}
            for lid, amap in sorted(khata_allocations_by_ledger.items())
        }
        expected_order_ids = sorted(t_ref.id for t_ref, _, _ in valid_payable_targets)

        if op_snap.exists:
            op_data = op_snap.to_dict() or {}
            if (
                op_data.get("batch_id") != (batch_id or ref.id)
                or op_data.get("order_id") != canonical_order_id
                or op_data.get("vendor_id") != order.get("vendor_id")
                or op_data.get("customer_id") != order.get("customer_id")
                or op_data.get("stable_revisions") != stable_revisions
                or op_data.get("stable_order_ids") != stable_order_ids
                or (
                    valid_payable_targets
                    and (
                        op_data.get("target_revisions") != expected_target_revisions
                        or op_data.get("order_ids") != expected_order_ids
                        or op_data.get("non_khata_cash_paise") != non_khata_cash_paise
                        or op_data.get("cash_collected_paise") != expected_cash_collected_paise
                        or op_data.get("khata_allocations") != expected_khata_allocs
                    )
                )
            ):
                raise KhataError("Idempotency conflict on cash payment confirmation", 409)
            op_receipt = op_data.get("receipt_number")
            if not op_receipt:
                raise KhataError("Prior cash confirmation is missing receipt evidence; reconciliation required", 409)
            return None, op_receipt

        khata_ledger_updates = []
        newly_deducted_khata_paise = 0
        for k_ledger_id, alloc_map in khata_allocations_by_ledger.items():
            k_amt_paise = sum(alloc_map.values())
            if k_amt_paise <= 0:
                continue
            alloc_sig = ",".join(
                f"{oid}:{expected_target_revisions.get(oid, 0)}:{amt}"
                for oid, amt in sorted(alloc_map.items())
            )
            cash_khata_key = hashlib.sha256(
                f"{batch_id or ref.id}:{k_ledger_id}:{alloc_sig}".encode()
            ).hexdigest()[:24]
            pay_txn_ref = doc(KHATA_TRANSACTIONS, f"order_cash_khata_{cash_khata_key}")
            existing_pay_snap = pay_txn_ref.get(transaction=tx)
            if existing_pay_snap.exists:
                # A Khata debit exists without a matching whole-operation confirmation record: fail closed.
                raise KhataError(
                    "Partial Khata cash settlement detected without whole-operation confirmation; reconciliation required",
                    409,
                )
            k_ledger_ref = doc(KHATA_LEDGERS, k_ledger_id)
            k_ledger_snap = k_ledger_ref.get(transaction=tx)
            if not k_ledger_snap.exists:
                raise KhataError("Linked Khata ledger not found; reconciliation required", 409)
            k_ledger_data = k_ledger_snap.to_dict() or {}
            k_current_bal = _money_paise(k_ledger_data.get("balance", 0), allow_zero=True)
            if k_current_bal < k_amt_paise:
                raise KhataError(
                    f"Khata ledger balance (INR {k_current_bal / 100:.2f}) is less than order Khata due "
                    f"(INR {k_amt_paise / 100:.2f}); order-specific settlement reconciliation is required",
                    409,
                )
            newly_deducted_khata_paise += k_amt_paise
            khata_ledger_updates.append((
                k_ledger_ref,
                k_current_bal,
                k_current_bal - k_amt_paise,
                k_amt_paise,
                k_ledger_id,
                pay_txn_ref,
                alloc_map,
            ))

        cash_collected_paise = non_khata_cash_paise + newly_deducted_khata_paise
        pre_receipts_len = None
        if batch_id and cash_collected_paise > 0:
            pre_batch_snap = doc("order_batches", batch_id).get(transaction=tx)
            pre_receipts_len = len(list((pre_batch_snap.to_dict() or {}).get("cash_receipts") or []))
        cash_writes = cash_collection_plan(
            tx, order, lookup=doc, collection=col, collected_paise=cash_collected_paise
        )
        if batch_id and cash_collected_paise > 0:
            if len(cash_writes) != 1 or cash_writes[0][0].id != batch_id:
                raise KhataError("Batch cash receipt append could not be verified; reconciliation required", 409)
            receipts_list = cash_writes[0][1].get("cash_receipts")
            if not isinstance(receipts_list, list) or len(receipts_list) != pre_receipts_len + 1:
                raise KhataError("Batch cash receipt append could not be verified; reconciliation required", 409)
            new_receipt = receipts_list[pre_receipts_len]
            if (
                not isinstance(new_receipt, dict)
                or new_receipt.get("amount_paise") != cash_collected_paise
                or "op_key" in new_receipt
                or "receipt_number" in new_receipt
            ):
                raise KhataError("Batch cash receipt append could not be verified; reconciliation required", 409)
            new_receipt["receipt_number"] = receipt_no
            new_receipt["op_key"] = op_key
        elif cash_writes:
            raise KhataError("Unexpected batch cash receipt write; reconciliation required", 409)

        order_ref_text = order.get("order_reference") or ref.id
        for k_ledger_ref, k_current_bal, k_new_bal, k_deduct, k_ledger_id, pay_txn_ref, alloc_map in khata_ledger_updates:
            tx.update(k_ledger_ref, {"balance": k_new_bal / 100, "updated_at": timestamp})
            tx.create(pay_txn_ref, {
                "ledger_id": k_ledger_id,
                "vendor_id": order.get("vendor_id"),
                "customer_id": order.get("customer_id"),
                "type": "debit",
                "amount": k_deduct / 100,
                "order_id": ref.id,
                "order_ids": sorted(alloc_map.keys()),
                "order_allocations": {oid: amt / 100 for oid, amt in sorted(alloc_map.items())},
                "order_reference": order_ref_text,
                "receipt_number": receipt_no,
                "description": f"Cash payment for Order #{order_ref_text}",
                "payment_method": "cash",
                "status": "confirmed",
                "recorded_by": g.user_id,
                "created_at": timestamp,
                "previous_balance": k_current_bal / 100,
                "new_balance": k_new_bal / 100,
            })
        for t_ref, t_order, t_amt in valid_payable_targets:
            t_prior_paid = _money_paise(t_order.get("partial_amount_paid", 0), allow_zero=True)
            tx.update(t_ref, legacy_patch(t_order, {
                "payment_status": "paid",
                "partial_amount_paid": t_amt / 100,
                "prior_partial_paid_paise": t_prior_paid,
                "due_amount": 0,
                "paid_at": timestamp,
                "payment_confirmed_by": g.user_id,
                "receipt_number": receipt_no,
                "updated_at": timestamp
            }))
        for t_ref, t_order in valid_exempt_targets:
            tx.update(t_ref, legacy_patch(t_order, {
                "payment_status": "paid",
                "partial_amount_paid": 0,
                "due_amount": 0,
                "updated_at": timestamp
            }))
        for batch_ref, batch_changes in cash_writes:
            tx.set(batch_ref, batch_changes, merge=True)
        tx.create(op_ref, {
            "batch_id": batch_id or ref.id,
            "order_id": canonical_order_id,
            "vendor_id": order.get("vendor_id"),
            "customer_id": order.get("customer_id"),
            "target_revisions": expected_target_revisions,
            "stable_revisions": stable_revisions,
            "stable_order_ids": stable_order_ids,
            "order_ids": expected_order_ids,
            "non_khata_cash_paise": non_khata_cash_paise,
            "newly_deducted_khata_paise": newly_deducted_khata_paise,
            "cash_collected_paise": cash_collected_paise,
            "khata_allocations": expected_khata_allocs,
            "receipt_number": receipt_no,
            "created_at": timestamp,
        })
        event = notification_data(order["customer_id"], "order_payment", "Cash payment confirmed",
            f"The shop confirmed receipt of INR {total_payable_amount / 100:.2f} (Receipt #{receipt_no}).", ref.id)
        tx.set(col(NOTIFICATIONS).document(), event)
        return event, receipt_no

    event, receipt_no = confirm(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify({"ok": True, "receipt_number": receipt_no})


@vendors_bp.post("/vendors/orders/<order_id>/payment/khata")
@require_role("vendor")
def record_khata_order_payment(order_id):
    """Record an order's unpaid balance on the customer's Khata ledger (credit, not cash)."""
    ref = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id"))

    @firestore.transactional
    def record(tx):
        snap = ref.get(transaction=tx)
        order = snap.to_dict() or {}
        if not snap.exists:
            raise KhataError("Order not found", 404)
        if order.get("vendor_id") != g.user_id:
            raise KhataError("Not your order", 403)
        if order.get("khata_approval_status") in {"pending", "rejected"}:
            raise KhataError("Khata order request must be approved by the vendor first", 409)
        guard_order_mutation(tx, order, lookup=doc)
        if order.get("status") in {"cancelled", "rejected"} or order.get("refund_status"):
            raise KhataError("Order is no longer eligible for Khata recording", 409)
        _parties_txn(tx, order.get("vendor_id"), order.get("customer_id"), allow_same_party=True)
        batch_id = order.get("batch_id")
        targets = list(tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", batch_id)))) if batch_id else [snap]

        unpaid_lines = []
        total_due = 0
        for s in targets:
            s_order = s.to_dict() or {}
            if s_order.get("vendor_id") != g.user_id or s_order.get("status") in {"cancelled", "rejected", "removed"}:
                continue
            if s_order.get("payment_exempt") is True:
                continue
            amt = _money_paise(s_order.get("total_price"), allow_zero=True)
            already_paid = _money_paise(s_order.get("partial_amount_paid", 0), allow_zero=True)
            remaining = max(amt - already_paid, 0)
            if remaining <= 0 or s_order.get("payment_status") == "paid":
                continue
            unpaid_lines.append((s.reference, s_order, remaining, already_paid))
            total_due += remaining

        if not unpaid_lines or total_due <= 0:
            raise KhataError("No outstanding balance to record on Khata", 409)

        ledger_ref, ledger_data, ledger_exists = lookup_ledger_txn(tx, order["vendor_id"], order["customer_id"])
        if ledger_exists and ledger_data.get("status") not in {None, "active"}:
            raise KhataError("Customer Khata ledger is not active", 409)

        ledger_txns = (
            list(tx.get(col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", ledger_ref.id))))
            if ledger_exists
            else []
        )
        covered_paise_by_order = {}
        confirmed_amendment_ids = set()
        for t_snap in ledger_txns:
            t_data = t_snap.to_dict() or {}
            if t_data.get("type") != "credit" or t_data.get("status") != "confirmed":
                continue
            allocs = t_data.get("order_allocations")
            if isinstance(allocs, dict) and allocs:
                for oid, alloc_amt in allocs.items():
                    covered_paise_by_order[oid] = (
                        covered_paise_by_order.get(oid, 0)
                        + _money_paise(alloc_amt, allow_zero=True)
                    )
            else:
                t_oid = t_data.get("order_id")
                t_oids = t_data.get("order_ids")
                if isinstance(t_oids, list) and len(t_oids) == 1:
                    covered_paise_by_order[t_oids[0]] = (
                        covered_paise_by_order.get(t_oids[0], 0)
                        + _money_paise(t_data.get("amount", 0), allow_zero=True)
                    )
                elif t_oid and not t_oids:
                    covered_paise_by_order[t_oid] = (
                        covered_paise_by_order.get(t_oid, 0)
                        + _money_paise(t_data.get("amount", 0), allow_zero=True)
                    )
            if t_data.get("amendment_id") and t_data.get("batch_id") == (batch_id or ref.id):
                confirmed_amendment_ids.add(t_data.get("amendment_id"))

        lines_needing_credit = []
        lines_needing_field_repair = []
        credit_due = 0
        for t_ref, t_order, remaining, already_paid in unpaid_lines:
            covered = covered_paise_by_order.get(t_ref.id, 0)
            if (
                covered < remaining
                and t_order.get("last_amendment_id") in confirmed_amendment_ids
                and t_order.get("payment_method") in {"khata", "credit"}
                and t_order.get("khata_ledger_id") == ledger_ref.id
            ):
                covered = remaining
            missing_paise = max(remaining - covered, 0)
            has_valid_khata_fields = (
                t_order.get("payment_method") in {"khata", "credit"}
                and t_order.get("khata_ledger_id") == ledger_ref.id
                and _money_paise(t_order.get("due_amount", 0), allow_zero=True) == remaining
                and t_order.get("khata_credited_paise") == remaining
            )
            if missing_paise > 0:
                lines_needing_credit.append((t_ref, t_order, remaining, already_paid, missing_paise))
                credit_due += missing_paise
            elif not has_valid_khata_fields:
                lines_needing_field_repair.append((t_ref, t_order, remaining, already_paid))

        if not lines_needing_credit and not lines_needing_field_repair:
            return None, {
                "ok": True,
                "already_on_khata": True,
                "ledger_id": ledger_ref.id,
                "amount": total_due / 100,
                "new_balance": float(ledger_data.get("balance") or 0),
            }

        timestamp = now_iso()
        if not lines_needing_credit:
            for t_ref, t_order, remaining, already_paid in lines_needing_field_repair:
                tx.update(t_ref, legacy_patch(t_order, {
                    "payment_method": "khata",
                    "khata_ledger_id": ledger_ref.id,
                    "khata_credited_paise": remaining,
                    "due_amount": remaining / 100,
                    "payment_status": "partially_paid" if already_paid > 0 else "pending",
                    "updated_at": timestamp,
                }))
            return None, {
                "ok": True,
                "already_on_khata": True,
                "repaired_order_fields": True,
                "ledger_id": ledger_ref.id,
                "amount": total_due / 100,
                "new_balance": float(ledger_data.get("balance") or 0),
            }

        credit_sig = ",".join(
            f"{t_ref.id}:{missing_paise}"
            for t_ref, _, _, _, missing_paise in sorted(lines_needing_credit, key=lambda x: x[0].id)
        )
        txn_key = hashlib.sha256(f"{batch_id or ref.id}:{ledger_ref.id}:{credit_sig}".encode()).hexdigest()[:24]
        base_txn_id = f"order_khata_{txn_key}"
        voided_count = sum(
            1
            for t_snap in ledger_txns
            if t_snap.id.startswith(base_txn_id)
            and (t_snap.to_dict() or {}).get("status") == "voided"
        )
        txn_id = f"{base_txn_id}_r{voided_count}" if voided_count > 0 else base_txn_id
        txn_ref = doc(KHATA_TRANSACTIONS, txn_id)
        existing_txn = txn_ref.get(transaction=tx)
        if existing_txn.exists:
            existing = existing_txn.to_dict() or {}
            if existing.get("status") == "confirmed":
                return None, {
                    "ok": True,
                    "already_on_khata": True,
                    "ledger_id": ledger_ref.id,
                    "transaction_id": txn_ref.id,
                    "amount": existing.get("amount", credit_due / 100),
                    "new_balance": existing.get("new_balance", float(ledger_data.get("balance") or 0)),
                }

        current_bal = _money_paise(ledger_data.get("balance", 0), allow_zero=True) if ledger_exists else 0
        new_bal = current_bal + credit_due
        if new_bal > _MAX_PAISE:
            raise KhataError("Khata balance exceeds supported limit", 409)
        if ledger_exists and ledger_data.get("credit_limit") is not None:
            limit_paise = _money_paise(ledger_data["credit_limit"], allow_zero=True)
            if new_bal > limit_paise:
                raise KhataError("Khata balance exceeds customer credit limit", 409)

        if not ledger_exists:
            tx.set(ledger_ref, {
                "vendor_id": order["vendor_id"],
                "customer_id": order["customer_id"],
                "balance": new_bal / 100,
                "status": "active",
                "created_at": timestamp,
                "updated_at": timestamp,
            })
        else:
            tx.update(ledger_ref, {"balance": new_bal / 100, "status": "active", "updated_at": timestamp})

        order_ref_text = order.get("order_reference") or ref.id
        tx.create(txn_ref, {
            "ledger_id": ledger_ref.id,
            "vendor_id": order["vendor_id"],
            "customer_id": order["customer_id"],
            "type": "credit",
            "amount": credit_due / 100,
            "order_id": ref.id,
            "order_ids": sorted(t_ref.id for t_ref, _, _, _, _ in lines_needing_credit),
            "order_allocations": {
                t_ref.id: missing_paise / 100
                for t_ref, _, _, _, missing_paise in sorted(lines_needing_credit, key=lambda x: x[0].id)
            },
            "order_reference": order_ref_text,
            "description": f"Order #{order_ref_text} recorded on Khata",
            "payment_method": "khata",
            "status": "confirmed",
            "recorded_by": g.user_id,
            "created_at": timestamp,
            "previous_balance": current_bal / 100,
            "new_balance": new_bal / 100,
        })

        for t_ref, t_order, remaining, already_paid in unpaid_lines:
            tx.update(t_ref, legacy_patch(t_order, {
                "payment_method": "khata",
                "khata_ledger_id": ledger_ref.id,
                "khata_credited_paise": remaining,
                "due_amount": remaining / 100,
                "payment_status": "partially_paid" if already_paid > 0 else "pending",
                "updated_at": timestamp,
            }))

        event = notification_data(
            order["customer_id"],
            "khata_transaction",
            "Order added to Khata",
            f"INR {credit_due / 100:.2f} for Order #{order_ref_text} was recorded on your Khata.",
            ref.id,
        )
        tx.set(col(NOTIFICATIONS).document(), event)
        return event, {
            "ok": True,
            "already_on_khata": False,
            "ledger_id": ledger_ref.id,
            "transaction_id": txn_ref.id,
            "amount": credit_due / 100,
            "previous_balance": current_bal / 100,
            "new_balance": new_bal / 100,
        }

    event, body = record(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(body)


@vendors_bp.get("/vendors/khata/order-requests")
@require_role("vendor")
def list_khata_order_requests():
    status_filter = request.args.get("status")
    items = []
    for d in col("khata_order_requests").where(filter=FieldFilter("vendor_id", "==", g.user_id)).stream():
        item = to_dict(d)
        if status_filter and item.get("status") != status_filter:
            continue
        # The request row intentionally stores IDs and totals only. Enrich it
        # with a vendor-safe line summary so the owner can review what is being
        # approved without exposing unrelated order/customer fields.
        order_summaries = []
        order_ids = item.get("order_ids") if isinstance(item.get("order_ids"), list) else []
        for order_id in order_ids:
            if not isinstance(order_id, str) or not order_id or "/" in order_id:
                continue
            order_snap = doc(CUSTOMER_ORDERS, order_id).get()
            if not order_snap.exists:
                continue
            order = order_snap.to_dict() or {}
            if (
                order.get("vendor_id") != g.user_id
                or order.get("khata_request_id") != item.get("request_id")
            ):
                continue
            order_summaries.append({
                "id": order_id,
                "item_name": order.get("item_name") or "Product",
                "item_description": order.get("item_description") or "",
                "quantity": order.get("quantity", 1),
                "quantity_label": quantity_label(order.get("quantity", 1), order),
                "total_price": order.get("total_price", 0),
            })
        item["orders"] = order_summaries
        items.append(item)
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return jsonify(items)


@vendors_bp.post("/vendors/khata/order-requests/<request_id>/decision")
@require_role("vendor")
def decide_khata_order_request(request_id):
    clean_req_id = _identifier(request_id, "request_id")
    payload = _payload()
    decision = payload.get("decision")
    if decision not in {"accepted", "rejected"}:
        raise KhataError("decision must be 'accepted' or 'rejected'")
    reason = _text(payload.get("reason"), "reason", 500)
    req_ref = doc("khata_order_requests", clean_req_id)
    notif_ref = col(NOTIFICATIONS).document()
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def decide(tx):
        req_snap = req_ref.get(transaction=tx)
        if not req_snap.exists:
            raise KhataError("Khata order request not found", 404)
        req_data = req_snap.to_dict() or {}
        if req_data.get("vendor_id") != g.user_id:
            raise KhataError("Not your Khata order request", 403)
        current_status = req_data.get("status")
        if current_status == decision:
            return {**req_data, "uid": clean_req_id}, None
        if current_status != "pending":
            raise KhataError(f"Khata order request already {current_status}", 409)

        order_ids = list(req_data.get("order_ids") or [])
        if not order_ids:
            raise KhataError("Khata order request has no orders; reconciliation required", 409)
        order_refs = [doc(CUSTOMER_ORDERS, oid) for oid in order_ids]
        order_snaps = [o_ref.get(transaction=tx) for o_ref in order_refs]
        orders = []
        for o_ref, o_snap in zip(order_refs, order_snaps):
            if not o_snap.exists:
                raise KhataError("Referenced order not found", 404)
            o_data = o_snap.to_dict() or {}
            if o_data.get("vendor_id") != g.user_id:
                raise KhataError("Not your order", 403)
            if o_data.get("khata_approval_status") != "pending":
                raise KhataError("Order is no longer pending Khata approval", 409)
            orders.append((o_ref, o_data))

        timestamp = now_iso()
        if decision == "rejected":
            item_snaps = {
                o_data["item_id"]: doc(SHOP_ITEMS, o_data["item_id"]).get(transaction=tx)
                for _, o_data in orders
                if o_data.get("item_id")
            }
            for o_ref, o_data in orders:
                tx.update(o_ref, legacy_patch(o_data, {
                    "khata_approval_status": "rejected",
                    "status": "rejected",
                    "due_amount": 0.0,
                    "rejected_at": timestamp,
                    "rejection_reason": reason,
                    "updated_at": timestamp,
                }))
                item_id = o_data.get("item_id")
                item_snap = item_snaps.get(item_id)
                if item_snap and item_snap.exists:
                    item_data = item_snap.to_dict() or {}
                    if item_data.get("stock_quantity") is not None:
                        restored = int(item_data["stock_quantity"]) + int(o_data.get("quantity") or 0)
                        tx.update(item_snap.reference, {
                            "stock_quantity": restored,
                            "is_available": restored > 0 and item_data.get("disabled_by_admin") is not True,
                            "updated_at": timestamp,
                        })
            changes = {
                "status": "rejected",
                "decision_reason": reason,
                "reviewed_by": g.user_id,
                "reviewed_at": timestamp,
                "updated_at": timestamp,
            }
            tx.update(req_ref, changes)
            event = notification_data(
                req_data["customer_id"],
                "khata_order_rejected",
                "Khata order declined",
                f"Your Khata order request #{req_data.get('order_reference') or clean_req_id} was declined.",
                order_ids[0],
            )
            tx.set(notif_ref, event)
            return {**req_data, **changes, "uid": clean_req_id}, event

        vendor_id = req_data["vendor_id"]
        customer_id = req_data["customer_id"]
        v_party, c_party = _parties_txn(tx, vendor_id, customer_id, allow_same_party=True)
        ledger_ref, ledger_data, ledger_exists = lookup_ledger_txn(tx, vendor_id, customer_id)
        if ledger_exists and ledger_data.get("status") not in {None, "active", "settled"}:
            raise KhataError("Customer Khata ledger is not active", 409)
        debt = sum(_money_paise(o_data.get("total_price"), allow_zero=True) for _, o_data in orders)
        current_bal = int(round(float(ledger_data.get("balance") or 0) * 100)) if ledger_exists else 0
        advance_remaining = max(-current_bal, 0)
        new_bal = current_bal + debt
        if new_bal > _MAX_PAISE:
            raise KhataError("Khata balance exceeds supported limit", 409)
        if ledger_exists and ledger_data.get("credit_limit") is not None:
            limit_paise = _money_paise(ledger_data["credit_limit"], allow_zero=True)
            if new_bal > limit_paise:
                raise KhataError(
                    "Khata balance exceeds customer credit limit; customer must request a limit increase",
                    409,
                )

        if not ledger_exists:
            tx.set(ledger_ref, {
                "vendor_id": vendor_id,
                "vendor_name": _name(v_party, vendor=True),
                "customer_id": customer_id,
                "customer_name": _name(c_party),
                "balance": new_bal / 100,
                "status": "active",
                "created_at": timestamp,
                "updated_at": timestamp,
            })
        else:
            tx.update(ledger_ref, {"balance": new_bal / 100, "status": "active", "updated_at": timestamp})

        batch_id = req_data.get("batch_id") or clean_req_id
        for o_ref, o_data in orders:
            line_paise = _money_paise(o_data.get("total_price"), allow_zero=True)
            applied_advance = min(advance_remaining, line_paise)
            advance_remaining -= applied_advance
            next_due = max(line_paise - applied_advance, 0)
            lifecycle_state, next_status = transition(project(o_data), "accept")
            patch_fields = {
                "khata_approval_status": "accepted",
                "status": next_status,
                "lifecycle": lifecycle_state,
                "khata_ledger_id": ledger_ref.id,
                "khata_credited_paise": line_paise,
                "approved_at": timestamp,
                "approved_by": g.user_id,
                "updated_at": timestamp,
            }
            if applied_advance > 0:
                patch_fields["partial_amount_paid"] = applied_advance / 100
                patch_fields["due_amount"] = next_due / 100
                patch_fields["payment_status"] = "paid" if next_due == 0 else "partially_paid"
                patch_fields["khata_last_payment_status"] = "fully_settled" if next_due == 0 else "partially_settled"
            tx.update(o_ref, legacy_patch(o_data, patch_fields))
            if line_paise > 0:
                tx.create(doc(KHATA_TRANSACTIONS, f"order_{o_ref.id}"), {
                    "ledger_id": ledger_ref.id,
                    "vendor_id": vendor_id,
                    "customer_id": customer_id,
                    "type": "credit",
                    "amount": line_paise / 100,
                    "order_id": o_ref.id,
                    "order_reference": o_data.get("order_reference") or req_data.get("order_reference") or batch_id,
                    "batch_id": batch_id,
                    "item_name": o_data.get("item_name") or "Product",
                    "quantity_label": quantity_label(o_data.get("quantity", 1), o_data),
                    "description": f"{o_data.get('item_name') or 'Product'} · {quantity_label(o_data.get('quantity', 1), o_data)}",
                    "status": "confirmed",
                    "recorded_by": g.user_id,
                    "created_at": timestamp,
                })

        changes = {
            "status": "accepted",
            "ledger_id": ledger_ref.id,
            "approved_amount": debt / 100,
            "decision_reason": reason,
            "reviewed_by": g.user_id,
            "reviewed_at": timestamp,
            "updated_at": timestamp,
        }
        tx.update(req_ref, changes)
        tx.set(audit_ref, {
            "action": "khata_order_request_accepted",
            "request_id": clean_req_id,
            "ledger_id": ledger_ref.id,
            "vendor_id": vendor_id,
            "customer_id": customer_id,
            "order_ids": order_ids,
            "amount": debt / 100,
            "reviewed_by": g.user_id,
            "created_at": timestamp,
        })
        event = notification_data(
            customer_id,
            "khata_order_accepted",
            "Khata order accepted",
            f"Your Khata order #{req_data.get('order_reference') or clean_req_id} for INR {debt / 100:.2f} was accepted.",
            order_ids[0],
        )
        tx.set(notif_ref, event)
        return {**req_data, **changes, "uid": clean_req_id}, event

    body, event = decide(db().transaction())
    if event:
        deliver_push(event, lookup=doc)
    return jsonify(body)


_LOCATION_ADDRESS_FIELDS = (
    "house_number",
    "street",
    "area",
    "city",
    "district",
    "state",
    "pincode",
    "country",
)


def _compose_shop_address(details: dict) -> str:
    parts = [
        str(details.get(f) or "").strip()
        for f in _LOCATION_ADDRESS_FIELDS
        if str(details.get(f) or "").strip()
    ]
    return ", ".join(parts)


def _shop_location_response(user_id: str, data: dict) -> dict:
    details = dict(data.get("shop_address_details") or {})
    return {
        "vendor_id": user_id,
        "shop_name": data.get("shop_name") or data.get("full_name") or "",
        "shop_address": data.get("shop_address") or _compose_shop_address(details),
        "house_number": details.get("house_number") or "",
        "street": details.get("street") or "",
        "area": details.get("area") or "",
        "city": details.get("city") or data.get("city_name") or "",
        "district": details.get("district") or "",
        "state": details.get("state") or "",
        "pincode": details.get("pincode") or "",
        "country": details.get("country") or "",
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
        "location_source": data.get("location_source"),
        "location_updated_at": data.get("location_updated_at") or data.get("updated_at"),
    }


def _parse_coord(value, label: str, min_val: float, max_val: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise KhataError(f"{label} must be a valid number")
    num = float(value)
    if not math.isfinite(num) or num < min_val or num > max_val:
        raise KhataError(f"{label} must be between {min_val} and {max_val}")
    return num


@vendors_bp.get("/vendors/shop-location")
@require_role("vendor")
def get_vendor_shop_location():
    snap = doc(USERS, g.user_id).get()
    if not snap.exists:
        raise KhataError("Vendor profile not found", 404)
    return jsonify(_shop_location_response(g.user_id, snap.to_dict() or {}))


@vendors_bp.put("/vendors/shop-location")
@require_role("vendor")
def update_vendor_shop_location():
    payload = _payload()
    allowed = (
        {"shop_address", "latitude", "longitude", "location_source", "vendor_id", "shop_id"}
        | set(_LOCATION_ADDRESS_FIELDS)
    )
    if set(payload) - allowed:
        raise KhataError("Unsupported shop location fields")

    target_vendor_id = payload.get("vendor_id") or payload.get("shop_id")
    if target_vendor_id is not None and target_vendor_id != g.user_id:
        raise KhataError("Cannot update another vendor's shop location", 403)

    user_ref = doc(USERS, g.user_id)
    snap = user_ref.get()
    if not snap.exists:
        raise KhataError("Vendor profile not found", 404)
    existing = snap.to_dict() or {}
    existing_details = dict(existing.get("shop_address_details") or {})

    new_details = dict(existing_details)
    for field in _LOCATION_ADDRESS_FIELDS:
        if field in payload:
            val = _text(payload.get(field), field, 200)
            # Do not overwrite valid existing address parts with empty strings.
            if val:
                new_details[field] = val

    shop_address = existing.get("shop_address") or ""
    if "shop_address" in payload:
        candidate = _text(payload.get("shop_address"), "shop_address", 1000)
        if candidate:
            shop_address = candidate
    composed = _compose_shop_address(new_details)
    if not shop_address and composed:
        shop_address = composed
    elif ("shop_address" not in payload or not str(payload.get("shop_address") or "").strip()) and composed:
        shop_address = composed

    if not shop_address:
        raise KhataError("Shop address or structured address fields are required")

    has_lat = payload.get("latitude") is not None
    has_lng = payload.get("longitude") is not None
    if has_lat != has_lng:
        raise KhataError("Both latitude and longitude must be provided together")

    lat = existing.get("latitude")
    lng = existing.get("longitude")
    if has_lat and has_lng:
        lat = _parse_coord(payload.get("latitude"), "latitude", -90.0, 90.0)
        lng = _parse_coord(payload.get("longitude"), "longitude", -180.0, 180.0)
        if lat == 0.0 and lng == 0.0:
            raise KhataError("Valid non-zero latitude and longitude are required")

    location_source = existing.get("location_source")
    if "location_source" in payload and payload.get("location_source") is not None:
        src = _text(payload.get("location_source"), "location_source", 20).lower()
        if src not in {"gps", "manual"}:
            raise KhataError("location_source must be 'gps' or 'manual'")
        location_source = src
    elif has_lat and has_lng and not location_source:
        location_source = "manual"

    timestamp = now_iso()
    user_updates = {
        "shop_address": shop_address,
        "shop_address_details": new_details,
        "updated_at": timestamp,
        "location_updated_at": timestamp,
    }
    if new_details.get("city"):
        user_updates["city_name"] = new_details["city"]
    if lat is not None and lng is not None:
        user_updates["latitude"] = lat
        user_updates["longitude"] = lng
    if location_source:
        user_updates["location_source"] = location_source

    user_ref.set(user_updates, merge=True)

    item_updates = {
        "vendor_shop_description": shop_address,
        "vendor_address_details": new_details,
        "updated_at": timestamp,
    }
    if lat is not None and lng is not None:
        item_updates["vendor_latitude"] = lat
        item_updates["vendor_longitude"] = lng
    for item in col(SHOP_ITEMS).where(filter=FieldFilter("vendor_id", "==", g.user_id)).stream():
        item.reference.set(item_updates, merge=True)

    merged = {**existing, **user_updates}
    return jsonify({"ok": True, **_shop_location_response(g.user_id, merged)})
