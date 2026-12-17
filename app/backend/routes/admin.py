import hashlib
from auth_utils import (
    require_role,
    verify_password,
    hash_password,
    log_admin_action,
    normalize_audit_log,
    AUDIT_LOGS,
)
from services.maintenance_service import (
    ALLOWED_AUDIENCES,
    DEFAULT_MESSAGE,
    DEFAULT_TIMEZONE,
    DEFAULT_TITLE,
    dispatch_maintenance_notifications,
    end_maintenance_window,
    evaluate_maintenance_state,
    extend_maintenance_window,
    format_local_window,
    new_event_id,
    parse_utc,
    public_maintenance_payload,
    sync_maintenance_transitions,
    utc_now,
)
from db import (
    CUSTOMER_ORDERS,
    SHOP_ITEMS,
    USERS,
    VENDOR_SUBSCRIPTIONS,
    col,
    doc,
    now_iso,
    to_dict,
    NOTIFICATIONS,
    SUPPORT_TICKETS,
    APP_SETTINGS,
    KHATA_LEDGERS,
    KHATA_TRANSACTIONS
)
from notification_delivery import deliver_push
from flask import Blueprint, jsonify, request, g
from firebase_admin import firestore
from db import db
from routes.khata import KhataError, _khata_error, _payload, _identifier, _text, _money_paise
from routes.vendors import _item_patch, _stock
import subscription_service as subscriptions
from routes.subscriptions import subscription_error
from routes.measurement import metadata, acknowledge
from google.cloud.firestore_v1.base_query import FieldFilter

admin_bp = Blueprint("admin", __name__)
admin_bp.register_error_handler(KhataError, _khata_error)
admin_bp.register_error_handler(subscriptions.SubscriptionError, subscription_error)
_ROLES = {"customer", "vendor", "service", "admin", "super_admin"}


def _user_changes(body, vendor_only=False):
    allowed = {"full_name", "email", "phone", "is_suspended"} | (set() if vendor_only else {"role"})
    if set(body) - allowed or not body:
        raise KhataError("Unsupported or missing user fields")
    changes = {}
    for field, maximum in (("full_name", 200), ("email", 254), ("phone", 40)):
        if field in body:
            changes[field] = _text(body[field], field, maximum)
            if not changes[field]:
                raise KhataError(f"{field} must not be empty")
            if field == "email":
                if "@" not in changes[field] or " " in changes[field]:
                    raise KhataError("A valid email is required")
                changes[field] = changes[field].lower()
    if "role" in body:
        if not isinstance(body["role"], str) or body["role"] not in _ROLES:
            raise KhataError("Invalid role")
        changes["role"] = body["role"]
    if "is_suspended" in body:
        if not isinstance(body["is_suspended"], bool):
            raise KhataError("is_suspended must be boolean")
        changes["is_suspended"] = body["is_suspended"]
    return changes


def _mutate_user(user_id, changes=None, *, delete=False, vendor_only=False, action="Update User"):
    ref = doc(USERS, _identifier(user_id, "user_id"))
    audit_ref = col(AUDIT_LOGS).document()
    changes = dict(changes or {})

    @firestore.transactional
    def mutate(tx):
        actor_snap = doc(USERS, g.user_id).get(transaction=tx)
        snapshot = ref.get(transaction=tx)
        actor = actor_snap.to_dict() or {}
        if not actor_snap.exists or actor.get("role") not in {"admin", "super_admin"} or actor.get("is_suspended"):
            raise KhataError("Administrative account is unavailable", 403)
        if not snapshot.exists:
            raise KhataError("User not found", 404)
        target = snapshot.to_dict() or {}
        current_role = target.get("role") or target.get("suspended_role")
        if vendor_only and current_role != "vendor":
            raise KhataError("Vendor not found", 404)
        if (current_role in {"admin", "super_admin"} or "role" in changes and changes["role"] != current_role) and actor.get("role") != "super_admin":
            raise KhataError("Only a super admin can manage administrative accounts or change roles", 403)
        dangerous = delete or changes.get("is_suspended") is True or "role" in changes and changes["role"] != current_role
        if user_id == g.user_id and dangerous:
            raise KhataError("You cannot remove, suspend or demote your own administrative account", 409)
        if current_role == "super_admin" and dangerous and not target.get("is_suspended"):
            supers = list(tx.get(col(USERS).where(filter=FieldFilter("role", "==", "super_admin"))))
            if sum(1 for snap in supers if not (snap.to_dict() or {}).get("is_suspended")) <= 1:
                raise KhataError("At least one active super admin must remain", 409)
        if "email" in changes:
            duplicate = list(tx.get(col(USERS).where(filter=FieldFilter("email", "==", changes["email"]))))
            if any(snap.id != user_id for snap in duplicate):
                raise KhataError("Email already belongs to another account", 409)
        activate_subscription = subscriptions.vendor_activation_plan(tx, user_id, g.user_id, lookup=doc) if not delete and changes.get("role") == "vendor" and current_role != "vendor" else (lambda: None)
        updates = {**changes, "updated_at": now_iso()}
        if "is_suspended" in changes:
            updates.update({"suspended_role": current_role if changes["is_suspended"] else None,
                            "suspended_at": now_iso() if changes["is_suspended"] else None})
            if not changes["is_suspended"] and not target.get("role") and current_role in _ROLES:
                updates["role"] = current_role
        if delete:
            tx.delete(ref)
        else:
            tx.update(ref, updates)
        activate_subscription()
        tx.set(audit_ref, {"admin_id": g.user_id, "admin_email": actor.get("email", ""), "action": action,
                           "target_id": user_id, "target_type": "vendor" if vendor_only else "user", "created_at": now_iso()})
    mutate(db().transaction())


def _safe_user(snapshot):
    return {key: value for key, value in to_dict(snapshot).items()
            if not any(secret in key.lower() for secret in ("password", "token", "secret", "otp"))}


def _paid_revenue(order):
    if order.get("payment_status") != "paid" or order.get("refund_status") in {"refunded", "completed"}:
        return 0
    try:
        return _money_paise(order.get("total_price", 0), allow_zero=True)
    except KhataError:
        return 0


def _existing_update(collection, identifier, changes):
    ref = doc(collection, _identifier(identifier, "id"))
    @firestore.transactional
    def update(tx):
        if not ref.get(transaction=tx).exists:
            raise KhataError("Record not found", 404)
        tx.update(ref, {**changes, "updated_at": now_iso()})
    update(db().transaction())



def _users_by_role(role: str, include_suspended: bool = False):
    target_roles = [role]
    if role == "vendor":
        target_roles = ["vendor", "shop_owner", "seller", "merchant"]
    elif role == "service":
        target_roles = ["service", "provider"]

    users = []
    seen = set()

    for r in target_roles:
        query = col(USERS).where(filter=FieldFilter("role", "==", r))
        for d in query.stream():
            if d.id not in seen:
                seen.add(d.id)
                users.append(_safe_user(d))

    if include_suspended:
        for r in target_roles:
            suspended_query = col(USERS).where(
                filter=FieldFilter("suspended_role", "==", r)
            )
            for d in suspended_query.stream():
                if d.id not in seen:
                    seen.add(d.id)
                    users.append(_safe_user(d))
    return users


@admin_bp.get("/admin/customers/<user_id>")
@admin_bp.get("/admin/users/<user_id>")
@require_role("admin", "super_admin")
def get_customers(user_id):
    snapshot = doc(USERS, user_id).get()

    if not snapshot.exists:
        return jsonify({
            "detail": "User not found",
        }), 404

    user = to_dict(snapshot)

    user.pop("password_hash", None)

    return jsonify({
        "uid": user.get("uid", snapshot.id),
        "full_name": user.get("full_name", ""),
        "email": user.get("email", ""),
        "phone": user.get("phone", ""),
        "role": user.get("role", ""),
        "is_suspended": bool(user.get("is_suspended", False)),
    })


@admin_bp.put("/admin/customers/<user_id>")
@admin_bp.put("/admin/users/<user_id>")
@require_role("admin", "super_admin")
def update_customer(user_id):
    _mutate_user(user_id, _user_changes(_payload()))
    return jsonify({"success": True})


@admin_bp.delete("/admin/customers/<user_id>")
@admin_bp.delete("/admin/users/<user_id>")
@require_role("admin", "super_admin")
def delete_customer(user_id):
    _mutate_user(user_id, delete=True, action="Delete User")
    return jsonify({"success": True})


@admin_bp.get("/admin/stats")
@require_role("admin", "super_admin")
def get_stats():
    vendors = list(
        col(USERS)
        .where(filter=FieldFilter("role", "==", "vendor"))
        .stream()
    )

    customers = list(
        col(USERS)
        .where(filter=FieldFilter("role", "==", "customer"))
        .stream()
    )

    active_subs = list(
        col(VENDOR_SUBSCRIPTIONS)
        .where(filter=FieldFilter("status", "==", "active"))
        .stream()
    )

    total_revenue = 0
    total_orders = 0

    pending_orders = 0
    confirmed_orders = 0
    delivered_orders = 0
    cancelled_orders = 0

    for d in col(CUSTOMER_ORDERS).stream():

        total_orders += 1

        data = d.to_dict() or {}

        status = str(
            data.get("status", "")
        ).lower()

        if status == "pending":
            pending_orders += 1

        elif status in {"confirmed", "accepted", "packed"}:
            confirmed_orders += 1

        elif status in {"delivered", "completed"}:
            delivered_orders += 1

        elif status == "cancelled":
            cancelled_orders += 1

        total_revenue += _paid_revenue(data) / 100

    return jsonify({
        "vendor_count": len(vendors),
        "customer_count": len(customers),
        "total_orders": total_orders,
        "active_subscriptions": len(active_subs),
        "pending_orders": pending_orders,
        "confirmed_orders": confirmed_orders,
        "delivered_orders": delivered_orders,
        "cancelled_orders": cancelled_orders,
        "total_revenue": total_revenue,
    })


@admin_bp.get("/admin/vendors")
@require_role("admin", "super_admin")
def list_vendors():
    search = (request.args.get("search") or request.args.get("q") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()

    vendors = _users_by_role("vendor", include_suspended=True)
    formatted = []
    for v in vendors:
        v.pop("password_hash", None)
        uid = v.get("uid")
        is_suspended = bool(v.get("is_suspended", False))

        full_name = v.get("full_name") or v.get("name") or v.get("username") or v.get("shop_name") or "Vendor"
        shop_name = v.get("shop_name") or ""
        email = v.get("email") or ""
        phone = v.get("phone") or ""

        if status_filter == "active" and is_suspended:
            continue
        if status_filter == "suspended" and not is_suspended:
            continue

        if search:
            searchable = f"{full_name} {shop_name} {email} {phone} {uid}".lower()
            if search not in searchable:
                continue

        record = {
            **v,
            "id": uid,
            "uid": uid,
            "full_name": full_name,
            "shop_name": shop_name,
            "email": email,
            "phone": phone,
            "role": "vendor",
            "is_suspended": is_suspended,
            "shop_address": v.get("shop_address") or v.get("address") or "",
            "country": v.get("country") or v.get("shop_country") or "",
            "state": v.get("state") or v.get("shop_state") or "",
            "district": v.get("district") or v.get("shop_district") or "",
            "taluk": v.get("taluk") or v.get("shop_taluk") or "",
            "city": v.get("city") or v.get("shop_city") or v.get("city_id") or "",
            "postal_code": v.get("postal_code") or v.get("shop_postal_code") or "",
            "latitude": v.get("latitude") if v.get("latitude") is not None else v.get("shop_latitude"),
            "longitude": v.get("longitude") if v.get("longitude") is not None else v.get("shop_longitude"),
            "accuracy_meters": v.get("accuracy_meters"),
            "coverage_status": v.get("coverage_status") or "covered",
            "created_at": v.get("created_at") or "",
            "verification_status": v.get("verification_status") or ("verified" if not is_suspended else "unverified"),
            "shop_application_status": v.get("shop_application_status") or "approved",
        }
        formatted.append(record)

    formatted.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return jsonify(formatted)



@admin_bp.get("/admin/vendors/<vendor_id>")
@require_role("admin", "super_admin")
def get_vendor(vendor_id):
    snapshot = doc(USERS, vendor_id).get()

    if not snapshot.exists:
        return jsonify({
            "detail": "Vendor not found",
        }), 404

    vendor = to_dict(snapshot)

    valid_roles = {"vendor", "shop_owner", "seller", "merchant"}
    if (
        vendor.get("role") not in valid_roles
        and vendor.get("suspended_role") not in valid_roles
    ):
        return jsonify({
            "detail": "Vendor not found",
        }), 404

    vendor.pop("password_hash", None)
    is_suspended = bool(vendor.get("is_suspended", False))
    full_name = vendor.get("full_name") or vendor.get("name") or vendor.get("username") or vendor.get("shop_name") or "Vendor"
    shop_name = vendor.get("shop_name") or ""
    email = vendor.get("email") or ""
    phone = vendor.get("phone") or ""

    return jsonify({
        **vendor,
        "id": vendor.get("uid", snapshot.id),
        "uid": vendor.get("uid", snapshot.id),
        "full_name": full_name,
        "shop_name": shop_name,
        "email": email,
        "phone": phone,
        "role": "vendor",
        "is_suspended": is_suspended,
        "shop_address": vendor.get("shop_address") or vendor.get("address") or "",
        "country": vendor.get("country") or vendor.get("shop_country") or "",
        "state": vendor.get("state") or vendor.get("shop_state") or "",
        "district": vendor.get("district") or vendor.get("shop_district") or "",
        "taluk": vendor.get("taluk") or vendor.get("shop_taluk") or "",
        "city": vendor.get("city") or vendor.get("shop_city") or vendor.get("city_id") or "",
        "postal_code": vendor.get("postal_code") or vendor.get("shop_postal_code") or "",
        "latitude": vendor.get("latitude") if vendor.get("latitude") is not None else vendor.get("shop_latitude"),
        "longitude": vendor.get("longitude") if vendor.get("longitude") is not None else vendor.get("shop_longitude"),
        "accuracy_meters": vendor.get("accuracy_meters"),
        "coverage_status": vendor.get("coverage_status") or "covered",
        "created_at": vendor.get("created_at") or "",
        "verification_status": vendor.get("verification_status") or ("verified" if not is_suspended else "unverified"),
        "shop_application_status": vendor.get("shop_application_status") or "approved",
    })

@admin_bp.put("/admin/vendors/<vendor_id>")
@require_role("admin", "super_admin")
def update_vendor(vendor_id):
    _mutate_user(vendor_id, _user_changes(_payload(), vendor_only=True), vendor_only=True, action="Update Vendor")
    return jsonify({"success": True})


@admin_bp.delete("/admin/vendors/<vendor_id>")
@require_role("admin", "super_admin")
def delete_vendor(vendor_id):
    _mutate_user(vendor_id, delete=True, vendor_only=True, action="Delete Vendor")
    return jsonify({"success": True})


@admin_bp.post("/admin/vendors/<vendor_id>/suspend")
@require_role("admin", "super_admin")
def suspend_vendor(vendor_id):
    _mutate_user(vendor_id, {"is_suspended": True}, vendor_only=True, action="Suspend Vendor")
    return jsonify({"success": True, "ok": True})


@admin_bp.post("/admin/vendors/<vendor_id>/unsuspend")
@require_role("admin", "super_admin")
def unsuspend_vendor(vendor_id):
    _mutate_user(vendor_id, {"is_suspended": False}, vendor_only=True, action="Unsuspend Vendor")
    return jsonify({"success": True, "ok": True})


@admin_bp.get("/admin/customers")
@admin_bp.get("/admin/users")
@require_role("admin", "super_admin")
def list_customers():
    customers = _users_by_role("customer")
    for c in customers:
        c.pop("password_hash", None)
        c["id"] = c.get("uid")
        # Compute lightweight orders_count; safe for small datasets.
        orders_query = col(CUSTOMER_ORDERS).where(
            filter=FieldFilter("customer_id", "==", c["id"])
        )
        c["orders_count"] = sum(1 for _ in orders_query.stream())
    return jsonify(customers)


@admin_bp.post("/admin/customers/<user_id>/suspend")
@admin_bp.post("/admin/users/<user_id>/suspend")
@require_role("admin", "super_admin")
def suspend_customers(user_id):
    _mutate_user(user_id, {"is_suspended": True}, vendor_only=False, action="Suspend User")
    return jsonify({"success": True, "ok": True})


@admin_bp.post("/admin/customers/<user_id>/unsuspend")
@admin_bp.post("/admin/users/<user_id>/unsuspend")
@require_role("admin", "super_admin")
def unsuspend_customers(user_id):
    _mutate_user(user_id, {"is_suspended": False}, vendor_only=False, action="Unsuspend User")
    return jsonify({"success": True, "ok": True})


@admin_bp.get("/admin/orders")
@require_role("admin", "super_admin")
def admin_orders():
    docs = col(CUSTOMER_ORDERS).stream()

    orders = []

    for doc_snap in docs:
        data = to_dict(doc_snap)

        customer_name = data.get("customer_name")
        if not isinstance(customer_name, str):
            data["customer_name"] = ""

        vendor_name = data.get("vendor_name")
        if not isinstance(vendor_name, str):
            data["vendor_name"] = ""

        item_name = data.get("item_name")
        if not isinstance(item_name, str):
            data["item_name"] = ""

        status = data.get("status")
        if not isinstance(status, str):
            data["status"] = ""

        orders.append(data)

    return jsonify(orders)


@admin_bp.get("/admin/products")
@require_role("admin", "super_admin")
def admin_products():
    docs = col(SHOP_ITEMS).stream()

    products = []

    for doc_snap in docs:
        product = to_dict(doc_snap)

        image_urls = product.get("image_urls") or []
        if not isinstance(image_urls, list):
            image_urls = []

        if product.get("track_stock") is False or product.get("stock_quantity") is None:
            product["track_stock"] = False
            product["has_stock"] = True
            product["stock_status"] = "Optional"
        else:
            try:
                stock = _stock(product.get("stock_quantity", 0))
            except KhataError:
                stock = 0
            product["track_stock"] = True
            product["has_stock"] = stock > 0
            product["stock_status"] = (
                "Out of Stock"
                if stock <= 0
                else (
                    "Low Stock"
                    if stock < 10
                    else "In Stock"
                )
            )

        product["total_images"] = len(image_urls)

        product["primary_image"] = (
            image_urls[0] if image_urls else ""
        )

        product["status"] = (
            "Available"
            if product.get("is_available", True)
            else "Disabled"
        )

        products.append(product)

    products.sort(
        key=lambda x: x.get("updated_at") or "",
        reverse=True,
    )

    return jsonify(products)


@admin_bp.get("/admin/products/<product_id>")
@require_role("admin", "super_admin")
def get_product(product_id):
    snapshot = doc(SHOP_ITEMS, product_id).get()

    if not snapshot.exists:
        return jsonify(
            {
                "detail": "Product not found"
            }
        ), 404

    product = to_dict(snapshot)

    images = product.get("image_urls") or []
    if not isinstance(images, list):
        images = []

    if product.get("track_stock") is False or product.get("stock_quantity") is None:
        product["track_stock"] = False
        product["has_stock"] = True
    else:
        try:
            stock = _stock(product.get("stock_quantity", 0))
        except KhataError:
            stock = 0
        product["track_stock"] = True
        product["has_stock"] = stock > 0

    product["total_images"] = len(images)

    product["primary_image"] = (
        images[0] if images else ""
    )

    product["status"] = (
        "Available"
        if product.get("is_available", True)
        else "Disabled"
    )

    return jsonify(product)


import uuid


@admin_bp.post("/admin/products")
@require_role("admin", "super_admin")
def create_product():
    body = _payload()
    idem_key = (request.headers.get("Idempotency-Key") or body.get("request_id") or "").strip()
    vendor_id = _identifier(body.get("vendor_id"), "vendor_id")
    editable = {key: value for key, value in body.items() if key not in {"vendor_id", "vendor_name", "vendor_email", "vendor_phone", "vendor_shop_description", "request_id"}}
    product = _item_patch(editable, creating=True)
    if product.get("is_available") and product.get("track_stock", True) and product.get("stock_quantity") == 0:
        raise KhataError("An item with no stock cannot be available")
    if idem_key:
        det_id = "prod_" + hashlib.sha256(f"{g.user_id}:{vendor_id}:{idem_key}".encode("utf-8")).hexdigest()[:24]
        ref = doc(SHOP_ITEMS, det_id)
    else:
        ref = col(SHOP_ITEMS).document()
    @firestore.transactional
    def create(tx):
        if idem_key:
            existing = ref.get(transaction=tx)
            if existing.exists:
                return True
        snap = doc(USERS, vendor_id).get(transaction=tx)
        vendor = snap.to_dict() or {}
        if not snap.exists or vendor.get("role") != "vendor" or vendor.get("is_suspended"):
            raise KhataError("Vendor is unavailable", 404)
        apply_usage = subscriptions.catalog_change_plan(tx, vendor_id, delta=1, lookup=doc)
        tx.set(ref, {**product, "vendor_id": vendor_id, "vendor_name": vendor.get("shop_name") or vendor.get("full_name"),
                     "vendor_phone": vendor.get("phone"), "vendor_email": vendor.get("email"), "city_id": vendor.get("city_id"),
                     "vendor_shop_description": vendor.get("shop_address"), "created_at": now_iso(), "updated_at": now_iso()})
        apply_usage()
        return False
    already_existed = create(db().transaction())
    if not already_existed:
        log_admin_action(g.user_id, getattr(g, "user_email", ""), "Create Product", ref.id, "product")
    return jsonify({"success": True, "uid": ref.id, "already_exists": already_existed})


@admin_bp.put("/admin/products/<product_id>")
@require_role("admin", "super_admin")
def update_product(product_id):
    changes = _item_patch(_payload())
    ref = doc(SHOP_ITEMS, _identifier(product_id, "product_id"))
    @firestore.transactional
    def update(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Product not found", 404)
        current = snap.to_dict() or {}
        combined = {**current, **changes}
        metadata(combined)
        if metadata(current)["stock_unit"] != metadata(combined)["stock_unit"]:
            raise KhataError("Create a new product to change its inventory measurement", 409)
        if any(field in changes for field in ("stock_quantity", "low_stock_threshold")):
            acknowledge(current, changes.get("stock_unit"))
        track_stock = changes.get("track_stock", current.get("track_stock", True))
        stock_val = changes["stock_quantity"] if "stock_quantity" in changes else current.get("stock_quantity", 0)
        if changes.get("is_available") is True and track_stock is not False and stock_val is not None and _stock(stock_val) == 0:
            raise KhataError("An item with no stock cannot be available")
        tx.update(ref, {**changes, "updated_at": now_iso()})
    update(db().transaction())
    log_admin_action(g.user_id, getattr(g, "user_email", ""), "Update Product", product_id, "product")
    return jsonify({"success": True})


@admin_bp.get("/admin/analytics")
@require_role("admin", "super_admin")
def analytics():
    vendors = list(
        col(USERS).where(
            filter=FieldFilter("role", "==", "vendor")
        ).stream()
    )

    customers = list(
        col(USERS).where(
            filter=FieldFilter("role", "==", "customer")
        ).stream()
    )

    orders = list(col(CUSTOMER_ORDERS).stream())

    revenue = 0.0

    for d in orders:
        data = d.to_dict() or {}

        revenue += _paid_revenue(data) / 100

    return jsonify({
        "vendors": len(vendors),
        "customers": len(customers),
        "orders": len(orders),
        "revenue": revenue,
    })




@admin_bp.post("/admin/notifications/send")
@require_role("admin", "super_admin")
def send_notification():
    data = _payload()

    title = _text(data.get("title"), "title", 200)
    message = _text(data.get("message"), "message", 4000)
    target = _text(data.get("target", "all"), "target", 20).lower()



    if not title:
        return jsonify({"detail": "Title is required"}), 400

    if not message:
        return jsonify({"detail": "Message is required"}), 400

    users_query = col(USERS)

    # Customers
    if target in ("customer", "customers"):
        users_query = users_query.where(
            filter=FieldFilter("role", "==", "customer")
        )

    # Vendors
    elif target in ("vendor", "vendors"):
        users_query = users_query.where(
            filter=FieldFilter("role", "==", "vendor")
        )

    # Admins
    elif target in ("admin", "admins"):
        users_query = users_query.where(
            filter=FieldFilter("role", "in", ["admin", "super_admin"])
        )

    # Service Providers
    elif target in ("service", "services", "provider", "providers"):
        users_query = users_query.where(
            filter=FieldFilter("role", "==", "service")
        )

    # All users
    elif target == "all":
        pass

    else:
        return jsonify({"detail": f"Unknown target: {target}"}), 400

    users = list(users_query.stream())



    db = col(USERS)._client
    batch = db.batch()

    count = 0
    pending_pushes = []

    for user in users:
        if (user.to_dict() or {}).get("is_suspended"):
            continue
        ref = col(NOTIFICATIONS).document()

        batch.set(
            ref,
            {
                "uid": ref.id,
                "user_id": user.id,
                "title": title,
                "message": message,
                "body": message,
                "type": "announcement",
                "target": target,
                "is_read": False,
                "created_at": now_iso(),
            },
        )

        pending_pushes.append({"user_id": user.id, "type": "announcement", "title": title,
                               "body": message, "reference_id": ref.id})
        count += 1

        if count % 450 == 0:
            batch.commit()
            for event in pending_pushes:
                deliver_push(event, lookup=doc)
            pending_pushes.clear()
            batch = db.batch()

    if count % 450 != 0:
        batch.commit()
        for event in pending_pushes:
            deliver_push(event, lookup=doc)

    return jsonify(
        {
            "success": True,
            "sent": count,
            "target": target,
        }
    )


@admin_bp.get("/admin/notifications")
@require_role("admin", "super_admin")
def list_notifications():
    docs = col(NOTIFICATIONS).stream()

    notifications = []

    for d in docs:
        notifications.append(to_dict(d))

    return jsonify(notifications)


@admin_bp.get("/admin/support")
@require_role("admin", "super_admin")
def list_support_tickets():
    from routes.support import list_support_tickets as canonical_list
    return canonical_list.__wrapped__()


@admin_bp.post("/admin/support/reply")
@require_role("admin", "super_admin")
def reply_support_ticket():
    from routes.support import send_ticket_reply
    data = _payload()
    ticket_id = _identifier(data.get("ticket_id"), "ticket_id")
    reply = _text(data.get("reply"), "reply", 4000)
    if not reply:
        raise KhataError("reply is required")
    result, status = send_ticket_reply(ticket_id, reply, g.user_id,
        getattr(g, "user_email", ""), getattr(g, "user_name", ""), request.headers.get("Idempotency-Key"))
    return jsonify(result), status


@admin_bp.post("/admin/support/create")
@require_role("admin", "super_admin")
def create_support_ticket():
    data = _payload()
    message = _text(data.get("message"), "message", 4000)
    if not message:
        raise KhataError("message is required")
    ref = col(SUPPORT_TICKETS).document()
    ticket = {"uid": ref.id, "user_name": _text(data.get("user_name"), "user_name", 200),
              "message": message, "status": "open", "created_at": now_iso()}
    ref.set(ticket)
    return jsonify(ticket)


@admin_bp.post("/admin/change-password")
@require_role("admin", "super_admin")
def change_password():
    data = _payload()
    current_password = data.get("current_password")
    new_password = data.get("new_password")
    if not isinstance(current_password, str) or not 1 <= len(current_password) <= 128 or not isinstance(new_password, str) or not 8 <= len(new_password) <= 128:
        raise KhataError("Current password and a new password of at least 8 characters are required")
    ref = doc(USERS, g.user_id)
    @firestore.transactional
    def change(tx):
        snapshot = ref.get(transaction=tx)
        if not snapshot.exists:
            raise KhataError("User not found", 404)
        user = snapshot.to_dict() or {}
        if not verify_password(current_password, user.get("password_hash", "")):
            raise KhataError("Current password incorrect", 403)
        tx.update(ref, {"password_hash": hash_password(new_password), "password_reset_at": now_iso(), "updated_at": now_iso()})
    change(db().transaction())
    return jsonify({"success": True})


@admin_bp.post("/admin/products/<product_id>/disable")
@require_role("admin", "super_admin")
def disable_product(product_id):
    product_ref = doc(SHOP_ITEMS, product_id)
    snapshot = product_ref.get()

    if not snapshot.exists:
        return jsonify({
            "detail": "Product not found"
        }), 404

    product_ref.update({
        "is_available": False,
        "disabled_by_admin": True,
        "updated_at": now_iso(),
    })

    log_admin_action(
        admin_id=g.user_id,
        admin_email=getattr(g, "user_email", ""),
        action="Disable Product",
        target_id=product_id,
        target_type="product",
    )

    return jsonify({
        "success": True,
        "message": "Product disabled successfully",
    }), 200


@admin_bp.post("/admin/products/<product_id>/enable")
@require_role("admin", "super_admin")
def enable_product(product_id):
    ref = doc(SHOP_ITEMS, _identifier(product_id, "product_id"))
    @firestore.transactional
    def enable(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError("Product not found", 404)
        if _stock((snap.to_dict() or {}).get("stock_quantity", 0)) == 0:
            raise KhataError("An item with no stock cannot be enabled", 409)
        tx.update(ref, {"is_available": True, "disabled_by_admin": False, "updated_at": now_iso()})
    enable(db().transaction())
    log_admin_action(g.user_id, getattr(g, "user_email", ""), "Enable Product", product_id, "product")
    return jsonify({"success": True})


@admin_bp.delete("/admin/products/<product_id>")
@require_role("admin", "super_admin")
def delete_product(product_id):
    ref = doc(SHOP_ITEMS, _identifier(product_id, "product_id"))
    @firestore.transactional
    def remove(tx):
        snapshot = ref.get(transaction=tx)
        if not snapshot.exists:
            raise KhataError("Product not found", 404)
        orders = tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("item_id", "==", product_id)))
        if any((snap.to_dict() or {}).get("status") in {"pending", "confirmed", "accepted", "packed"} for snap in orders):
            raise KhataError("Fulfill or cancel active orders before deleting this item", 409)
        proposals = tx.get(col("order_amendments").where(filter=FieldFilter("vendor_id", "==", (snapshot.to_dict() or {}).get("vendor_id"))))
        if any(((proposal.to_dict() or {}).get("status") in {"pending", "awaiting_payment"} or (proposal.to_dict() or {}).get("stock_reserved"))
               and any(line.get("item_id") == product_id for line in (proposal.to_dict() or {}).get("lines", []))
               for proposal in proposals):
            raise KhataError("Resolve the pending order amendment before deleting this reserved product", 409)
        apply_usage = subscriptions.catalog_change_plan(tx, (snapshot.to_dict() or {}).get("vendor_id"), delta=-1, lookup=doc)
        tx.delete(ref)
        apply_usage()
    remove(db().transaction())
    log_admin_action(g.user_id, getattr(g, "user_email", ""), "Delete Product", product_id, "product")
    return jsonify({"success": True})


@admin_bp.get("/admin/orders/<order_id>")
@require_role("admin", "super_admin")
def get_order_detail(order_id):
    snapshot = doc(CUSTOMER_ORDERS, order_id).get()

    if not snapshot.exists:
        return jsonify({
            "detail": "Order not found"
        }), 404

    return jsonify(to_dict(snapshot))


@admin_bp.post("/admin/orders/<order_id>/cancel")
@require_role("admin", "super_admin")
def admin_cancel_order(order_id):
    snapshot = doc(CUSTOMER_ORDERS, _identifier(order_id, "order_id")).get()
    if not snapshot.exists:
        raise KhataError("Order not found", 404)
    from routes.shops import cancel_order_atomic
    try:
        cancel_order_atomic(order_id, (snapshot.to_dict() or {}).get("vendor_id"), vendor=True)
    except PermissionError as exc:
        raise KhataError(str(exc), 403) from None
    except ValueError as exc:
        raise KhataError(str(exc), 409) from None
    return jsonify({"success": True})


@admin_bp.post("/admin/orders/<order_id>/refund")
@require_role("admin", "super_admin")
def refund_order(order_id):
    from routes.order_refunds import refund_order as process_refund
    try:
        result = process_refund(_identifier(order_id, "order_id"), g.user_id, allow_admin=True)
    except PermissionError as exc:
        raise KhataError(str(exc), 403) from None
    except ValueError as exc:
        raise KhataError(str(exc), 409) from None
    status = {"completed": 200, "submitted": 202, "processing": 202, "retryable": 503, "requires_review": 409}[result["status"]]
    return jsonify({"success": result["status"] in {"submitted", "completed"}, "refund": result}), status


@admin_bp.get("/admin/audit-logs")
@require_role("admin", "super_admin")
def audit_logs():
    search = (request.args.get("search") or "").strip().lower()
    event_type = (request.args.get("event_type") or "").strip().lower()
    actor = (request.args.get("actor") or "").strip().lower()
    from_date = (request.args.get("from_date") or "").strip()
    to_date = (request.args.get("to_date") or "").strip()

    logs = [normalize_audit_log(to_dict(d)) for d in col(AUDIT_LOGS).stream()]
    filtered = []
    for entry in logs:
        if event_type:
            t_type = str(entry.get("target_type") or "").lower()
            action = str(entry.get("action") or "").lower()
            if event_type not in t_type and event_type not in action:
                continue
        if actor:
            actor_blob = f"{entry.get('actor_id', '')} {entry.get('actor_email', '')} {entry.get('actor_name', '')}".lower()
            if actor not in actor_blob:
                continue
        created_at = str(entry.get("created_at") or "")
        if from_date and created_at and created_at < from_date:
            continue
        if to_date and created_at and created_at[:10] > to_date[:10]:
            continue
        if search:
            haystack = (
                f"{entry.get('action', '')} {entry.get('action_label', '')} "
                f"{entry.get('actor_name', '')} {entry.get('actor_email', '')} "
                f"{entry.get('target_type', '')} {entry.get('target_id', '')} "
                f"{entry.get('target_name', '')} {entry.get('summary', '')} {entry.get('reason', '')}"
            ).lower()
            if search not in haystack:
                continue
        filtered.append(entry)

    filtered.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return jsonify(filtered)


@admin_bp.get("/maintenance-status")
def maintenance_status():
    state = sync_maintenance_transitions(lookup=doc, col_lookup=col, db_lookup=db)
    return jsonify(public_maintenance_payload(state))


@admin_bp.post("/admin/maintenance")
@require_role("admin", "super_admin")
def update_maintenance_status():
    data = _payload()
    ref = doc(APP_SETTINGS, "config")
    existing_snap = ref.get()
    existing = existing_snap.to_dict() or {}
    before_state = evaluate_maintenance_state(existing)

    has_mode = "maintenance_mode" in data
    if has_mode and not isinstance(data.get("maintenance_mode"), bool):
        raise KhataError("maintenance_mode must be boolean")

    mode_val = data["maintenance_mode"] if has_mode else bool(existing.get("maintenance_mode") is True)
    title = (
        _text(data["title"], "title", 120)
        if "title" in data and data["title"] is not None
        else (existing.get("title") or DEFAULT_TITLE)
    ) or DEFAULT_TITLE
    message = (
        _text(data["message"], "message", 1000)
        if "message" in data and data["message"] is not None
        else (existing.get("message") or DEFAULT_MESSAGE)
    ) or DEFAULT_MESSAGE
    reason = (
        _text(data["reason"], "reason", 120)
        if "reason" in data and data["reason"] is not None
        else existing.get("reason")
    ) or None
    instructions = (
        _text(data["instructions"], "instructions", 1000)
        if "instructions" in data and data["instructions"] is not None
        else existing.get("instructions")
    ) or None
    audience = (data.get("audience") or existing.get("audience") or "all_users").strip()
    if audience not in ALLOWED_AUDIENCES:
        raise KhataError("Unsupported maintenance notification audience")
    tz_name = (data.get("timezone") or existing.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE

    starts_at = existing.get("starts_at")
    ends_at = existing.get("ends_at")
    if "starts_at" in data:
        if data["starts_at"] in (None, ""):
            starts_at = None
        else:
            parsed_start = parse_utc(data["starts_at"])
            if parsed_start is None:
                raise KhataError("starts_at must be a valid timezone-aware ISO-8601 timestamp")
            starts_at = parsed_start.isoformat()
    if "ends_at" in data:
        if data["ends_at"] in (None, ""):
            ends_at = None
        else:
            parsed_end = parse_utc(data["ends_at"])
            if parsed_end is None:
                raise KhataError("ends_at must be a valid timezone-aware ISO-8601 timestamp")
            ends_at = parsed_end.isoformat()

    start_dt = parse_utc(starts_at)
    end_dt = parse_utc(ends_at)
    if start_dt is not None and end_dt is not None and end_dt <= start_dt:
        raise KhataError("Expected end time must be later than start time")
    if start_dt is not None and end_dt is None and not mode_val:
        raise KhataError("Scheduled maintenance requires an expected end time later than start time")
    if mode_val and end_dt is not None and end_dt <= utc_now():
        raise KhataError("Expected end time must be in the future when enabling maintenance")

    # Determine event_id: create a new event_id when starting/scheduling a new window
    # or materially changing a future scheduled window; preserve event_id while extending active maintenance.
    event_id = existing.get("event_id")
    turning_on = (mode_val and not before_state["is_active"]) or (
        start_dt is not None and end_dt is not None and before_state["status"] in {"disabled", "completed"}
    )
    schedule_changed = (
        not before_state["is_active"]
        and start_dt is not None
        and end_dt is not None
        and (
            before_state.get("starts_at") != starts_at
            or before_state.get("ends_at") != ends_at
        )
    )
    if turning_on or schedule_changed or not event_id:
        event_id = new_event_id()

    if has_mode and mode_val is False and (
        before_state["is_active"]
        or data.get("clear_schedule") is True
        or ("starts_at" not in data and "ends_at" not in data)
    ):
        # Explicit manual disable clears any active/extended window so it cannot stay active.
        starts_at = None
        ends_at = None

    actor_snap = doc(USERS, g.user_id).get()
    actor = actor_snap.to_dict() or {}
    actor_email = actor.get("email") or getattr(g, "user_email", "") or ""
    actor_role = actor.get("role") or getattr(g, "user_role", "admin")
    timestamp = now_iso()

    patch = {
        "maintenance_mode": mode_val,
        "enabled": mode_val,
        "title": title,
        "message": message,
        "reason": reason,
        "instructions": instructions,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "timezone": tz_name,
        "audience": audience,
        "event_id": event_id,
        "updated_at": timestamp,
        "updated_by": g.user_id,
        "updated_by_email": actor_email,
    }
    ref.set(patch, merge=True)
    after_state = sync_maintenance_transitions(lookup=doc, col_lookup=col, db_lookup=db)

    if before_state["is_active"] and not after_state["is_active"]:
        audit_action = "maintenance_disabled"
    elif not before_state["is_active"] and after_state["is_active"]:
        audit_action = "maintenance_enabled"
    elif after_state["status"] == "scheduled" and before_state["status"] != "scheduled":
        audit_action = "maintenance_scheduled"
    elif before_state.get("ends_at") != after_state.get("ends_at") and after_state["is_active"]:
        audit_action = "maintenance_extended"
    else:
        audit_action = "maintenance_updated"

    log_admin_action(
        g.user_id,
        actor_email,
        audit_action,
        "config",
        "maintenance",
        actor_role=actor_role,
        actor_name=actor.get("full_name") or actor_email,
        target_name=after_state["title"],
        summary=f"Maintenance status: {after_state['status']}",
        before={
            "status": before_state["status"],
            "maintenance_mode": before_state["is_active"],
            "starts_at": before_state.get("starts_at"),
            "ends_at": before_state.get("ends_at"),
            "title": before_state.get("title"),
        },
        after={
            "status": after_state["status"],
            "maintenance_mode": after_state["is_active"],
            "starts_at": after_state.get("starts_at"),
            "ends_at": after_state.get("ends_at"),
            "title": after_state.get("title"),
        },
    )
    return jsonify({"success": True, **after_state})


@admin_bp.get("/admin/maintenance")
@require_role("admin", "super_admin")
def get_maintenance_status():
    state = sync_maintenance_transitions(lookup=doc, col_lookup=col, db_lookup=db)
    return jsonify(state)


@admin_bp.post("/admin/maintenance/extend")
@require_role("admin", "super_admin")
def extend_maintenance_status():
    data = _payload()
    minutes_raw = data.get("minutes", 30)
    if isinstance(minutes_raw, bool) or not isinstance(minutes_raw, int):
        raise KhataError("minutes must be an integer")
    idempotency_key = (
        data.get("idempotency_key")
        or request.headers.get("Idempotency-Key")
        or ""
    ).strip() or None

    actor_snap = doc(USERS, g.user_id).get()
    actor = actor_snap.to_dict() or {}
    actor_email = actor.get("email") or getattr(g, "user_email", "") or ""
    actor_role = actor.get("role") or getattr(g, "user_role", "admin")

    try:
        before_state, after_state, applied = extend_maintenance_window(
            minutes=minutes_raw,
            idempotency_key=idempotency_key,
            actor_id=g.user_id,
            actor_email=actor_email,
            lookup=doc,
            col_lookup=col,
            db_lookup=db,
        )
    except ValueError as exc:
        raise KhataError(str(exc), 400) from exc
    except RuntimeError as exc:
        raise KhataError(str(exc), 409) from exc

    if applied:
        log_admin_action(
            g.user_id,
            actor_email,
            "maintenance_extended",
            "config",
            "maintenance",
            actor_role=actor_role,
            actor_name=actor.get("full_name") or actor_email,
            target_name=after_state["title"],
            summary=f"Maintenance extended by {minutes_raw} minutes",
            before={
                "status": before_state["status"],
                "maintenance_mode": before_state["is_active"],
                "starts_at": before_state.get("starts_at"),
                "ends_at": before_state.get("ends_at"),
            },
            after={
                "status": after_state["status"],
                "maintenance_mode": after_state["is_active"],
                "starts_at": after_state.get("starts_at"),
                "ends_at": after_state.get("ends_at"),
            },
        )
    return jsonify({"success": True, "applied": applied, **after_state})


@admin_bp.post("/admin/maintenance/end")
@require_role("admin", "super_admin")
def end_maintenance_status():
    actor_snap = doc(USERS, g.user_id).get()
    actor = actor_snap.to_dict() or {}
    actor_email = actor.get("email") or getattr(g, "user_email", "") or ""
    actor_role = actor.get("role") or getattr(g, "user_role", "admin")

    before_state, after_state, changed = end_maintenance_window(
        actor_id=g.user_id,
        actor_email=actor_email,
        lookup=doc,
        col_lookup=col,
        db_lookup=db,
    )
    if changed:
        log_admin_action(
            g.user_id,
            actor_email,
            "maintenance_disabled",
            "config",
            "maintenance",
            actor_role=actor_role,
            actor_name=actor.get("full_name") or actor_email,
            target_name=after_state["title"],
            summary="Maintenance ended immediately",
            before={
                "status": before_state["status"],
                "maintenance_mode": before_state["is_active"],
                "starts_at": before_state.get("starts_at"),
                "ends_at": before_state.get("ends_at"),
            },
            after={
                "status": after_state["status"],
                "maintenance_mode": after_state["is_active"],
                "starts_at": after_state.get("starts_at"),
                "ends_at": after_state.get("ends_at"),
            },
        )
    return jsonify({"success": True, **after_state})


@admin_bp.post("/admin/maintenance/notify-advance")
@require_role("admin", "super_admin")
def send_maintenance_advance_notification():
    data = _payload()
    ref = doc(APP_SETTINGS, "config")
    snap = ref.get()
    raw = snap.to_dict() or {}
    state = evaluate_maintenance_state(raw)
    if state["status"] not in {"scheduled", "active"} and not (state.get("starts_at") and state.get("ends_at")):
        raise KhataError("Configure or schedule maintenance before sending an advance notification", 422)

    audience = (data.get("audience") or state.get("audience") or "all_users").strip()
    if audience not in ALLOWED_AUDIENCES:
        raise KhataError("Unsupported maintenance notification audience")

    event_id = state.get("event_id") or new_event_id()
    force = bool(data.get("force") is True)
    if raw.get("advance_notification_event_id") == event_id and not force:
        raise KhataError("Advance notification has already been sent for this maintenance schedule", 409)

    tz_name = state.get("timezone") or DEFAULT_TIMEZONE
    title = (data.get("title") or "").strip() or f"Upcoming Maintenance: {state['title']}"
    body = (data.get("message") or "").strip()
    if not body:
        window_label = format_local_window(
            parse_utc(state.get("starts_at")),
            parse_utc(state.get("ends_at")),
            tz_name,
        )
        body = (
            f"Scheduled maintenance: LocalShop will be temporarily unavailable on "
            f"{window_label}. Please complete pending activities beforehand."
        )

    notif_kind = "scheduled_resend" if force else "scheduled"
    stats = dispatch_maintenance_notifications(
        kind=notif_kind,
        event_id=event_id,
        title=title,
        body=body,
        audience=audience,
        extra={"deep_link": "/maintenance", "maintenance_status": state["status"], "is_resend": force},
        lookup=doc,
        col_lookup=col,
    )
    sent_at = now_iso()
    ref.set(
        {
            "event_id": event_id,
            "advance_notification_sent_at": sent_at,
            "advance_notification_event_id": event_id,
            "advance_notification_audience": audience,
            "advance_notification_count": stats["created"],
            "advance_notification_fcm_attempted": stats["fcm_attempted"],
            "advance_notification_fcm_sent": stats["fcm_sent"],
            "advance_notification_failed": stats["failed"],
        },
        merge=True,
    )

    actor_snap = doc(USERS, g.user_id).get()
    actor = actor_snap.to_dict() or {}
    actor_email = actor.get("email") or ""
    log_admin_action(
        g.user_id,
        actor_email,
        "maintenance_advance_notification_sent",
        "config",
        "maintenance_notification",
        actor_role=actor.get("role") or "admin",
        actor_name=actor.get("full_name") or actor_email,
        target_name=title,
        summary=f"Created {stats['created']} advance maintenance notifications ({audience}); FCM sent: {stats['fcm_sent']}/{stats['fcm_attempted']}",
        metadata={"audience": audience, **stats, "event_id": event_id, "is_resend": force},
    )
    updated = sync_maintenance_transitions(lookup=doc, col_lookup=col, db_lookup=db)
    return jsonify({
        "success": True,
        "sent_count": stats["created"],
        "fcm_attempted": stats["fcm_attempted"],
        "fcm_sent": stats["fcm_sent"],
        "failed_count": stats["failed"],
        "audience": audience,
        "sent_at": sent_at,
        "maintenance": updated,
    })


@admin_bp.get("/admin/recent-orders")
@require_role("admin", "super_admin")
def get_recent_orders():
    try:
        query = col(CUSTOMER_ORDERS)
        if hasattr(query, "order_by"):
            query = query.order_by("created_at", direction="DESCENDING")
        if hasattr(query, "limit"):
            query = query.limit(20)
        docs = list(query.stream())

        orders = []
        customer_cache = {}

        for d in docs:
            data = d.to_dict() or {}
            cust_id = data.get("customer_id")

            # Determine customer_name with safe fallback
            cust_name = data.get("customer_name")
            if not cust_name:
                delivery = data.get("delivery_address") or data.get("address")
                if isinstance(delivery, dict) and delivery.get("name"):
                    cust_name = delivery.get("name")
            if not cust_name and cust_id:
                if cust_id not in customer_cache:
                    c_snap = doc(USERS, cust_id).get()
                    c_data = c_snap.to_dict() or {} if c_snap.exists else {}
                    customer_cache[cust_id] = (
                        c_data.get("full_name")
                        or c_data.get("name")
                        or c_data.get("username")
                        or f"Customer ({cust_id[:6]})"
                    )
                cust_name = customer_cache.get(cust_id)
            if not cust_name:
                cust_name = "Customer"

            orders.append({
                "id": d.id,
                "uid": d.id,
                "customer_id": cust_id,
                "customer_name": cust_name,
                "vendor_id": data.get("vendor_id"),
                "vendor_name": data.get("vendor_name", ""),
                "item_name": data.get("item_name", ""),
                "quantity": data.get("quantity", 0),
                "total_price": data.get("total_price", 0),
                "payment_method": data.get("payment_method", ""),
                "status": data.get("status", ""),
                "created_at": data.get("created_at", ""),
            })

        return jsonify(orders)

    except Exception as e:
        return jsonify({
            "error": str(e)
        }), 500


# =====================================================================
# Service Providers Management
# =====================================================================

@admin_bp.get("/admin/service-providers")
@require_role("admin", "super_admin")
def list_service_providers():
    search = (request.args.get("search") or request.args.get("q") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()

    providers = _users_by_role("service", include_suspended=True)
    formatted = []

    for p in providers:
        p.pop("password_hash", None)
        uid = p.get("uid")
        is_suspended = bool(p.get("is_suspended", False))

        if status_filter == "active" and is_suspended:
            continue
        if status_filter == "suspended" and not is_suspended:
            continue

        full_name = p.get("full_name") or p.get("name") or p.get("username") or "Service Provider"
        email = p.get("email") or ""
        phone = p.get("phone") or ""

        # Fetch provider profile details if available
        profile_snap = doc("provider_profiles", uid).get()
        profile_data = profile_snap.to_dict() or {} if profile_snap.exists else {}

        categories = profile_data.get("service_category_ids") or []
        location = profile_data.get("location") or p.get("city_id") or ""
        is_active = profile_data.get("is_active", True) if not is_suspended else False

        if search:
            searchable = f"{full_name} {email} {phone} {uid} {' '.join(categories)} {location}".lower()
            if search not in searchable:
                continue

        record = {
            **p,
            "id": uid,
            "uid": uid,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "role": "service",
            "is_suspended": is_suspended,
            "is_active": is_active,
            "service_category_ids": categories,
            "location": location,
            "working_schedule": profile_data.get("working_schedule"),
            "created_at": p.get("created_at") or "",
            "verification_status": "verified" if not is_suspended else "suspended",
        }
        formatted.append(record)

    formatted.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return jsonify(formatted)


@admin_bp.get("/admin/service-providers/<provider_id>")
@require_role("admin", "super_admin")
def get_service_provider(provider_id):
    snapshot = doc(USERS, provider_id).get()
    if not snapshot.exists:
        return jsonify({"detail": "Service provider not found"}), 404

    user = to_dict(snapshot)
    if user.get("role") != "service" and user.get("suspended_role") != "service":
        return jsonify({"detail": "Service provider not found"}), 404

    user.pop("password_hash", None)
    is_suspended = bool(user.get("is_suspended", False))

    profile_snap = doc("provider_profiles", provider_id).get()
    profile_data = profile_snap.to_dict() or {} if profile_snap.exists else {}

    return jsonify({
        **user,
        "id": provider_id,
        "uid": provider_id,
        "full_name": user.get("full_name") or user.get("name") or user.get("username") or "Service Provider",
        "email": user.get("email", ""),
        "phone": user.get("phone", ""),
        "role": "service",
        "is_suspended": is_suspended,
        "is_active": profile_data.get("is_active", True) if not is_suspended else False,
        "service_category_ids": profile_data.get("service_category_ids", []),
        "location": profile_data.get("location") or user.get("city_id") or "",
        "working_schedule": profile_data.get("working_schedule"),
        "created_at": user.get("created_at", ""),
        "verification_status": "verified" if not is_suspended else "suspended",
    })


@admin_bp.put("/admin/service-providers/<provider_id>/status")
@require_role("admin", "super_admin")
def update_service_provider_status(provider_id):
    payload = _payload()
    is_suspended = payload.get("is_suspended")
    if is_suspended is not None and not isinstance(is_suspended, bool):
        raise KhataError("is_suspended must be a boolean", 422)

    changes = {}
    if is_suspended is not None:
        changes["is_suspended"] = is_suspended

    if not changes:
        raise KhataError("Provide status fields to update", 422)

    _mutate_user(provider_id, changes, action="Update Service Provider Status")
    return jsonify({"success": True, "ok": True})


# =====================================================================
# Read-Only Khata Admin Monitoring
# =====================================================================

@admin_bp.get("/admin/khata/ledgers")
@require_role("admin", "super_admin")
def admin_list_khata_ledgers():
    search = (request.args.get("search") or request.args.get("q") or "").strip().lower()
    vendor_id = request.args.get("vendor_id")
    customer_id = request.args.get("customer_id")
    status_filter = request.args.get("status")

    query = col(KHATA_LEDGERS)
    if vendor_id:
        query = query.where(filter=FieldFilter("vendor_id", "==", vendor_id))
    if customer_id:
        query = query.where(filter=FieldFilter("customer_id", "==", customer_id))

    ledgers = [to_dict(snap) for snap in query.stream()]
    user_cache = {}

    def get_name(uid, is_vendor):
        if not uid:
            return ""
        if uid not in user_cache:
            snap = doc(USERS, uid).get()
            data = snap.to_dict() or {} if snap.exists else {}
            user_cache[uid] = (
                (data.get("shop_name") if is_vendor else None)
                or data.get("full_name")
                or data.get("username")
                or data.get("name")
                or ("Shop" if is_vendor else "Customer")
            )
        return user_cache[uid]

    results = []
    for ledger in ledgers:
        lid = ledger.get("uid") or ledger.get("id")
        v_id = ledger.get("vendor_id")
        c_id = ledger.get("customer_id")
        v_name = ledger.get("vendor_name") or get_name(v_id, True)
        c_name = ledger.get("customer_name") or get_name(c_id, False)
        status = ledger.get("status") or "active"

        if status_filter and status != status_filter:
            continue

        if search:
            searchable = f"{lid} {v_name} {c_name} {v_id} {c_id}".lower()
            if search not in searchable:
                continue

        results.append({
            "id": lid,
            "uid": lid,
            "vendor_id": v_id,
            "vendor_name": v_name,
            "customer_id": c_id,
            "customer_name": c_name,
            "balance": float(ledger.get("balance", 0.0)),
            "status": status,
            "total_credit": float(ledger.get("total_credit", 0.0)),
            "total_debit": float(ledger.get("total_debit", 0.0)),
            "created_at": ledger.get("created_at") or "",
            "updated_at": ledger.get("updated_at") or "",
        })

    results.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return jsonify(results)


@admin_bp.get("/admin/khata/ledgers/<ledger_id>")
@require_role("admin", "super_admin")
def admin_get_khata_ledger(ledger_id):
    clean_id = _identifier(ledger_id, "ledger_id")
    snap = doc(KHATA_LEDGERS, clean_id).get()
    if not snap.exists:
        return jsonify({"detail": "Ledger not found"}), 404

    ledger = to_dict(snap)
    v_id = ledger.get("vendor_id")
    c_id = ledger.get("customer_id")

    v_snap = doc(USERS, v_id).get() if v_id else None
    v_data = v_snap.to_dict() or {} if v_snap and v_snap.exists else {}
    v_name = v_data.get("shop_name") or v_data.get("full_name") or "Shop"

    c_snap = doc(USERS, c_id).get() if c_id else None
    c_data = c_snap.to_dict() or {} if c_snap and c_snap.exists else {}
    c_name = c_data.get("full_name") or c_data.get("name") or "Customer"

    return jsonify({
        **ledger,
        "id": clean_id,
        "uid": clean_id,
        "vendor_name": v_name,
        "customer_name": c_name,
        "balance": float(ledger.get("balance", 0.0)),
    })


@admin_bp.get("/admin/khata/ledgers/<ledger_id>/transactions")
@require_role("admin", "super_admin")
def admin_list_khata_transactions(ledger_id):
    clean_id = _identifier(ledger_id, "ledger_id")
    snap = doc(KHATA_LEDGERS, clean_id).get()
    if not snap.exists:
        return jsonify({"detail": "Ledger not found"}), 404

    query = col(KHATA_TRANSACTIONS).where(filter=FieldFilter("ledger_id", "==", clean_id))
    txns = [to_dict(d) for d in query.stream()]
    txns.sort(key=lambda item: str(item.get("created_at") or ""))
    return jsonify(txns)
