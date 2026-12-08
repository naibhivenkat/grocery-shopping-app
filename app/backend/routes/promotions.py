"""Free, moderated shop/product promotions; no advertising payment is collected.

Shops are vendor profiles in USERS; products are documents in SHOP_ITEMS.
Dates are timezone-aware ISO-8601 strings, normalized to UTC. All content edits
require moderation again. A revision is required when moderating so approval
cannot accidentally apply to content edited since an administrator reviewed it.
"""

import math
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import _extract_token, build_audit_record, decode_token, require_role
from firebase_admin import auth as firebase_auth
from db import AUDIT_LOGS, CUSTOMER_ORDERS, KHATA_LEDGERS, NOTIFICATIONS, SHOP_ITEMS, USER_FAVORITES, USERS, col, db, doc, now_iso, to_dict
from notification_delivery import notification_data, deliver_push
from routes.discounts import RULE_FIELDS, evaluate_promotion, resolve_usage_limits, rules
from routes.khata import KhataError, _money_paise
from routes.measurement import line_paise
import subscription_service as subscriptions
from routes.subscriptions import subscription_error


promotions_bp = Blueprint("promotions", __name__)
promotions_bp.register_error_handler(subscriptions.SubscriptionError, subscription_error)
PROMOTIONS = "promotions"
PROMOTION_REDEMPTIONS = "promotion_redemptions"
CONTENT_FIELDS = {
    "target_type", "shop_id", "product_id", "title", "body", "image_url",
    "starts_at", "ends_at", "promo_code", "usage_limit",
    "per_user_usage_limit", "total_usage_limit",
} | RULE_FIELDS
PUBLIC_FIELDS = {
    "uid", "target_type", "shop_id", "product_id", "city_id", "title", "body",
    "image_url", "starts_at", "ends_at", "target_name",
    "promo_code", "usage_limit", "used_count",
    "per_user_usage_limit", "total_usage_limit", "total_used_count",
} | RULE_FIELDS


class PromotionError(Exception):
    def __init__(self, detail, status=422):
        self.detail = detail
        self.status = status


@promotions_bp.errorhandler(PromotionError)
def _error(error):
    return jsonify({"detail": error.detail}), error.status


def _id(value, field):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
        or value in {".", ".."}
    ):
        raise PromotionError(f"{field} must be a valid document ID")
    return value


def _payload(allowed):
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        raise PromotionError("Request body must be a JSON object")
    unknown = set(value) - allowed
    if unknown:
        raise PromotionError("Unknown or read-only fields: " + ", ".join(sorted(unknown)))
    return value


def _text(value, field, maximum, required=False):
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise PromotionError(f"{field} must be text")
    value = value.strip()
    if (required and not value) or len(value) > maximum:
        raise PromotionError(f"{field} must contain {'1' if required else '0'} to {maximum} characters")
    if any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise PromotionError(f"{field} contains invalid control characters")
    return value


def _date(value, field):
    if not isinstance(value, str) or len(value) > 64:
        raise PromotionError(f"{field} must be an ISO-8601 date with a timezone")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError("missing timezone")
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise PromotionError(f"{field} must be an ISO-8601 date with a timezone")


def _image(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > 2048 or any(c.isspace() for c in value):
        raise PromotionError("image_url must be an HTTPS URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise PromotionError("image_url must be an HTTPS URL")
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username
        or parsed.password or port not in (None, 443) or parsed.fragment
    ):
        raise PromotionError("image_url must be an HTTPS URL without credentials or fragment")
    return value


def _account(*roles):
    """Recheck current database role and suspension, including deleted accounts."""
    _id(g.user_id, "user_id")
    snapshot = doc(USERS, g.user_id).get()
    if not snapshot.exists:
        raise PromotionError("Account not found", 401)
    account = snapshot.to_dict() or {}
    if account.get("is_suspended") or account.get("role") not in roles:
        raise PromotionError("Insufficient permissions", 403)
    return account


def _target(content, vendor_id, vendor):
    target_type = content.get("target_type")
    if not isinstance(target_type, str) or target_type not in {"shop", "product"}:
        raise PromotionError("target_type must be shop or product")
    shop_id = content.get("shop_id")
    if shop_id in (None, ""):
        shop_id = vendor_id
    _id(shop_id, "shop_id")
    if shop_id != vendor_id:
        raise PromotionError("Only your own shop can be promoted", 403)
    city_id = vendor.get("city_id")
    target_name = vendor.get("shop_name") or vendor.get("full_name") or "Shop"
    product_id = content.get("product_id")
    if target_type == "product":
        if product_id in (None, ""):
            raise PromotionError("Select a product for this product promotion")
        _id(product_id, "product_id")
        snapshot = doc(SHOP_ITEMS, product_id).get()
        if not snapshot.exists:
            raise PromotionError("Product not found", 404)
        product = snapshot.to_dict() or {}
        if product.get("vendor_id") != vendor_id:
            raise PromotionError("Only your own product can be promoted", 403)
        if product.get("is_available") is False or product.get("disabled_by_admin"):
            raise PromotionError("Product is unavailable", 409)
        city_id = product.get("city_id") or city_id
        target_name = product.get("name") or "Product"
    elif product_id not in (None, ""):
        raise PromotionError("product_id is only valid for product promotions")
    else:
        product_id = None
    if city_id in (None, ""):
        raw_city = str(vendor.get("city") or "default").strip().lower()
        city_id = re.sub(r"[^a-z0-9_.-]+", "-", raw_city).strip(".-") or "default"
    _id(city_id, "Shop or product city_id")
    return {
        "target_type": target_type, "shop_id": shop_id, "product_id": product_id,
        "city_id": city_id, "target_name": str(target_name)[:200],
    }


def _promo_code(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise PromotionError("promo_code must be text")
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,24}", code):
        raise PromotionError("promo_code must be 3 to 24 uppercase letters, numbers, hyphens, or underscores (e.g. OFF100)")
    return code


def _usage_limit(value, field="usage_limit"):
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
        raise PromotionError(f"{field} must be a positive whole number")
    limit = int(str(value).strip())
    if limit < 1 or limit > 1_000_000:
        raise PromotionError(f"{field} must be between 1 and 1,000,000")
    return limit


def _ensure_unique_promo_code(vendor_id, promo_code, exclude_id=None):
    if not promo_code:
        return
    for snap in col(PROMOTIONS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        if exclude_id and snap.id == exclude_id:
            continue
        existing = snap.to_dict() or {}
        if existing.get("status") == "rejected":
            continue
        if (existing.get("promo_code") or "").upper() == promo_code:
            raise PromotionError(f"Promotion code '{promo_code}' already exists for your shop", 409)


def _content(content, vendor_id, vendor):
    starts = _date(content.get("starts_at"), "starts_at")
    ends = _date(content.get("ends_at"), "ends_at")
    if ends <= starts:
        raise PromotionError("ends_at must be after starts_at")
    if ends <= datetime.now(timezone.utc):
        raise PromotionError("ends_at must be in the future")
    if (ends - starts).days > 90 or (ends - starts).total_seconds() > 90 * 86400:
        raise PromotionError("A promotion can run for at most 90 days")
    try:
        discount_rules = rules(content)
    except KhataError as error:
        raise PromotionError(error.detail) from None
    promo_code = _promo_code(content.get("promo_code"))
    per_user_limit = _usage_limit(content.get("per_user_usage_limit"), "per_user_usage_limit")
    total_limit = _usage_limit(content.get("total_usage_limit"), "total_usage_limit")
    legacy_limit = _usage_limit(content.get("usage_limit"), "usage_limit")
    if total_limit is None and per_user_limit is None and legacy_limit is not None:
        total_limit = legacy_limit
    if promo_code and discount_rules["discount_type"] == "none":
        raise PromotionError("Promo codes require a fixed or percentage discount")
    return {
        **discount_rules, **_target(content, vendor_id, vendor),
        "title": _text(content.get("title"), "title", 100, required=True),
        "body": _text(content.get("body"), "body", 1000),
        "image_url": _image(content.get("image_url")),
        "promo_code": promo_code,
        "per_user_usage_limit": per_user_limit,
        "total_usage_limit": total_limit,
        "usage_limit": total_limit,
        "starts_at": starts.isoformat(), "ends_at": ends.isoformat(),
    }


def _reference(promotion_id):
    return doc(PROMOTIONS, _id(promotion_id, "promotion_id"))


def _owner(snapshot):
    if not snapshot.exists:
        raise PromotionError("Promotion not found", 404)
    data = snapshot.to_dict() or {}
    if data.get("vendor_id") != g.user_id:
        raise PromotionError("Not your promotion", 403)
    return data


def _currently_valid(data, now):
    try:
        usage_limit = data.get("usage_limit")
        used_count = int(data.get("used_count") or 0)
        if isinstance(usage_limit, int) and usage_limit > 0 and used_count >= usage_limit:
            return False
        return (
            not data.get("is_paused")
            and _date(data.get("starts_at"), "starts_at") <= now
            < _date(data.get("ends_at"), "ends_at")
        )
    except PromotionError:
        return False


def _visible_target(data):
    vendor_id = data.get("vendor_id")
    try:
        _id(vendor_id, "vendor_id")
        vendor = doc(USERS, vendor_id).get()
        account = vendor.to_dict() or {}
        if not vendor.exists or account.get("is_suspended") or account.get("role") != "vendor":
            return False
        if data.get("target_type") == "product":
            _id(data.get("product_id"), "product_id")
            snapshot = doc(SHOP_ITEMS, data["product_id"]).get()
            product = snapshot.to_dict() or {}
            if (not snapshot.exists or product.get("vendor_id") != vendor_id
                or product.get("is_available") is False or product.get("disabled_by_admin")):
                return False
            stock = product.get("stock_quantity")
            if stock is not None:
                stock = float(stock)
                if not math.isfinite(stock) or stock <= 0:
                    return False
        return True
    except (PromotionError, TypeError, ValueError):
        return False


@promotions_bp.get("/promotions")
def list_promotions():
    # Shop campaigns belong only on that shop's page. Legacy global-feed
    # callers receive an empty list; admin advertisements have a separate feed.
    shop_id = request.args.get("shop_id")
    if shop_id is not None:
        _id(shop_id, "shop_id")
    city_id = request.args.get("city_id")
    if city_id is not None:
        _id(city_id, "city_id")
    try:
        limit = int(request.args.get("limit", "20"))
    except ValueError:
        raise PromotionError("limit must be an integer from 1 to 100")
    if not 1 <= limit <= 100:
        raise PromotionError("limit must be an integer from 1 to 100")
    if not shop_id:
        return jsonify([])
    query = col(PROMOTIONS).where(filter=FieldFilter("status", "==", "approved"))
    query = query.where(filter=FieldFilter("shop_id", "==", shop_id))
    if city_id:
        query = query.where(filter=FieldFilter("city_id", "==", city_id))
    now = datetime.now(timezone.utc)
    items = []
    for snapshot in query.stream():
        data = to_dict(snapshot)
        if _currently_valid(data, now) and _visible_target(data):
            items.append({key: data.get(key) for key in PUBLIC_FIELDS})
            if len(items) >= limit:
                break
    return jsonify(items)


@promotions_bp.get("/promotions/mine")
@require_role("vendor")
def my_promotions():
    _account("vendor")
    query = col(PROMOTIONS).where(filter=FieldFilter("vendor_id", "==", g.user_id))
    items = [to_dict(snapshot) for snapshot in query.stream()]
    items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return jsonify(items)


@promotions_bp.get("/promotions/available")
def list_available_promotions():
    """Customer-facing discovery across all shops or a specific shop."""
    shop_id = request.args.get("shop_id")
    if shop_id:
        _id(shop_id, "shop_id")
    city_id = request.args.get("city_id")
    if city_id:
        _id(city_id, "city_id")
    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        raise PromotionError("limit must be an integer from 1 to 100")
    if not 1 <= limit <= 100:
        raise PromotionError("limit must be an integer from 1 to 100")
    query = col(PROMOTIONS).where(filter=FieldFilter("status", "==", "approved"))
    if shop_id:
        query = query.where(filter=FieldFilter("shop_id", "==", shop_id))
    elif city_id:
        query = query.where(filter=FieldFilter("city_id", "==", city_id))
    now = datetime.now(timezone.utc)
    items = []
    for snapshot in query.stream():
        data = to_dict(snapshot)
        if _currently_valid(data, now) and _visible_target(data):
            items.append({key: data.get(key) for key in PUBLIC_FIELDS})
            if len(items) >= limit:
                break
    return jsonify(items)


def _optional_authenticated_customer_id():
    token = _extract_token()
    if not token:
        return None
    try:
        payload = decode_token(token)
        sub = payload.get("sub")
        return sub if isinstance(sub, str) and sub and "/" not in sub else None
    except Exception:
        try:
            payload = firebase_auth.verify_id_token(token, check_revoked=False)
            uid = payload.get("uid")
            if not isinstance(uid, str) or not uid:
                return None
            snap = next(
                iter(col(USERS).where(filter=FieldFilter("firebase_id", "==", uid)).limit(1).stream()),
                None,
            )
            return snap.id if snap is not None else None
        except Exception:
            return None


def _customer_redemptions_for_vendor(customer_id, vendor_id):
    if not customer_id:
        return {}
    counts = {}
    for snap in col(PROMOTION_REDEMPTIONS).where(filter=FieldFilter("customer_id", "==", customer_id)).stream():
        data = snap.to_dict() or {}
        if data.get("vendor_id") != vendor_id or data.get("reversed") is True:
            continue
        pid = data.get("promotion_id")
        if pid:
            counts[pid] = counts.get(pid, 0) + 1
    return counts


def _offer_breakdown(promo, normalized, disc_paise, ok):
    norm = normalized or {}
    eligible_amt = norm.get("eligible_amount") if ok else None
    before_cap = norm.get("calculated_before_cap") if ok else None
    cap_applied = bool(norm.get("cap_applied")) if ok else False
    return {
        "eligible_amount": eligible_amt,
        "calculated_before_cap": before_cap,
        "maximum_discount_amount": promo.get("maximum_discount_amount"),
        "cap_applied": cap_applied,
        "discount_amount": disc_paise / 100 if ok else 0.0,
    }


def _applied_payload(uid, promo, normalized, disc_paise, selection_mode):
    return {
        "uid": uid,
        "title": promo.get("title") or "Shop Offer",
        "promo_code": promo.get("promo_code"),
        "target_type": promo.get("target_type") or "shop",
        "discount_type": promo.get("discount_type"),
        "discount_value": promo.get("discount_value", 0),
        "minimum_order_amount": promo.get("minimum_order_amount", 0),
        "per_user_usage_limit": promo.get("per_user_usage_limit"),
        "total_usage_limit": promo.get("total_usage_limit"),
        "selection_mode": selection_mode,
        **_offer_breakdown(promo, normalized, disc_paise, True),
    }


@promotions_bp.post("/promotions/evaluate")
def evaluate_cart_promotions():
    """Authoritative server-side cart promotion & promo-code evaluation (read-only)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise PromotionError("Request body must be a JSON object")
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list) or not raw_items:
        raise PromotionError("At least one cart item is required")
    requested_code = _promo_code(payload.get("promo_code"))
    requested_promo_id = payload.get("promotion_id")
    if requested_promo_id not in (None, ""):
        _id(requested_promo_id, "promotion_id")
    else:
        requested_promo_id = None

    lines = []
    vendor_ids = set()
    subtotal_paise = 0
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise PromotionError("Each item must be an object")
        item_id = _id(entry.get("item_id"), "item_id")
        qty_raw = entry.get("quantity", 1)
        if isinstance(qty_raw, bool) or not str(qty_raw).isdigit() or int(qty_raw) < 1:
            raise PromotionError("quantity must be a positive integer")
        qty = int(qty_raw)
        snap = doc(SHOP_ITEMS, item_id).get()
        if not snap.exists:
            raise PromotionError(f"Item {item_id} not found", 404)
        item = snap.to_dict() or {}
        vid = item.get("vendor_id")
        if not vid:
            raise PromotionError("Item shop is unavailable", 409)
        vendor_ids.add(vid)
        price_paise = _money_paise(item.get("price"))
        gross = line_paise(price_paise, qty, item)
        subtotal_paise += gross
        lines.append((item_id, gross))

    if len(vendor_ids) != 1:
        raise PromotionError("Evaluate offers for one shop at a time", 422)
    vendor_id = next(iter(vendor_ids))

    now = datetime.now(timezone.utc)
    customer_id = _optional_authenticated_customer_id()
    redemptions_map = _customer_redemptions_for_vendor(customer_id, vendor_id)
    snaps = list(col(PROMOTIONS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream())

    available_offers = []
    applied_offer = None
    code_error = None
    matched_code_snap = None
    matched_id_snap = None
    offer_by_uid = {}

    for snap in snaps:
        promo = snap.to_dict() or {}
        customer_used = redemptions_map.get(snap.id, 0)
        ok, disc_paise, reason, normalized, _ = evaluate_promotion(
            snap.id, promo, vendor_id, lines, now=now, customer_redemptions=customer_used
        )
        if requested_code and (promo.get("promo_code") or "").upper() == requested_code:
            matched_code_snap = (snap, promo, ok, disc_paise, reason, normalized)
        if requested_promo_id and snap.id == requested_promo_id:
            matched_id_snap = (snap, promo, ok, disc_paise, reason, normalized)

        # Show approved, non-paused, non-expired offers (and skip advertising-only)
        if promo.get("status") != "approved" or promo.get("is_paused"):
            continue
        if promo.get("discount_type") in (None, "none"):
            continue
        if reason in {"This offer has expired.", "This offer has not started yet."}:
            continue
        per_user_limit, total_limit, total_used = resolve_usage_limits(promo)
        breakdown = _offer_breakdown(promo, normalized, disc_paise, ok)
        offer_entry = {
            "uid": snap.id,
            "title": promo.get("title") or "Shop Offer",
            "body": promo.get("body") or "",
            "promo_code": promo.get("promo_code"),
            "target_type": promo.get("target_type") or "shop",
            "target_name": promo.get("target_name") or "",
            "product_id": promo.get("product_id"),
            "discount_type": promo.get("discount_type"),
            "discount_value": promo.get("discount_value", 0),
            "minimum_order_amount": promo.get("minimum_order_amount", 0),
            "maximum_discount_amount": promo.get("maximum_discount_amount"),
            "usage_limit": promo.get("usage_limit"),
            "per_user_usage_limit": per_user_limit,
            "total_usage_limit": total_limit,
            "used_count": total_used,
            "total_used_count": total_used,
            "customer_used_count": customer_used,
            "eligible": ok,
            "reason": reason,
            "estimated_discount": disc_paise / 100 if ok else 0.0,
            **breakdown,
        }
        available_offers.append(offer_entry)
        offer_by_uid[snap.id] = (promo, normalized, disc_paise)

    if requested_code:
        if matched_code_snap is None:
            code_error = f"Promotion code '{requested_code}' is not valid for this shop."
        else:
            snap, promo, ok, disc_paise, reason, normalized = matched_code_snap
            if not ok:
                code_error = reason or f"Promotion code '{requested_code}' cannot be applied."
            else:
                applied_offer = _applied_payload(snap.id, promo, normalized, disc_paise, "code")
    elif requested_promo_id:
        if matched_id_snap is None:
            code_error = "Selected promotion was not found."
        else:
            snap, promo, ok, disc_paise, reason, normalized = matched_id_snap
            if not ok:
                code_error = reason or "Selected promotion is not eligible for this cart."
            else:
                applied_offer = _applied_payload(snap.id, promo, normalized, disc_paise, "manual")
    elif payload.get("auto_apply", True):
        auto_eligible = [o for o in available_offers if o["eligible"] and not o.get("promo_code")]
        if auto_eligible:
            auto_eligible.sort(key=lambda o: (-o["estimated_discount"], o["uid"]))
            best = auto_eligible[0]
            promo, normalized, disc_paise = offer_by_uid[best["uid"]]
            applied_offer = _applied_payload(best["uid"], promo, normalized, disc_paise, "auto")

    disc_val = applied_offer["discount_amount"] if applied_offer else 0.0
    disc_paise = _money_paise(disc_val, allow_zero=True)
    final_paise = max(0, subtotal_paise - disc_paise)
    return jsonify({
        "vendor_id": vendor_id,
        "subtotal": subtotal_paise / 100,
        "discount_amount": disc_paise / 100,
        "eligible_amount": applied_offer.get("eligible_amount") if applied_offer else None,
        "calculated_before_cap": applied_offer.get("calculated_before_cap") if applied_offer else None,
        "maximum_discount_amount": applied_offer.get("maximum_discount_amount") if applied_offer else None,
        "cap_applied": bool(applied_offer.get("cap_applied")) if applied_offer else False,
        "final_total": final_paise / 100,
        "applied_promotion": applied_offer,
        "code_error": code_error,
        "available_offers": available_offers,
    })


@promotions_bp.post("/promotions")
@require_role("vendor")
def create_promotion():
    account = _account("vendor")
    content = _content(_payload(CONTENT_FIELDS), g.user_id, account)
    _ensure_unique_promo_code(g.user_id, content.get("promo_code"))
    ref = col(PROMOTIONS).document()
    timestamp = now_iso()
    @firestore.transactional
    def create(transaction):
        apply_capability = subscriptions.catalog_change_plan(transaction, g.user_id, capability="promotions", lookup=doc)
        transaction.set(ref, {
        **content, "vendor_id": g.user_id, "status": "pending", "is_paused": False,
        "revision": 1, "price_paise": 0, "used_count": 0, "total_used_count": 0, "moderation_reason": None,
        "moderated_at": None, "moderated_by": None, "approved_revision": None,
        "created_at": timestamp, "updated_at": timestamp,
        })
        apply_capability()
    create(db().transaction())
    return jsonify(to_dict(ref.get())), 201


@promotions_bp.put("/promotions/<promotion_id>")
@require_role("vendor")
def update_promotion(promotion_id):
    account = _account("vendor")
    payload = _payload(CONTENT_FIELDS)
    if not payload:
        raise PromotionError("At least one content field is required")
    ref = _reference(promotion_id)

    @firestore.transactional
    def update(transaction):
        data = _owner(ref.get(transaction=transaction))
        merged = {key: data.get(key) for key in CONTENT_FIELDS}
        merged.update(payload)
        if payload.get("target_type") == "shop":
            merged["product_id"] = payload.get("product_id")
        content = _content(merged, g.user_id, account)
        _ensure_unique_promo_code(g.user_id, content.get("promo_code"), exclude_id=promotion_id)
        apply_capability = subscriptions.catalog_change_plan(transaction, g.user_id, capability="promotions", lookup=doc)
        transaction.update(ref, {
            **content, "status": "pending", "revision": data.get("revision", 0) + 1,
            "moderation_reason": None, "moderated_at": None, "moderated_by": None, "approved_revision": None,
            "updated_at": now_iso(),
        })
        apply_capability()

    update(db().transaction())
    return jsonify(to_dict(ref.get()))


@promotions_bp.patch("/promotions/<promotion_id>/pause")
@require_role("vendor")
def pause_promotion(promotion_id):
    _account("vendor")
    payload = _payload({"is_paused"})
    if not isinstance(payload.get("is_paused"), bool):
        raise PromotionError("is_paused must be true or false")
    ref = _reference(promotion_id)

    @firestore.transactional
    def pause(transaction):
        _owner(ref.get(transaction=transaction))
        apply_capability = subscriptions.catalog_change_plan(transaction, g.user_id, capability="promotions", lookup=doc) if not payload["is_paused"] else (lambda: None)
        transaction.update(ref, {"is_paused": payload["is_paused"], "updated_at": now_iso()})
        apply_capability()

    pause(db().transaction())
    return jsonify(to_dict(ref.get()))


@promotions_bp.get("/promotions/admin")
@require_role("admin", "super_admin")
def moderation_queue():
    _account("admin", "super_admin")
    status = request.args.get("status", "pending")
    if status not in {"pending", "approved", "rejected"}:
        raise PromotionError("status must be pending, approved, or rejected")
    query = col(PROMOTIONS).where(filter=FieldFilter("status", "==", status))
    items = [to_dict(snapshot) for snapshot in query.stream()]
    items.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    return jsonify(items)


def _eligible_customer_ids_for_promotion(vendor_id, city_id):
    customer_ids = set()
    for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        cid = (snap.to_dict() or {}).get("customer_id")
        if cid:
            customer_ids.add(cid)
    for snap in col(KHATA_LEDGERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        cid = (snap.to_dict() or {}).get("customer_id")
        if cid:
            customer_ids.add(cid)
    for snap in col(USER_FAVORITES).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
        cid = (snap.to_dict() or {}).get("user_id")
        if cid:
            customer_ids.add(cid)
    if city_id and city_id != "default":
        for snap in col(USERS).where(filter=FieldFilter("city_id", "==", city_id)).stream():
            u = snap.to_dict() or {}
            if u.get("role") == "customer":
                customer_ids.add(snap.id)

    eligible = []
    for cid in sorted(customer_ids):
        if cid == vendor_id:
            continue
        u_snap = doc(USERS, cid).get()
        if not u_snap.exists:
            continue
        u = u_snap.to_dict() or {}
        if u.get("is_suspended") or u.get("role") not in {"customer", "vendor", "service"}:
            continue
        if u.get("notifications_enabled") is False or u.get("promotion_notifications_enabled") is False:
            continue
        eligible.append(cid)
    return eligible[:200]


def _notify_customers_for_promotion(promotion_id, data, revision):
    now = datetime.now(timezone.utc)
    try:
        if data.get("is_paused") or _date(data.get("ends_at"), "ends_at") <= now:
            return []
    except PromotionError:
        return []
    if data.get("discount_type") == "none":
        return []
    vendor_id = data.get("vendor_id")
    city_id = data.get("city_id")
    v_snap = doc(USERS, vendor_id).get() if vendor_id else None
    v_data = v_snap.to_dict() or {} if v_snap and v_snap.exists else {}
    shop_name = v_data.get("shop_name") or v_data.get("full_name") or data.get("target_name") or "Shop"

    disc_type = data.get("discount_type")
    disc_val = float(data.get("discount_value") or 0)
    disc_label = f"{disc_val:g}% OFF" if disc_type == "percentage" else f"₹{disc_val:g} OFF"
    promo_code = data.get("promo_code")
    min_order = float(data.get("minimum_order_amount") or 0)
    if promo_code:
        title = f"New offer at {shop_name} — {disc_label}"
        body = f"New promotion code: {promo_code}. {disc_label}"
        if min_order > 0:
            body += f" · Minimum purchase ₹{min_order:g}"
        body += ". Tap to view."
    else:
        title = f"New offer at {shop_name} — {disc_label}"
        body = f"New offer at {shop_name} — {disc_label}. Tap to view."

    events = []
    pending_writes = []
    for cid in _eligible_customer_ids_for_promotion(vendor_id, city_id):
        notif_id = f"cust_promo_{promotion_id}_{revision}_{cid}"
        notif_ref = doc(NOTIFICATIONS, notif_id)
        if notif_ref.get().exists:
            continue
        event = {
            **notification_data(cid, "promotion_offer", title, body, promotion_id),
            "vendor_id": vendor_id,
            "shop_name": shop_name,
            "promotion_id": promotion_id,
            "promo_code": promo_code,
        }
        pending_writes.append((notif_ref, event))
        events.append(event)
    if pending_writes:
        @firestore.transactional
        def persist(tx):
            for n_ref, n_event in pending_writes:
                tx.set(n_ref, n_event)
        persist(db().transaction())
    return events


@promotions_bp.post("/promotions/<promotion_id>/moderation")
@require_role("admin", "super_admin")
def moderate_promotion(promotion_id):
    _account("admin", "super_admin")
    payload = _payload({"decision", "revision", "reason"})
    decision = payload.get("decision")
    if not isinstance(decision, str) or decision not in {"approved", "rejected"}:
        raise PromotionError("decision must be approved or rejected")
    revision = payload.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise PromotionError("revision must be the positive integer reviewed by the administrator")
    reason = _text(payload.get("reason"), "reason", 500, required=decision == "rejected")
    ref = _reference(promotion_id)
    audit_ref = col(AUDIT_LOGS).document()
    actor_account = _account("admin", "super_admin")

    @firestore.transactional
    def moderate(transaction):
        snapshot = ref.get(transaction=transaction)
        if not snapshot.exists:
            raise PromotionError("Promotion not found", 404)
        data = snapshot.to_dict() or {}
        if data.get("revision") != revision:
            raise PromotionError("Promotion changed; review the current revision", 409)
        if data.get("status") != "pending":
            raise PromotionError("Only pending promotions can be moderated", 409)
        if decision == "approved":
            if _date(data.get("ends_at"), "ends_at") <= datetime.now(timezone.utc):
                raise PromotionError("Cannot approve an expired promotion", 409)
            if not _visible_target(data):
                raise PromotionError("The promoted shop or product is unavailable", 409)
        apply_capability = subscriptions.catalog_change_plan(transaction, data["vendor_id"], capability="promotions", lookup=doc) if decision == "approved" else (lambda: None)
        timestamp = now_iso()
        transaction.update(ref, {
            "status": decision, "moderation_reason": reason or None,
            "moderated_by": g.user_id, "moderated_at": timestamp, "updated_at": timestamp,
            "approved_revision": revision if decision == "approved" else None,
        })
        apply_capability()
        transaction.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                actor_account.get("email") or "",
                f"promotion_{decision}",
                promotion_id,
                "promotion",
                actor_role=actor_account.get("role") or "admin",
                actor_name=actor_account.get("full_name") or actor_account.get("email") or g.user_id,
                target_name=data.get("promo_code") or data.get("title") or promotion_id,
                summary=f"Promotion {decision}: {data.get('title') or promotion_id}",
                reason=reason or None,
                before={"status": data.get("status"), "revision": revision},
                after={"status": decision, "revision": revision},
            ),
        )
        event = notification_data(data['vendor_id'], 'promotion_review', 'Promotion ' + decision,
                                  reason or 'Your shop promotion is approved.', promotion_id)
        transaction.set(doc(NOTIFICATIONS, f'promotion_{promotion_id}_{revision}_{decision}'), event)
        return event, data

    event, promo_data = moderate(db().transaction())
    deliver_push(event, lookup=doc)
    if decision == "approved":
        for cust_event in _notify_customers_for_promotion(promotion_id, promo_data, revision):
            deliver_push(cust_event, lookup=doc)
    return jsonify(to_dict(ref.get()))
