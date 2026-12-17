"""`/shops/*` and `/orders/*` endpoints consumed by `ShopRemoteDataSource`."""

import datetime
import hashlib
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from google.cloud import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_auth, require_role
from db import (
    CATEGORIES,
    KHATA_TRANSACTIONS,
    NOTIFICATIONS,
    db,
    CUSTOMER_ORDERS,
    SHOP_ITEMS,
    USERS,
    USER_FAVORITES,
    col,
    doc,
    now_iso,
    to_dict,
)
from notification_delivery import notification_data, deliver_push
from routes.measurement import metadata, explicit, acknowledge, line_paise, same_base, quantity_label
from routes.discounts import allocate, best_promotion, evaluate_promotion, resolve_usage_limits
from routes.order_amendments import guard_order_mutation
from razorpay_config import get_razorpay_key_id
from services.order_lifecycle import legacy_patch, native_lifecycle, normalize_financials, project


from routes.favorites import register_favorites

shops_bp = Blueprint("shops", __name__)
register_favorites(shops_bp)


def _customer_name(user_id: str) -> str:
    """Resolve the display name without importing the legacy Firebase loader."""
    snapshot = doc(USERS, user_id).get()
    if not snapshot.exists:
        fallback = (
            col(USERS)
            .where(filter=FieldFilter("customerId", "==", user_id))
            .limit(1)
            .stream()
        )
        snapshot = next(iter(fallback), None)

    if snapshot is None or not snapshot.exists:
        return ""

    data = snapshot.to_dict() or {}
    return data.get("full_name") or data.get("name") or data.get("username") or ""


# ── Shop item browsing ─────────────────────────────────────────────────────

import math


def _fill_missing(item: dict, field: str, value):
    if item.get(field) in (None, "") and value not in (None, ""):
        item[field] = value


def _valid_coords(lat, lng):
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return None, None
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        return None, None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        return None, None
    return lat_f, lng_f


def _format_shop_address(details, fallback=None):
    parts = []
    seen = set()

    def _add(val):
        if not isinstance(val, str):
            return
        clean = " ".join(val.split()).strip(" ,")
        if not clean or clean.lower() in {"null", "none", "n/a"}:
            return
        key = clean.lower()
        if key not in seen:
            seen.add(key)
            parts.append(clean)

    if isinstance(details, dict):
        for field in ("house_building", "street_area", "landmark", "city", "state"):
            _add(details.get(field))
        pin = str(details.get("pincode") or "").strip()
        if pin and pin.lower() not in {"null", "none"} and pin.lower() not in seen:
            if parts:
                parts[-1] = f"{parts[-1]} - {pin}"
            else:
                parts.append(pin)
    if not parts and isinstance(fallback, str):
        for seg in fallback.split(","):
            _add(seg)
    return ", ".join(parts)


def _with_vendor_profile(item: dict) -> dict:
    vendor_id = item.get("vendor_id")
    if not vendor_id:
        return item

    needs_profile = any(
        item.get(field) in (None, "")
        for field in (
            "vendor_name",
            "vendor_phone",
            "vendor_email",
            "vendor_latitude",
            "vendor_longitude",
            "vendor_shop_description",
            "vendor_address_details",
            "vendor_owner_name",
            "vendor_rating",
            "vendor_review_count",
            "vendor_formatted_address",
        )
    )
    if not needs_profile:
        return item

    vendor = doc(USERS, vendor_id).get()
    data = (vendor.to_dict() or {}) if vendor.exists else {}
    enriched = dict(item)
    if data:
        if "customer_id" not in item and data.get("shop_name"):
            enriched["vendor_name"] = data["shop_name"]
        _fill_missing(
            enriched,
            "vendor_name",
            data.get("shop_name") or data.get("full_name"),
        )
        _fill_missing(enriched, "vendor_phone", data.get("phone"))
        _fill_missing(enriched, "vendor_email", data.get("email"))
        lat, lng = _valid_coords(
            enriched.get("vendor_latitude") if enriched.get("vendor_latitude") not in (None, "") else data.get("latitude"),
            enriched.get("vendor_longitude") if enriched.get("vendor_longitude") not in (None, "") else data.get("longitude"),
        )
        if lat is not None and lng is not None:
            enriched["vendor_latitude"] = lat
            enriched["vendor_longitude"] = lng
        else:
            enriched.pop("vendor_latitude", None)
            enriched.pop("vendor_longitude", None)
        _fill_missing(enriched, "vendor_shop_description", data.get("shop_address"))
        _fill_missing(enriched, "vendor_address_details", data.get("shop_address_details"))
        _fill_missing(enriched, "vendor_owner_name", data.get("full_name"))
        raw_rating = data.get("rating") if data.get("rating") not in (None, "") else data.get("average_rating")
        try:
            if raw_rating not in (None, ""):
                r_val = float(raw_rating)
                if math.isfinite(r_val) and 0 < r_val <= 5.0:
                    _fill_missing(enriched, "vendor_rating", round(r_val, 2))
        except (TypeError, ValueError):
            pass
        raw_rc = data.get("review_count")
        try:
            if raw_rc not in (None, "") and int(raw_rc) >= 0:
                _fill_missing(enriched, "vendor_review_count", int(raw_rc))
        except (TypeError, ValueError):
            pass
    formatted_addr = _format_shop_address(
        enriched.get("vendor_address_details"),
        enriched.get("vendor_shop_description"),
    )
    if formatted_addr:
        _fill_missing(enriched, "vendor_formatted_address", formatted_addr)
    return enriched

@shops_bp.get("/shops")
def list_shops():
    city_id = request.args.get("city_id")
    query = col(SHOP_ITEMS)
    if city_id:
        query = query.where(filter=FieldFilter("city_id", "==", city_id))
    items = []
    for d in query.stream():
        item = to_dict(d)
        if item.get("is_available") is False or item.get("disabled_by_admin") is True:
            continue
        stock = item.get("stock_quantity")
        if stock is not None:
            try:
                if int(stock) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
        items.append(_with_vendor_profile(item))
    return jsonify(items)


# ── Categories (declared before `/shops/<id>` to win static match) ─────────

@shops_bp.get("/shops/categories")
def list_categories():
    return jsonify([to_dict(d) for d in col(CATEGORIES).stream()])


@shops_bp.post("/shops/categories")
@require_role("admin", "super_admin")
def add_category():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify({"detail": "name is required"}), 422
    ref = col(CATEGORIES).document()
    ref.set({
        "name": name,
        "icon_url": payload.get("icon_url"),
        "created_at": now_iso(),
    })
    return jsonify(to_dict(ref.get())), 201


@shops_bp.delete("/shops/categories/<category_id>")
@require_role("admin", "super_admin")
def delete_category(category_id):
    doc(CATEGORIES, category_id).delete()
    return jsonify({"ok": True})


# ── Favorites (declared before `/shops/<id>`) ──────────────────────────────

def _fav_id(user_id: str, item_id: str) -> str:
    return f"{user_id}__{item_id}"


@shops_bp.get("/shops/favorites")
@require_auth
def list_favorites():
    query = col(USER_FAVORITES).where(
        filter=FieldFilter("user_id", "==", g.user_id)
    )
    return jsonify([to_dict(d) for d in query.stream()
                    if "kind" not in (d.to_dict() or {})])


@shops_bp.post("/shops/favorites")
@require_auth
def add_favorite():
    payload = request.get_json(silent=True) or {}
    item_id = payload.get("shop_item_id")
    if not item_id:
        return jsonify({"detail": "shop_item_id is required"}), 422

    item = (doc(SHOP_ITEMS, item_id).get().to_dict() or {})
    image_urls = item.get("image_urls") or (
        [item["image_url"]] if item.get("image_url") else []
    )
    doc(USER_FAVORITES, _fav_id(g.user_id, item_id)).set({
        "user_id": g.user_id,
        "shop_item_id": item_id,
        "item_name": item.get("name"),
        "price": item.get("price"),
        "image_urls": image_urls,
        "vendor_name": item.get("vendor_name"),
        **({**metadata(item)} if explicit(item) else {}),
        "average_rating": item.get("average_rating"),
        "created_at": now_iso(),
    })
    return jsonify({"ok": True}), 201


@shops_bp.delete("/shops/favorites/<item_id>")
@require_auth
def remove_favorite(item_id):
    doc(USER_FAVORITES, _fav_id(g.user_id, item_id)).delete()
    return jsonify({"ok": True})


@shops_bp.get("/shops/favorites/<item_id>/check")
@require_auth
def check_favorite(item_id):
    snapshot = doc(USER_FAVORITES, _fav_id(g.user_id, item_id)).get()
    return jsonify({"is_favorite": snapshot.exists})


# ── Shop item detail ───────────────────────────────────────────────────────

@shops_bp.get("/shops/<shop_id>")
def get_shop(shop_id):
    snapshot = doc(SHOP_ITEMS, shop_id).get()
    if not snapshot.exists:
        return jsonify({"detail": "Shop item not found"}), 404
    item = to_dict(snapshot)
    if item.get("disabled_by_admin") is True:
        return jsonify({"detail": "Shop item not found"}), 404
    return jsonify(_with_vendor_profile(item))


@shops_bp.get("/shops/<vendor_id>/payment-options")
@require_auth
def shop_payment_options(vendor_id):
    from routes.khata import _ledger_id
    vendor_snap = doc(USERS, vendor_id).get()
    if not vendor_snap.exists:
        return jsonify({"detail": "Shop not found"}), 404
    vendor_data = vendor_snap.to_dict() or {}
    if vendor_data.get("role") != "vendor" or vendor_data.get("is_suspended"):
        return jsonify({"detail": "Shop is unavailable"}), 404

    accepts_cash = vendor_data.get("accepts_cash") is not False
    accepts_online = vendor_data.get("accepts_online") is not False
    accepts_khata = vendor_data.get("accepts_khata") is not False
    try:
        razorpay_ready = bool(get_razorpay_key_id())
    except Exception:
        razorpay_ready = False

    ledger_snap = doc("khata_ledgers", _ledger_id(vendor_id, g.user_id)).get()
    ledger = ledger_snap.to_dict() or {} if ledger_snap.exists else {}
    khata_status = ledger.get("status")
    khata_eligible = accepts_khata and ledger_snap.exists and khata_status == "active"

    return jsonify({
        "vendor_id": vendor_id,
        "cash": {
            "available": accepts_cash,
            "reason": None if accepts_cash else "Cash payment is disabled by this shop.",
        },
        "razorpay": {
            "available": accepts_online and razorpay_ready,
            "configured": razorpay_ready,
            "reason": None if (accepts_online and razorpay_ready) else (
                "Online payment is disabled by this shop."
                if not accepts_online
                else "Online payment is not configured on the server."
            ),
        },
        "khata": {
            "available": khata_eligible,
            "status": khata_status,
            "credit_limit": ledger.get("credit_limit"),
            "balance": ledger.get("balance", 0),
            "reason": None if khata_eligible else (
                "Khata credit is disabled by this shop."
                if not accepts_khata
                else "Ask the shop owner to approve a Khata ledger first."
            ),
        },
    })


# ── Customer orders ────────────────────────────────────────────────────────

def _paise(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise ValueError("Invalid amount")
        return int((number * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        raise ValueError("Amounts must be finite positive numbers")


def _whole_quantity(value, *, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        raise ValueError("Stock and quantity must be whole numbers")
    quantity = int(value)
    if quantity < (0 if allow_zero else 1):
        raise ValueError("Stock and quantity cannot be negative or empty")
    return quantity


def _create_orders(payload, lines):
    from routes.khata import lookup_ledger_txn, _money_paise, KhataError, _parties_txn, _name
    if not isinstance(payload, dict) or not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        return {"detail": "Between 1 and 50 cart lines are required"}, 422
    method = payload.get("payment_method", "cash")
    if method is None or method == "":
        method = "cash"
    if method == "wallet":
        return {"detail": "Wallet is temporarily disabled", "code": "WALLET_DISABLED"}, 410
    if not isinstance(method, str) or method not in {"cash", "khata", "razorpay", "upi"}:
        return {"detail": "Unsupported payment method"}, 422
    if method == "upi":
        method = "razorpay"
    key = request.headers.get("Idempotency-Key") or payload.get("idempotency_key")
    if key is not None and (not isinstance(key, str) or not 8 <= len(key) <= 128):
        return {"detail": "idempotency_key must contain 8 to 128 characters"}, 422
    requested_code = payload.get("promo_code")
    requested_code = str(requested_code).strip().upper() if requested_code not in (None, "") else None
    requested_promo_id = payload.get("promotion_id")
    requested_promo_id = str(requested_promo_id).strip() if requested_promo_id not in (None, "") else None
    skip_auto_promo = bool(payload.get("skip_auto_promotion"))
    prepared = []
    seen = set()
    try:
        for line in lines:
            if not isinstance(line, dict):
                raise ValueError("Each cart line must be an object")
            item_id = line.get("item_id")
            qty = line.get("quantity")
            if not isinstance(item_id, str) or not item_id or "/" in item_id or item_id in seen:
                raise ValueError("Each item must have a unique valid item_id")
            if isinstance(qty, bool) or not str(qty).isdigit() or not 1 <= int(qty) <= 10000000:
                raise ValueError("quantity must be a positive canonical integer up to 10000000")
            seen.add(item_id)
            if method == "khata" and _paise(line.get("partial_amount_paid", 0)) != 0:
                raise ValueError("Khata payments must be confirmed by the shop owner")
            prepared.append((item_id, int(qty), line))
    except ValueError as exc:
        return {"detail": str(exc)}, 422
    batch_ref = col("order_batches").document(
        hashlib.sha256(f"{g.user_id}:{key}".encode()).hexdigest() if key else None)
    order_refs = [col(CUSTOMER_ORDERS).document() for _ in prepared]
    fingerprint_lines = [(i, q, line["quantity_unit"]) if "quantity_unit" in line else (i, q) for i, q, line in prepared]
    fp_tuple = (method, fingerprint_lines)
    if requested_code or requested_promo_id or skip_auto_promo:
        fp_tuple = (method, fingerprint_lines, requested_code, requested_promo_id, skip_auto_promo)
    fingerprint = hashlib.sha256(repr(fp_tuple).encode()).hexdigest()
    customer_name = _customer_name(g.user_id)

    @firestore.transactional
    def commit(tx):
        existing = batch_ref.get(transaction=tx)
        if existing.exists:
            saved = existing.to_dict() or {}
            if saved.get("abandoned"):
                raise KhataError("Checkout was abandoned; start a new cart", 409)
            if saved.get("fingerprint") != fingerprint:
                raise ValueError("idempotency_key already belongs to a different order")
            return saved["response"], None
        snapshots = [doc(SHOP_ITEMS, i).get(transaction=tx) for i, _, _ in prepared]
        vendor_ids = {(d.to_dict() or {}).get("vendor_id") for d in snapshots if d.exists}
        if len(vendor_ids) != 1 or None in vendor_ids:
            raise ValueError("All items must belong to the same valid shop")
        vendor_id = next(iter(vendor_ids))
        vendor = doc(USERS, vendor_id).get(transaction=tx)
        if not vendor.exists or (vendor.to_dict() or {}).get("role") != "vendor" or (vendor.to_dict() or {}).get("is_suspended"):
            raise ValueError("Shop is unavailable")
        vendor_data = vendor.to_dict() or {}
        if method == "cash" and vendor_data.get("accepts_cash") is False:
            raise KhataError("This shop does not accept Cash orders", 409)
        if method == "razorpay" and vendor_data.get("accepts_online") is False:
            raise KhataError("This shop does not accept online payments", 409)
        if method in {"khata", "credit"} and vendor_data.get("accepts_khata") is False:
            raise KhataError("This shop does not accept Khata orders", 409)
        shop_title = vendor_data.get("shop_name") or vendor_data.get("full_name") or "SHOP"
        shop_code = re.sub(r'[^A-Z0-9]', '', shop_title.upper())[:4] or "SHOP"
        date_str = datetime.datetime.now(datetime.timezone.utc).strftime("%y%m%d")
        batch_hash = hashlib.sha256(f"{batch_ref.id}:{g.user_id}".encode()).hexdigest()[:4].upper()
        batch_order_reference = f"{shop_code}-{date_str}-{batch_hash}"
        ledger_ref = ledger = None
        ledger_exists = False
        auto_init = False
        if method in {"khata", "credit"}:
            ledger_ref, ledger, ledger_exists = lookup_ledger_txn(tx, vendor_id, g.user_id)
            auto_init = bool(payload.get("auto_open_ledger") or payload.get("auto_initialize"))
            if not ledger_exists:
                if auto_init:
                    _parties_txn(tx, vendor_id, g.user_id)
                    ledger = {"balance": 0.0, "status": "active"}
                else:
                    raise ValueError("Ask the shop owner to open an active Khata ledger first")
            elif ledger.get("status") == "settled":
                if auto_init:
                    ledger = {**ledger, "status": "active"}
                else:
                    raise ValueError("Ask the shop owner to open an active Khata ledger first")
            elif ledger.get("status") != "active":
                raise ValueError("Ask the shop owner to open an active Khata ledger first")
        documents = []
        debt = 0
        for (item_id, quantity, line), snap, ref in zip(prepared, snapshots, order_refs):
            if not snap.exists:
                raise ValueError("Item not found")
            item = snap.to_dict() or {}
            if item.get("is_available") is False or item.get("disabled_by_admin") is True:
                raise ValueError("Item is unavailable")
            price = _paise(item.get("price"))
            if price <= 0:
                raise ValueError("Item price is invalid")
            units = acknowledge(item, line.get("quantity_unit"))
            if not explicit(item) and quantity > 10000:
                raise ValueError("Legacy quantity must not exceed 10000")
            total = line_paise(price, quantity, item)
            if "total_price" in line and _paise(line["total_price"]) != total:
                raise ValueError("Item price changed; refresh your cart")
            stock = item.get("stock_quantity")
            if stock is not None:
                stock = _whole_quantity(stock, allow_zero=True)
                if stock < quantity:
                    raise ValueError("Insufficient stock")
            debt += total
            line_hash = hashlib.sha256(f"{ref.id}:{batch_ref.id}".encode()).hexdigest()[:4].upper()
            line_order_ref = f"{shop_code}-{date_str}-{line_hash}" if len(order_refs) > 1 else batch_order_reference
            documents.append((ref, snap.reference, stock, quantity, {
                "customer_id": g.user_id, "vendor_id": vendor_id, "item_id": item_id,
                "order_reference": line_order_ref,
                "quantity": quantity, "total_price": total / 100, "total_paise": total,
                "status": "pending", "payment_status": "pending", "payment_method": method,
                "partial_amount_paid": 0.0, "due_amount": total / 100,
                "item_name": item.get("name"), "item_description": item.get("description"),
                "item_image_urls": item.get("image_urls") or ([item["image_url"]] if item.get("image_url") else []),
                "item_unit_price": price / (100 * units["pricing_quantity"]),
                "vendor_name": (vendor.to_dict() or {}).get("shop_name") or item.get("vendor_name") or (vendor.to_dict() or {}).get("full_name"),
                "vendor_owner_name": (vendor.to_dict() or {}).get("full_name"),
                "vendor_phone": (vendor.to_dict() or {}).get("phone") or item.get("vendor_phone"),
                "vendor_email": (vendor.to_dict() or {}).get("email") or item.get("vendor_email"),
                "vendor_shop_description": (vendor.to_dict() or {}).get("shop_address") or item.get("vendor_shop_description"),
                **({**units, "item_selling_price": price / 100} if explicit(item) else {}),
                "batch_id": batch_ref.id, "customer_name": customer_name,
                "khata_ledger_id": None,
                **({"khata_approval_status": "pending", "khata_request_id": batch_ref.id} if method in {"khata", "credit"} else {}),
                "created_at": now_iso(), "updated_at": now_iso(),
            }))
        biz_promo_snaps = list(tx.get(col("promotions").where(filter=FieldFilter("vendor_id", "==", vendor_id))))
        plat_promo_snaps = list(tx.get(col("promotions").where(filter=FieldFilter("target_type", "==", "platform"))))
        promo_by_id = {s.id: s for s in biz_promo_snaps}
        for ps in plat_promo_snaps:
            promo_by_id.setdefault(ps.id, ps)
        promotion_snapshots = list(promo_by_id.values())
        customer_redemption_snaps = list(tx.get(col("promotion_redemptions").where(filter=FieldFilter("customer_id", "==", g.user_id))))
        customer_redemptions_by_promo = {}
        for r_snap in customer_redemption_snaps:
            r_data = r_snap.to_dict() or {}
            if r_data.get("reversed") is True:
                continue
            pid = r_data.get("promotion_id")
            if pid:
                customer_redemptions_by_promo[pid] = customer_redemptions_by_promo.get(pid, 0) + 1
        prior_orders = list(tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("customer_id", "==", g.user_id))))
        is_new_shop_customer = not any(
            (o.to_dict() or {}).get("vendor_id") == vendor_id and (o.to_dict() or {}).get("status") not in {"cancelled", "rejected"}
            for o in prior_orders
        )
        is_new_platform_customer = not any(
            (o.to_dict() or {}).get("status") not in {"cancelled", "rejected"}
            for o in prior_orders
        )
        order_lines = [(data["item_id"], data["total_paise"]) for _, _, _, _, data in documents]
        order_quantities = {}
        for item_id, qty, _ in prepared:
            order_quantities[item_id] = order_quantities.get(item_id, 0) + qty
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        applied_promo_snap = None
        if requested_code:
            matched = [s for s in promotion_snapshots if ((s.to_dict() or {}).get("promo_code") or "").upper() == requested_code]
            if not matched:
                raise KhataError(f"Promotion code '{requested_code}' is not valid for this shop", 422)
            applied_promo_snap = matched[0]
            promo_dict = applied_promo_snap.to_dict() or {}
            is_plat = promo_dict.get("target_type") == "platform" or promo_dict.get("owner_role") == "admin"
            ok, disc_paise, reason, normalized, eligible = evaluate_promotion(
                applied_promo_snap.id,
                promo_dict,
                vendor_id,
                order_lines,
                now=now_utc,
                customer_redemptions=customer_redemptions_by_promo.get(applied_promo_snap.id, 0),
                is_new_customer=is_new_platform_customer if is_plat else is_new_shop_customer,
                line_quantities=order_quantities,
            )
            if not ok:
                raise KhataError(reason or f"Promotion code '{requested_code}' cannot be applied", 422)
            promotion = {
                "amount_paise": disc_paise,
                "shares": allocate(eligible, disc_paise),
                "promotion_id": applied_promo_snap.id,
                "promotion_revision": promo_dict.get("revision"),
                "promotion_rules": normalized,
            }
        elif requested_promo_id:
            matched = [s for s in promotion_snapshots if s.id == requested_promo_id]
            if not matched:
                raise KhataError("Selected promotion was not found", 422)
            applied_promo_snap = matched[0]
            promo_dict = applied_promo_snap.to_dict() or {}
            is_plat = promo_dict.get("target_type") == "platform" or promo_dict.get("owner_role") == "admin"
            ok, disc_paise, reason, normalized, eligible = evaluate_promotion(
                applied_promo_snap.id,
                promo_dict,
                vendor_id,
                order_lines,
                now=now_utc,
                customer_redemptions=customer_redemptions_by_promo.get(applied_promo_snap.id, 0),
                is_new_customer=is_new_platform_customer if is_plat else is_new_shop_customer,
                line_quantities=order_quantities,
            )
            if not ok:
                raise KhataError(reason or "Selected promotion is not eligible", 422)
            promotion = {
                "amount_paise": disc_paise,
                "shares": allocate(eligible, disc_paise),
                "promotion_id": applied_promo_snap.id,
                "promotion_revision": promo_dict.get("revision"),
                "promotion_rules": normalized,
            }
        elif skip_auto_promo:
            promotion = {"amount_paise": 0, "shares": {}, "promotion_id": None, "promotion_revision": None, "promotion_rules": None}
        else:
            biz_only = [s for s in promotion_snapshots if (s.to_dict() or {}).get("target_type") != "platform"]
            plat_only = [s for s in promotion_snapshots if (s.to_dict() or {}).get("target_type") == "platform"]
            best_biz = best_promotion(
                biz_only,
                vendor_id,
                order_lines,
                now=now_utc,
                customer_redemptions_by_promo=customer_redemptions_by_promo,
                is_new_customer=is_new_shop_customer,
                line_quantities=order_quantities,
            )
            best_plat = best_promotion(
                plat_only,
                vendor_id,
                order_lines,
                now=now_utc,
                customer_redemptions_by_promo=customer_redemptions_by_promo,
                is_new_customer=is_new_platform_customer,
                line_quantities=order_quantities,
            )
            promotion = best_plat if best_plat["amount_paise"] > best_biz["amount_paise"] else best_biz
            if promotion.get("promotion_id"):
                applied_promo_snap = next((s for s in promotion_snapshots if s.id == promotion["promotion_id"]), None)

        promo_code_applied = (applied_promo_snap.to_dict() or {}).get("promo_code") if applied_promo_snap else None
        promo_title_applied = (applied_promo_snap.to_dict() or {}).get("title") if applied_promo_snap else None
        funding_source_applied = (promotion.get("promotion_rules") or {}).get("funding_source") if promotion.get("promotion_id") else None

        subtotal = debt
        debt -= promotion["amount_paise"]
        for _, _, _, _, data in documents:
            gross = data["total_paise"]
            share = promotion["shares"].get(data["item_id"], 0)
            net = gross - share
            data.update({"subtotal": gross / 100, "discount_amount": share / 100,
                         "total_price": net / 100, "total_paise": net, "due_amount": net / 100,
                         "promotion_id": promotion["promotion_id"], "promotion_revision": promotion["promotion_revision"],
                         "promotion_rules": promotion["promotion_rules"],
                         "funding_source": funding_source_applied,
                         "promo_code": promo_code_applied if share > 0 or promotion["promotion_id"] else None,
                         "promotion_title": promo_title_applied if promotion["promotion_id"] else None,
                         "payment_exempt": net == 0})
            if debt == 0:
                data.update({"payment_status": "paid", "due_amount": 0})
        if subtotal > 1_000_000_000:
            raise ValueError("Order total exceeds the supported limit")
        if ledger_ref:
            new_balance = _money_paise(ledger.get("balance", 0), allow_zero=True) + debt
            if new_balance > 1_000_000_000:
                raise ValueError("Khata balance exceeds the supported limit")
            if ledger_exists and ledger.get("credit_limit") is not None:
                limit_paise = _money_paise(ledger["credit_limit"], allow_zero=True)
                if new_balance > limit_paise:
                    raise KhataError("Order exceeds available Khata limit; request a limit increase first", 409)
        # All related documents were read before the first transaction write.
        timestamp = now_iso()
        promo_rules = promotion.get("promotion_rules") or {}
        if applied_promo_snap is not None and promotion.get("promotion_id"):
            p_data = applied_promo_snap.to_dict() or {}
            per_user_limit, total_limit, total_used = resolve_usage_limits(p_data)
            cust_used = customer_redemptions_by_promo.get(applied_promo_snap.id, 0)
            if isinstance(per_user_limit, int) and per_user_limit > 0 and cust_used >= per_user_limit:
                raise KhataError("You have reached your usage limit for this offer.", 409)
            if isinstance(total_limit, int) and total_limit > 0 and total_used >= total_limit:
                raise KhataError("This offer has reached its usage limit.", 409)
            tx.update(
                applied_promo_snap.reference,
                {
                    "used_count": total_used + 1,
                    "total_used_count": total_used + 1,
                    "updated_at": timestamp,
                },
            )
            tx.set(doc("promotion_redemptions", f"{batch_ref.id}_{applied_promo_snap.id}"), {
                "promotion_id": applied_promo_snap.id,
                "promo_code": promo_code_applied,
                "promotion_title": promo_title_applied,
                "vendor_id": vendor_id,
                "customer_id": g.user_id,
                "batch_id": batch_ref.id,
                "order_ids": [r.id for r in order_refs],
                "discount_amount": promotion["amount_paise"] / 100,
                "eligible_amount": promo_rules.get("eligible_amount"),
                "calculated_before_cap": promo_rules.get("calculated_before_cap"),
                "maximum_discount_amount": promo_rules.get("maximum_discount_amount"),
                "cap_applied": bool(promo_rules.get("cap_applied")),
                "discount_type": promo_rules.get("discount_type"),
                "discount_value": promo_rules.get("discount_value"),
                "created_at": timestamp,
            })
        for ref, item_ref, stock, quantity, data in documents:
            data["lifecycle"] = native_lifecycle()
            tx.create(ref, data)
            if stock is not None:
                remaining = int(stock) - quantity
                tx.update(item_ref, {"stock_quantity": remaining, "is_available": remaining > 0, "updated_at": timestamp})
        response = {"batch_id": batch_ref.id, "order_ids": [r.id for r in order_refs],
                    "order_id": order_refs[-1].id, "uid": order_refs[-1].id,
                    "order_reference": batch_order_reference,
                    "vendor_id": vendor_id, "count": len(order_refs), "total_price": debt / 100,
                    "subtotal": subtotal / 100, "discount_amount": promotion["amount_paise"] / 100,
                    "promotion_id": promotion["promotion_id"], "promotion_revision": promotion["promotion_revision"],
                    "promo_code": promo_code_applied, "promotion_title": promo_title_applied,
                    "promotion_rules": promotion.get("promotion_rules"),
                    "eligible_amount": promo_rules.get("eligible_amount"),
                    "calculated_before_cap": promo_rules.get("calculated_before_cap"),
                    "maximum_discount_amount": promo_rules.get("maximum_discount_amount"),
                    "cap_applied": bool(promo_rules.get("cap_applied")),
                    "payment_exempt": debt == 0}
        if method in {"khata", "credit"}:
            response["khata_approval_status"] = "pending"
            response["khata_request_id"] = batch_ref.id
            tx.create(doc("khata_order_requests", batch_ref.id), {
                "request_id": batch_ref.id,
                "batch_id": batch_ref.id,
                "order_ids": [r.id for r in order_refs],
                "order_reference": batch_order_reference,
                "vendor_id": vendor_id,
                "customer_id": g.user_id,
                "customer_name": customer_name,
                "amount": debt / 100,
                "amount_paise": debt,
                "auto_open_ledger": auto_init,
                "status": "pending",
                "created_at": timestamp,
                "updated_at": timestamp,
            })
        tx.create(batch_ref, {"customer_id": g.user_id, "fingerprint": fingerprint,
                              "response": response, "promotion_rules": promotion["promotion_rules"], "created_at": timestamp})
        event = notification_data(
            vendor_id,
            "khata_order_request" if method in {"khata", "credit"} else "new_order",
            "New Khata order request" if method in {"khata", "credit"} else "New order",
            (
                f"{customer_name or 'A customer'} requested Khata order #{batch_order_reference} for INR {debt / 100:.2f}."
                if method in {"khata", "credit"}
                else f"{customer_name or 'A customer'} placed order #{batch_order_reference} for INR {debt / 100:.2f}."
            ),
            response["order_id"],
        )
        tx.set(col(NOTIFICATIONS).document(), event)
        return response, event
    try:
        response, event = commit(db().transaction())
        deliver_push(event, lookup=doc)
        return response, 201
    except KhataError as exc:
        return {"detail": exc.detail}, exc.status
    except (ValueError, TypeError, OverflowError) as exc:
        return {"detail": str(exc)}, 422


@shops_bp.post("/orders")
@require_role("customer", "vendor", "service")
def create_order():
    payload = request.get_json(silent=True) or {}
    body, code = _create_orders(payload, [payload])
    return jsonify(body), code


@shops_bp.post("/orders/batch")
@require_role("customer", "vendor", "service")
def create_orders_batch():
    payload = request.get_json(silent=True) or {}
    body, code = _create_orders(payload, payload.get("items") if isinstance(payload, dict) else None)
    return jsonify(body), code


@shops_bp.get("/orders")
@require_auth
def list_customer_orders():
    query = col(CUSTOMER_ORDERS).where(filter=FieldFilter("customer_id", "==", g.user_id))
    result = []
    for snap in query.stream():
        order = to_dict(snap)
        order.pop("lifecycle_receipts", None)
        order["lifecycle"] = project(order)
        order["allowed_actions"] = []
        result.append(normalize_financials(_with_vendor_profile(order)))
    return jsonify(result)


def cancel_order_atomic(order_id, actor_id, vendor=False, reason=None):
    @firestore.transactional
    def commit(tx):
        ref = doc(CUSTOMER_ORDERS, order_id)
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise ValueError("Order not found")
        order = snap.to_dict() or {}
        if order.get("vendor_id" if vendor else "customer_id") != actor_id:
            raise PermissionError("Not your order")
        if order.get("status") == "cancelled":
            return None
        if order.get("status") not in {"pending", "confirmed"}:
            raise ValueError("Order cannot be cancelled at this stage")
        if not vendor and project(order).get("stage") not in {"placed", "accepted"}:
            raise ValueError("Order cannot be cancelled after preparation starts")
        if order.get("payment_status") == "paid" and _paise(order.get("total_price")) > 0 and order.get("payment_method") in {"razorpay", "upi", "cash"}:
            raise ValueError("Paid orders require an original-method refund before cancellation")
        guard_order_mutation(tx, order, lookup=doc)
        discounted_members = list(tx.get(col(CUSTOMER_ORDERS).where(filter=FieldFilter("batch_id", "==", order["batch_id"])))) if order.get("batch_id") and _paise(order.get("discount_amount", 0)) > 0 else []
        if order.get("pricing_revision", 0) > 0 or len(discounted_members) > 1:
            raise ValueError("Use an order amendment to cancel or reprice this revised or discounted shop order")
        item_ref = doc(SHOP_ITEMS, order["item_id"])
        item = item_ref.get(transaction=tx)
        ledger_ref = ledger = None
        if order.get("khata_ledger_id"):
            from db import KHATA_LEDGERS
            ledger_ref = doc(KHATA_LEDGERS, order["khata_ledger_id"])
            ledger = ledger_ref.get(transaction=tx)
        khata_req_ref = doc("khata_order_requests", order["khata_request_id"]) if order.get("khata_request_id") else None
        khata_req_snap = khata_req_ref.get(transaction=tx) if khata_req_ref else None
        item_data = item.to_dict() or {}
        restored_stock = None
        if item.exists:
            same_base(order, item_data)
        if item.exists and item_data.get("stock_quantity") is not None:
            restored_stock = _whole_quantity(item_data["stock_quantity"], allow_zero=True) + _whole_quantity(order["quantity"])
        balance = amount = None
        if ledger_ref:
            if not ledger.exists:
                raise ValueError("Khata ledger is missing; shop owner reconciliation required")
            ledger_data = ledger.to_dict() or {}
            if ledger_data.get("vendor_id") != order.get("vendor_id") or ledger_data.get("customer_id") != order.get("customer_id"):
                raise ValueError("Khata ledger parties do not match the order")
            balance = _paise(ledger_data.get("balance", 0))
            amount = _paise(order["total_price"])
            if balance < amount:
                raise ValueError("Khata payments require shop owner reconciliation before cancellation")
        patch_data = {"status": "cancelled", "due_amount": 0.0, "updated_at": now_iso()}
        if order.get("khata_approval_status") == "pending":
            patch_data["khata_approval_status"] = "cancelled"
        if reason:
            patch_data["cancellation_reason"] = reason
        tx.update(ref, legacy_patch(order, patch_data))
        if khata_req_snap and khata_req_snap.exists and (khata_req_snap.to_dict() or {}).get("status") == "pending":
            tx.update(khata_req_ref, {"status": "cancelled", "updated_at": now_iso()})
        if restored_stock is not None:
            tx.update(item_ref, {"stock_quantity": restored_stock, "is_available": item_data.get("disabled_by_admin") is not True, "updated_at": now_iso()})
        if ledger_ref and amount > 0:
            tx.update(ledger_ref, {"balance": (balance - amount) / 100, "updated_at": now_iso()})
            tx.create(doc(KHATA_TRANSACTIONS, f"cancel_{order_id}"), {
                "ledger_id": ledger_ref.id, "vendor_id": order["vendor_id"],
                "customer_id": order["customer_id"], "type": "debit", "amount": amount / 100,
                "order_id": order_id, "description": "Cancelled Khata order", "created_at": now_iso()})
        event = notification_data(order["customer_id"] if vendor else order["vendor_id"], "order_status",
            "Order cancelled", "The order was cancelled.", order_id,
            workspace_type="customer" if vendor else "vendor")
        tx.set(col(NOTIFICATIONS).document(), event)
        return event
    deliver_push(commit(db().transaction()), lookup=doc)


@shops_bp.post("/orders/<order_id>/cancel")
@require_auth
def cancel_order(order_id):
    payload = request.get_json(silent=True) or {}
    reason = (payload.get("reason") or "").strip() if isinstance(payload, dict) else None
    try:
        cancel_order_atomic(order_id, g.user_id, reason=reason)
        return jsonify({"ok": True})
    except PermissionError as exc:
        return jsonify({"detail": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"detail": str(exc)}), 409
