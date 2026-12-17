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
COLL_SERVICES = "provider_services"
COLL_PROFILES = "provider_profiles"
COLL_BOOKINGS = "service_bookings"
CAMPAIGN_ANALYTICS_EVENTS = "campaign_analytics_events"
CAMPAIGN_TYPES = {
    "shop_advertisement",
    "shop_welcome_offer",
    "product_advertisement",
    "product_discount",
    "shop_wide_discount",
    "seasonal_campaign",
    "customer_acquisition",
    "service_provider_advertisement",
    "service_booking_discount",
    "service_provider_welcome_offer",
    "platform_festival",
    "platform_welcome",
    "platform_seasonal",
    "featured_banner",
    "service_discount",
}
CAMPAIGN_CATEGORIES = {
    "advertisement_only",
    "promotional_advertisement",
    "discount_campaign",
    "festival_campaign",
    "welcome_campaign",
    "seasonal_campaign",
    "shop_campaign",
    "product_campaign",
    "service_provider_campaign",
    "service_campaign",
    "platform_wide",
}
CAMPAIGN_KINDS = {"advertisement_only", "advertisement_with_promotion", "promotion_only", "advertisement", "promotion"}
ELIGIBLE_AUDIENCES = {"all_customers", "new_customers", "existing_customers"}
TARGET_AUDIENCES = {"customer", "vendor", "service", "all_users"}
PLACEMENTS = {"home_carousel", "home_banner", "shop_banner", "product_badge", "service_discovery", "service_details", "cart", "checkout", "all"}
FUNDING_SOURCES = {"platform_funded", "shop_funded", "provider_funded"}
SCOPES = {"platform_wide", "selected_shops", "selected_products", "selected_services", "selected_categories"}

CONTENT_FIELDS = {
    "target_type", "shop_id", "product_id", "service_id",
    "title", "body", "image_url", "starts_at", "ends_at", "promo_code",
    "usage_limit", "per_user_usage_limit", "total_usage_limit",
    "campaign_kind", "campaign_type", "campaign_category", "eligible_audience", "target_audience",
    "placement", "is_draft",
} | RULE_FIELDS
ADMIN_CAMPAIGN_FIELDS = {
    "city_id", "eligible_shop_ids", "eligible_product_ids", "eligible_service_ids",
    "eligible_categories", "funding_source", "priority", "internal_notes",
    "combinable", "scope",
}
CAMPAIGN_CONTENT_FIELDS = CONTENT_FIELDS | ADMIN_CAMPAIGN_FIELDS
PUBLIC_FIELDS = {
    "uid", "target_type", "shop_id", "product_id", "service_id",
    "city_id", "title", "body", "image_url", "starts_at", "ends_at",
    "target_name", "owner_role", "campaign_kind", "campaign_type", "campaign_category",
    "eligible_audience", "target_audience", "placement", "funding_source", "scope",
    "eligible_shop_ids", "eligible_product_ids", "eligible_service_ids", "eligible_categories",
    "priority", "combinable",
    "promo_code", "usage_limit", "used_count",
    "per_user_usage_limit", "total_usage_limit", "total_used_count",
    "analytics",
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
    role = vendor.get("role")
    target_type = content.get("target_type")
    if role in {"admin", "super_admin"} and target_type == "platform":
        city_id = content.get("city_id") or "all"
        if city_id != "all":
            _id(city_id, "city_id")
        return {
            "target_type": "platform",
            "shop_id": "platform",
            "product_id": None,
            "service_id": None,
            "city_id": city_id,
            "target_name": "LocalShop Platform",
            "owner_role": "admin",
        }
    if not isinstance(target_type, str) or target_type not in {"shop", "product", "provider", "service"}:
        raise PromotionError("target_type must be shop, product, provider, or service")
    if target_type in {"shop", "product"} and role != "vendor":
        raise PromotionError("target_type must be provider or service for service providers")
    if target_type in {"provider", "service"} and role != "service":
        raise PromotionError("target_type must be shop or product")

    shop_id = content.get("shop_id")
    if shop_id in (None, ""):
        shop_id = vendor_id
    _id(shop_id, "shop_id")
    if shop_id != vendor_id:
        raise PromotionError("Only your own business can be promoted", 403)

    city_id = content.get("city_id") or vendor.get("city_id")
    if role == "service":
        prof_snap = doc(COLL_PROFILES, vendor_id).get()
        prof = prof_snap.to_dict() or {} if prof_snap.exists else {}
        target_name = prof.get("business_name") or vendor.get("full_name") or "Service Provider"
        city_id = content.get("city_id") or prof.get("city_id") or city_id
    else:
        target_name = vendor.get("shop_name") or vendor.get("full_name") or "Shop"

    product_id = content.get("product_id")
    service_id = content.get("service_id")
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
        city_id = content.get("city_id") or product.get("city_id") or city_id
        target_name = product.get("name") or "Product"
        service_id = None
    elif target_type == "service":
        if service_id in (None, ""):
            raise PromotionError("Select a service for this service promotion")
        _id(service_id, "service_id")
        snapshot = doc(COLL_SERVICES, service_id).get()
        if not snapshot.exists:
            raise PromotionError("Service not found", 404)
        svc = snapshot.to_dict() or {}
        if svc.get("provider_id") != vendor_id:
            raise PromotionError("Only your own service can be promoted", 403)
        if svc.get("is_deleted") or svc.get("is_active") is False:
            raise PromotionError("Service is unavailable", 409)
        target_name = svc.get("title") or "Service"
        product_id = None
    else:
        if product_id not in (None, ""):
            raise PromotionError("product_id is only valid for product promotions")
        if service_id not in (None, ""):
            raise PromotionError("service_id is only valid for service promotions")
        product_id = None
        service_id = None

    if city_id in (None, ""):
        raw_city = str(vendor.get("city") or "default").strip().lower()
        city_id = re.sub(r"[^a-z0-9_.-]+", "-", raw_city).strip(".-") or "default"
    _id(city_id, "Shop or product city_id")
    return {
        "target_type": target_type,
        "shop_id": shop_id,
        "product_id": product_id,
        "service_id": service_id,
        "city_id": city_id,
        "target_name": str(target_name)[:200],
        "owner_role": role,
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
    image_url = _image(content.get("image_url"))
    target_info = _target(content, vendor_id, vendor)
    campaign_kind = content.get("campaign_kind")
    if campaign_kind is not None:
        if not isinstance(campaign_kind, str) or campaign_kind not in CAMPAIGN_KINDS:
            raise PromotionError("Invalid campaign_kind")
        if campaign_kind == "advertisement_only" and discount_rules["discount_type"] != "none":
            raise PromotionError("Advertisement-only campaigns cannot specify a discount")
        if campaign_kind in {"advertisement_with_promotion", "promotion_only"} and discount_rules["discount_type"] == "none":
            raise PromotionError("Promotional campaigns require a fixed or percentage discount")
    else:
        if discount_rules["discount_type"] == "none":
            campaign_kind = "advertisement_only"
        elif image_url:
            campaign_kind = "advertisement_with_promotion"
        else:
            campaign_kind = "promotion_only"

    campaign_type = content.get("campaign_type")
    if campaign_type is not None:
        if not isinstance(campaign_type, str) or campaign_type not in CAMPAIGN_TYPES:
            raise PromotionError("Invalid campaign_type")
    else:
        tt = target_info["target_type"]
        if tt == "provider":
            campaign_type = "service_provider_advertisement" if discount_rules["discount_type"] == "none" else "service_booking_discount"
        elif tt == "service":
            campaign_type = "service_booking_discount"
        elif tt == "product":
            campaign_type = "product_advertisement" if discount_rules["discount_type"] == "none" else "product_discount"
        else:
            campaign_type = "shop_advertisement" if discount_rules["discount_type"] == "none" else "shop_wide_discount"

    eligible_audience = content.get("eligible_audience") or "all_customers"
    if not isinstance(eligible_audience, str) or eligible_audience not in ELIGIBLE_AUDIENCES:
        raise PromotionError("eligible_audience must be all_customers, new_customers, or existing_customers")

    target_audience = content.get("target_audience") or "customer"
    if not isinstance(target_audience, str) or target_audience not in TARGET_AUDIENCES:
        raise PromotionError("Invalid target_audience")

    placement = content.get("placement")
    if placement is not None:
        if not isinstance(placement, str) or placement not in PLACEMENTS:
            raise PromotionError("Invalid placement")
    else:
        tt = target_info["target_type"]
        placement = "service_discovery" if tt in {"provider", "service"} else "all"

    is_draft = bool(content.get("is_draft") is True)
    role = vendor.get("role")
    is_admin = role in {"admin", "super_admin"}
    tt = target_info["target_type"]

    campaign_category = content.get("campaign_category")
    if campaign_category is not None:
        if not isinstance(campaign_category, str) or campaign_category not in CAMPAIGN_CATEGORIES:
            raise PromotionError("Invalid campaign_category")
    else:
        if tt == "platform":
            campaign_category = "platform_wide"
        elif campaign_kind == "advertisement_only":
            campaign_category = "advertisement_only"
        elif tt == "product":
            campaign_category = "product_campaign"
        elif tt == "service":
            campaign_category = "service_campaign"
        elif tt == "provider":
            campaign_category = "service_provider_campaign"
        else:
            campaign_category = "shop_campaign"

    funding_source = content.get("funding_source")
    if funding_source is not None:
        if not isinstance(funding_source, str) or funding_source not in FUNDING_SOURCES:
            raise PromotionError("Invalid funding_source")
        if funding_source == "platform_funded" and not is_admin:
            raise PromotionError("Only admins can create platform-funded campaigns", 403)
    else:
        funding_source = (
            "platform_funded" if tt == "platform" else ("provider_funded" if tt in {"provider", "service"} else "shop_funded")
        )

    scope = content.get("scope")
    if scope is not None:
        if not isinstance(scope, str) or scope not in SCOPES:
            raise PromotionError("Invalid scope")
        if scope == "platform_wide" and not is_admin:
            raise PromotionError("Only admins can create platform-wide campaigns", 403)
    else:
        scope = "platform_wide" if tt == "platform" else ("selected_products" if tt == "product" else ("selected_services" if tt == "service" else "selected_shops"))

    priority = content.get("priority", 0)
    if priority is None:
        priority = 0
    if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 1000:
        raise PromotionError("priority must be an integer from 0 to 1000")

    def _id_list(field):
        raw = content.get(field)
        if raw in (None, ""):
            return []
        if not isinstance(raw, list) or len(raw) > 200:
            raise PromotionError(f"{field} must be a list of at most 200 identifiers")
        return [_id(x, field) for x in raw]

    eligible_shop_ids = _id_list("eligible_shop_ids") if is_admin else []
    eligible_product_ids = _id_list("eligible_product_ids") if is_admin else []
    eligible_service_ids = _id_list("eligible_service_ids") if is_admin else []
    raw_cats = content.get("eligible_categories")
    eligible_categories = []
    if raw_cats not in (None, ""):
        if not isinstance(raw_cats, list) or len(raw_cats) > 50:
            raise PromotionError("eligible_categories must be a list of at most 50 categories")
        eligible_categories = [str(c).strip()[:80] for c in raw_cats if str(c).strip()]

    combinable = bool(content.get("combinable") is True)
    internal_notes = _text(content.get("internal_notes"), "internal_notes", 1000) if is_admin else None

    return {
        **discount_rules, **target_info,
        "title": _text(content.get("title"), "title", 100, required=True),
        "body": _text(content.get("body"), "body", 1000),
        "image_url": image_url,
        "promo_code": promo_code,
        "per_user_usage_limit": per_user_limit,
        "total_usage_limit": total_limit,
        "usage_limit": total_limit,
        "campaign_kind": campaign_kind,
        "campaign_type": campaign_type,
        "campaign_category": campaign_category,
        "eligible_audience": eligible_audience,
        "target_audience": target_audience,
        "placement": placement,
        "funding_source": funding_source,
        "scope": scope,
        "priority": priority,
        "combinable": combinable,
        "eligible_shop_ids": eligible_shop_ids,
        "eligible_product_ids": eligible_product_ids,
        "eligible_service_ids": eligible_service_ids,
        "eligible_categories": eligible_categories,
        **({"internal_notes": internal_notes} if internal_notes else {}),
        "is_draft": is_draft,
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
        if data.get("disabled_by_admin") or data.get("is_draft"):
            return False
        _, total_limit, total_used = resolve_usage_limits(data)
        if isinstance(total_limit, int) and total_limit > 0 and total_used >= total_limit:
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
        role = account.get("role")
        if not vendor.exists or account.get("is_suspended") or role not in {"vendor", "service"}:
            return False
        target_type = data.get("target_type")
        if target_type in {"provider", "service"}:
            if role != "service":
                return False
            prof_snap = doc(COLL_PROFILES, vendor_id).get()
            prof = prof_snap.to_dict() or {} if prof_snap.exists else {}
            if prof_snap.exists and prof.get("is_active") is False:
                return False
            if target_type == "service":
                _id(data.get("service_id"), "service_id")
                svc_snap = doc(COLL_SERVICES, data["service_id"]).get()
                svc = svc_snap.to_dict() or {}
                if (not svc_snap.exists or svc.get("provider_id") != vendor_id
                        or svc.get("is_deleted") or svc.get("is_active") is False):
                    return False
        elif target_type == "product":
            if role != "vendor":
                return False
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
        elif target_type == "shop" and role != "vendor":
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
@promotions_bp.get("/campaigns/mine")
@require_role("vendor", "service")
def my_promotions():
    _account("vendor", "service")
    query = col(PROMOTIONS).where(filter=FieldFilter("vendor_id", "==", g.user_id))
    items = [to_dict(snapshot) for snapshot in query.stream()]
    items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return jsonify(items)


@promotions_bp.get("/promotions/available")
@promotions_bp.get("/campaigns/available")
def list_available_promotions():
    """Customer-facing discovery across all shops/providers or a specific business."""
    shop_id = request.args.get("shop_id")
    if shop_id:
        _id(shop_id, "shop_id")
    city_id = request.args.get("city_id")
    if city_id:
        _id(city_id, "city_id")
    target_type_filter = request.args.get("target_type")
    placement_filter = request.args.get("placement")
    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        raise PromotionError("limit must be an integer from 1 to 100")
    if not 1 <= limit <= 100:
        raise PromotionError("limit must be an integer from 1 to 100")
    query = col(PROMOTIONS).where(filter=FieldFilter("status", "==", "approved"))
    if shop_id:
        snaps = list(query.where(filter=FieldFilter("shop_id", "==", shop_id)).stream())
        platform_snaps = list(col(PROMOTIONS).where(filter=FieldFilter("target_type", "==", "platform")).stream())
        seen = {s.id for s in snaps}
        for ps in platform_snaps:
            if ps.id not in seen:
                p_data = ps.to_dict() or {}
                e_shops = p_data.get("eligible_shop_ids") or []
                if p_data.get("status") == "approved" and (not e_shops or shop_id in e_shops):
                    snaps.append(ps)
    else:
        snaps = list(query.stream())
    now = datetime.now(timezone.utc)
    items = []
    for snapshot in snaps:
        data = to_dict(snapshot)
        if city_id and not shop_id and data.get("city_id") not in {city_id, "all", "default", None, ""}:
            continue
        if target_type_filter and data.get("target_type") != target_type_filter:
            continue
        if placement_filter and data.get("placement") not in {placement_filter, "all", None}:
            continue
        if _currently_valid(data, now) and (_visible_target(data) if data.get("target_type") != "platform" else True):
            items.append({key: data.get(key) for key in PUBLIC_FIELDS})
            if len(items) >= limit:
                break
    items.sort(key=lambda x: (-int(x.get("priority") or 0), x.get("starts_at") or ""))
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


def _customer_redemptions_for_vendor(customer_id, vendor_id=None):
    if not customer_id:
        return {}
    counts = {}
    for snap in col(PROMOTION_REDEMPTIONS).where(filter=FieldFilter("customer_id", "==", customer_id)).stream():
        data = snap.to_dict() or {}
        if data.get("reversed") is True:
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
        "bundle_quantity": promo.get("bundle_quantity"),
        "bundle_price": promo.get("bundle_price"),
        "max_bundles_per_order": promo.get("max_bundles_per_order"),
        "minimum_order_amount": promo.get("minimum_order_amount", 0),
        "per_user_usage_limit": promo.get("per_user_usage_limit"),
        "total_usage_limit": promo.get("total_usage_limit"),
        "selection_mode": selection_mode,
        **_offer_breakdown(promo, normalized, disc_paise, True),
    }


def _is_new_customer_for_business(customer_id, vendor_id, *, is_platform=False):
    if not customer_id:
        return None
    for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("customer_id", "==", customer_id)).stream():
        data = snap.to_dict() or {}
        if (is_platform or data.get("vendor_id") == vendor_id) and data.get("status") not in {"cancelled", "rejected"}:
            return False
    for snap in col(COLL_BOOKINGS).where(filter=FieldFilter("requester_id", "==", customer_id)).stream():
        data = snap.to_dict() or {}
        if (is_platform or data.get("provider_id") == vendor_id) and data.get("status") not in {"cancelled"}:
            return False
    return True


def _owner_capability_hook(transaction, owner_id, role):
    if role == "service":
        prof_snap = doc(COLL_PROFILES, owner_id).get(transaction=transaction)
        prof = prof_snap.to_dict() or {} if prof_snap.exists else {}
        if prof_snap.exists and prof.get("is_active") is False:
            raise PromotionError("Service provider profile is inactive", 409)
        return lambda: None
    return subscriptions.catalog_change_plan(transaction, owner_id, capability="promotions", lookup=doc)


@promotions_bp.post("/promotions/evaluate")
@promotions_bp.post("/campaigns/evaluate")
def evaluate_cart_promotions():
    """Authoritative server-side cart/service promotion & promo-code evaluation (read-only)."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise PromotionError("Request body must be a JSON object")
    raw_items = payload.get("items") or []
    service_id_req = payload.get("service_id")
    requested_code = _promo_code(payload.get("promo_code"))
    requested_promo_id = payload.get("promotion_id")
    if requested_promo_id not in (None, ""):
        _id(requested_promo_id, "promotion_id")
    else:
        requested_promo_id = None

    lines = []
    line_quantities = {}
    vendor_ids = set()
    subtotal_paise = 0

    if service_id_req not in (None, ""):
        sid = _id(service_id_req, "service_id")
        svc_snap = doc(COLL_SERVICES, sid).get()
        if not svc_snap.exists:
            raise PromotionError("Service not found", 404)
        svc = svc_snap.to_dict() or {}
        pid = svc.get("provider_id")
        if not pid or svc.get("is_deleted") or svc.get("is_active") is False:
            raise PromotionError("Service is unavailable", 409)
        vendor_ids.add(pid)
        duration_raw = payload.get("duration", 60)
        if isinstance(duration_raw, bool) or not isinstance(duration_raw, int) or duration_raw < 15:
            duration_raw = 60
        from routes.bookings import _calculate_service_cost
        try:
            gross_rupees = _calculate_service_cost(svc, duration_raw)
        except ValueError as err:
            raise PromotionError(str(err), 422) from None
        gross = _money_paise(gross_rupees, allow_zero=True)
        subtotal_paise = gross
        lines.append((sid, gross))
    else:
        if not isinstance(raw_items, list) or not raw_items:
            raise PromotionError("At least one cart item or service_id is required")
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
            line_quantities[item_id] = line_quantities.get(item_id, 0) + qty

    if len(vendor_ids) != 1:
        raise PromotionError("Evaluate offers for one business at a time", 422)
    vendor_id = next(iter(vendor_ids))

    now = datetime.now(timezone.utc)
    customer_id = _optional_authenticated_customer_id()
    redemptions_map = _customer_redemptions_for_vendor(customer_id, vendor_id)
    is_new_biz = _is_new_customer_for_business(customer_id, vendor_id, is_platform=False)
    is_new_platform = _is_new_customer_for_business(customer_id, vendor_id, is_platform=True)
    biz_snaps = list(col(PROMOTIONS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream())
    plat_snaps = list(col(PROMOTIONS).where(filter=FieldFilter("target_type", "==", "platform")).stream())
    snaps_by_id = {s.id: s for s in biz_snaps}
    for ps in plat_snaps:
        snaps_by_id.setdefault(ps.id, ps)
    snaps = list(snaps_by_id.values())

    available_offers = []
    applied_offer = None
    code_error = None
    matched_code_snap = None
    matched_id_snap = None
    offer_by_uid = {}

    for snap in snaps:
        promo = snap.to_dict() or {}
        customer_used = redemptions_map.get(snap.id, 0)
        is_plat = promo.get("target_type") == "platform" or promo.get("owner_role") == "admin"
        ok, disc_paise, reason, normalized, _ = evaluate_promotion(
            snap.id,
            promo,
            vendor_id,
            lines,
            now=now,
            customer_redemptions=customer_used,
            is_new_customer=is_new_platform if is_plat else is_new_biz,
            line_quantities=line_quantities,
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
            "bundle_quantity": promo.get("bundle_quantity"),
            "bundle_price": promo.get("bundle_price"),
            "max_bundles_per_order": promo.get("max_bundles_per_order"),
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
@promotions_bp.post("/campaigns")
@require_role("vendor", "service")
def create_promotion():
    account = _account("vendor", "service")
    allowed = CAMPAIGN_CONTENT_FIELDS if request.path.startswith("/campaigns") else CONTENT_FIELDS
    content = _content(_payload(allowed), g.user_id, account)
    _ensure_unique_promo_code(g.user_id, content.get("promo_code"))
    ref = col(PROMOTIONS).document()
    timestamp = now_iso()
    is_draft = bool(content.get("is_draft"))
    initial_status = "draft" if is_draft else "pending"
    role = account.get("role") or "vendor"
    @firestore.transactional
    def create(transaction):
        apply_capability = lambda: None
        if not is_draft:
            apply_capability = _owner_capability_hook(transaction, g.user_id, role)
        transaction.set(ref, {
            **content,
            "vendor_id": g.user_id,
            "status": initial_status,
            "is_paused": False,
            "disabled_by_admin": False,
            "revision": 1,
            "price_paise": 0,
            "used_count": 0,
            "total_used_count": 0,
            "moderation_reason": None,
            "moderated_at": None,
            "moderated_by": None,
            "approved_revision": None,
            "analytics": {
                "impressions": 0,
                "clicks": 0,
                "code_copies": 0,
                "applications": 0,
                "redemptions": 0,
                "total_discount_paise": 0,
            },
            "created_at": timestamp,
            "updated_at": timestamp,
        })
        apply_capability()
        if not is_draft and request.path.startswith("/campaigns"):
            ws = "vendor" if role == "vendor" else "customer"
            submitted_evt = notification_data(
                g.user_id,
                "campaign_submitted",
                "Campaign Submitted",
                f"Your campaign '{content['title']}' has been submitted for Admin review.",
                ref.id,
                workspace_type=ws,
            )
            transaction.set(doc(NOTIFICATIONS, f"campaign_submitted_{ref.id}_1"), submitted_evt)
    create(db().transaction())
    return jsonify(to_dict(ref.get())), 201


@promotions_bp.put("/promotions/<promotion_id>")
@promotions_bp.put("/campaigns/<promotion_id>")
@require_role("vendor", "service")
def update_promotion(promotion_id):
    account = _account("vendor", "service")
    allowed = CAMPAIGN_CONTENT_FIELDS if request.path.startswith("/campaigns") else CONTENT_FIELDS
    payload = _payload(allowed)
    if not payload:
        raise PromotionError("At least one content field is required")
    ref = _reference(promotion_id)
    role = account.get("role") or "vendor"

    @firestore.transactional
    def update(transaction):
        data = _owner(ref.get(transaction=transaction))
        merged = {key: data.get(key) for key in CONTENT_FIELDS}
        merged.update(payload)
        if payload.get("target_type") in {"shop", "provider"}:
            merged["product_id"] = payload.get("product_id")
            merged["service_id"] = payload.get("service_id")
        content = _content(merged, g.user_id, account)
        _ensure_unique_promo_code(g.user_id, content.get("promo_code"), exclude_id=promotion_id)
        is_draft = bool(content.get("is_draft"))
        apply_capability = lambda: None
        if not is_draft:
            apply_capability = _owner_capability_hook(transaction, g.user_id, role)
        new_rev = data.get("revision", 0) + 1
        transaction.update(ref, {
            **content,
            "status": "draft" if is_draft else "pending",
            "revision": new_rev,
            "moderation_reason": None,
            "moderated_at": None,
            "moderated_by": None,
            "approved_revision": None,
            "updated_at": now_iso(),
        })
        apply_capability()

    update(db().transaction())
    return jsonify(to_dict(ref.get()))


@promotions_bp.post("/promotions/<promotion_id>/submit")
@promotions_bp.post("/campaigns/<promotion_id>/submit")
@require_role("vendor", "service")
def submit_promotion(promotion_id):
    account = _account("vendor", "service")
    ref = _reference(promotion_id)
    role = account.get("role") or "vendor"

    @firestore.transactional
    def submit_tx(transaction):
        data = _owner(ref.get(transaction=transaction))
        if data.get("status") not in {"draft", "rejected"}:
            raise PromotionError("Only draft or rejected campaigns can be submitted", 409)
        apply_capability = _owner_capability_hook(transaction, g.user_id, role)
        new_rev = int(data.get("revision") or 1) + (1 if data.get("status") == "rejected" else 0)
        transaction.update(ref, {
            "is_draft": False,
            "status": "pending",
            "revision": new_rev,
            "moderation_reason": None,
            "moderated_at": None,
            "moderated_by": None,
            "approved_revision": None,
            "updated_at": now_iso(),
        })
        apply_capability()
        ws = "vendor" if role == "vendor" else "customer"
        evt = notification_data(
            g.user_id,
            "campaign_submitted",
            "Campaign Submitted",
            f"Your campaign '{data.get('title') or promotion_id}' was submitted for Admin review.",
            promotion_id,
            workspace_type=ws,
        )
        transaction.set(doc(NOTIFICATIONS, f"campaign_submitted_{promotion_id}_{new_rev}"), evt)
        return evt

    evt = submit_tx(db().transaction())
    deliver_push(evt, lookup=doc)
    return jsonify(to_dict(ref.get()))


@promotions_bp.patch("/promotions/<promotion_id>/pause")
@promotions_bp.patch("/campaigns/<promotion_id>/pause")
@require_role("vendor", "service")
def pause_promotion(promotion_id):
    account = _account("vendor", "service")
    payload = _payload({"is_paused"})
    if not isinstance(payload.get("is_paused"), bool):
        raise PromotionError("is_paused must be true or false")
    ref = _reference(promotion_id)
    role = account.get("role") or "vendor"

    @firestore.transactional
    def pause(transaction):
        _owner(ref.get(transaction=transaction))
        apply_capability = _owner_capability_hook(transaction, g.user_id, role) if not payload["is_paused"] else (lambda: None)
        transaction.update(ref, {"is_paused": payload["is_paused"], "updated_at": now_iso()})
        apply_capability()

    pause(db().transaction())
    return jsonify(to_dict(ref.get()))


@promotions_bp.get("/promotions/admin")
@promotions_bp.get("/admin/campaigns")
@require_role("admin", "super_admin")
def moderation_queue():
    _account("admin", "super_admin")
    is_campaigns = request.path.startswith("/admin/campaigns")
    status = request.args.get("status", "all" if is_campaigns else "pending")
    allowed_statuses = (
        {"pending", "approved", "rejected", "all", "active", "scheduled", "paused", "expired", "disabled"}
        if is_campaigns
        else {"pending", "approved", "rejected"}
    )
    if status not in allowed_statuses:
        raise PromotionError("status must be pending, approved, or rejected")
    if status in {"pending", "approved", "rejected"}:
        query = col(PROMOTIONS).where(filter=FieldFilter("status", "==", status))
        items = [to_dict(snapshot) for snapshot in query.stream()]
    else:
        now = datetime.now(timezone.utc)
        all_items = [to_dict(snapshot) for snapshot in col(PROMOTIONS).stream()
                     if (snapshot.to_dict() or {}).get("status") != "draft"]
        if status == "all":
            items = all_items
        elif status == "disabled":
            items = [i for i in all_items if i.get("disabled_by_admin") is True]
        elif status == "paused":
            items = [i for i in all_items if i.get("status") == "approved" and i.get("is_paused") is True and not i.get("disabled_by_admin")]
        else:
            items = []
            for item in all_items:
                if item.get("status") != "approved" or item.get("disabled_by_admin"):
                    continue
                try:
                    s_dt = _date(item.get("starts_at"), "starts_at")
                    e_dt = _date(item.get("ends_at"), "ends_at")
                except PromotionError:
                    continue
                if status == "scheduled" and now < s_dt:
                    items.append(item)
                elif status == "expired" and now >= e_dt:
                    items.append(item)
                elif status == "active" and not item.get("is_paused") and s_dt <= now < e_dt:
                    items.append(item)
    items.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    return jsonify(items)


def _eligible_customer_ids_for_promotion(vendor_id, city_id, *, target_type=None):
    customer_ids = set()
    if target_type == "platform" or vendor_id == "platform":
        q = col(USERS).where(filter=FieldFilter("role", "==", "customer"))
        if city_id and city_id not in {"default", "all"}:
            q = q.where(filter=FieldFilter("city_id", "==", city_id))
        for snap in q.stream():
            customer_ids.add(snap.id)
    else:
        for snap in col(CUSTOMER_ORDERS).where(filter=FieldFilter("vendor_id", "==", vendor_id)).stream():
            cid = (snap.to_dict() or {}).get("customer_id")
            if cid:
                customer_ids.add(cid)
        for snap in col(COLL_BOOKINGS).where(filter=FieldFilter("provider_id", "==", vendor_id)).stream():
            cid = (snap.to_dict() or {}).get("requester_id")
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
        if city_id and city_id not in {"default", "all"}:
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
        starts_dt = _date(data.get("starts_at"), "starts_at")
        ends_dt = _date(data.get("ends_at"), "ends_at")
        if data.get("is_paused") or data.get("disabled_by_admin") or starts_dt > now or ends_dt <= now:
            return []
    except PromotionError:
        return []
    vendor_id = data.get("vendor_id")
    city_id = data.get("city_id")
    v_snap = doc(USERS, vendor_id).get() if vendor_id else None
    v_data = v_snap.to_dict() or {} if v_snap and v_snap.exists else {}
    shop_name = v_data.get("shop_name") or v_data.get("full_name") or data.get("target_name") or "LocalShop"

    disc_type = data.get("discount_type")
    disc_val = float(data.get("discount_value") or 0)
    promo_code = data.get("promo_code")
    min_order = float(data.get("minimum_order_amount") or 0)
    if disc_type == "none" and not data.get("_explicit_campaign_ad_notify"):
        # Legacy /promotions ad-only (discount_type='none') without explicit campaign type skips bulk customer push
        if "campaign_type" not in data or request.path.startswith("/promotions"):
            return []
    if disc_type == "none":
        title = f"Featured at {shop_name}: {data.get('title') or 'New Campaign'}"
        body = data.get("body") or f"Check out what's new at {shop_name}."
    else:
        disc_label = f"{disc_val:g}% OFF" if disc_type == "percentage" else f"₹{disc_val:g} OFF"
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
    for cid in _eligible_customer_ids_for_promotion(vendor_id, city_id, target_type=data.get("target_type")):
        notif_id = f"cust_promo_{promotion_id}_{revision}_{cid}"
        notif_ref = doc(NOTIFICATIONS, notif_id)
        if notif_ref.get().exists:
            continue
        event = {
            **notification_data(cid, "promotion_offer", title, body, promotion_id),
            "vendor_id": vendor_id,
            "shop_name": shop_name,
            "promotion_id": promotion_id,
            "campaign_id": promotion_id,
            "target_type": data.get("target_type") or "shop",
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
@promotions_bp.post("/admin/campaigns/<promotion_id>/moderation")
@require_role("admin", "super_admin")
def moderate_promotion(promotion_id):
    actor_account = _account("admin", "super_admin")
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
                raise PromotionError("The promoted business or item is unavailable", 409)
        owner_role = data.get("owner_role") or ("service" if data.get("target_type") in {"provider", "service"} else "vendor")
        apply_capability = _owner_capability_hook(transaction, data["vendor_id"], owner_role) if decision == "approved" else (lambda: None)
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
                summary=f"Campaign {decision}: {data.get('title') or promotion_id}",
                reason=reason or None,
                before={"status": data.get("status"), "revision": revision},
                after={"status": decision, "revision": revision},
            ),
        )
        ws = "vendor" if owner_role == "vendor" else "customer"
        event = notification_data(
            data["vendor_id"],
            "promotion_review",
            "Campaign " + decision,
            reason or "Your campaign is approved and published.",
            promotion_id,
            workspace_type=ws,
        )
        transaction.set(doc(NOTIFICATIONS, f"promotion_{promotion_id}_{revision}_{decision}"), event)
        return event, data

    event, promo_data = moderate(db().transaction())
    deliver_push(event, lookup=doc)
    if decision == "approved":
        for cust_event in _notify_customers_for_promotion(promotion_id, promo_data, revision):
            deliver_push(cust_event, lookup=doc)
    return jsonify(to_dict(ref.get()))


@promotions_bp.post("/promotions/<promotion_id>/admin-pause")
@promotions_bp.post("/admin/campaigns/<promotion_id>/pause")
@require_role("admin", "super_admin")
def admin_pause_campaign(promotion_id):
    actor_account = _account("admin", "super_admin")
    payload = _payload({"is_paused", "reason"})
    if not isinstance(payload.get("is_paused"), bool):
        raise PromotionError("is_paused must be true or false")
    paused = payload["is_paused"]
    reason = _text(payload.get("reason"), "reason", 500)
    ref = _reference(promotion_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def tx(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise PromotionError("Campaign not found", 404)
        data = snap.to_dict() or {}
        if data.get("disabled_by_admin"):
            raise PromotionError("Disabled campaigns cannot be paused or resumed", 409)
        ts = now_iso()
        transaction.update(ref, {"is_paused": paused, "updated_at": ts})
        action = "campaign_paused" if paused else "campaign_resumed"
        transaction.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                actor_account.get("email") or "",
                action,
                promotion_id,
                "promotion",
                actor_role=actor_account.get("role") or "admin",
                actor_name=actor_account.get("full_name") or actor_account.get("email") or g.user_id,
                target_name=data.get("title") or promotion_id,
                summary=f"Campaign {'paused' if paused else 'resumed'} by admin",
                reason=reason or None,
                before={"is_paused": bool(data.get("is_paused"))},
                after={"is_paused": paused},
            ),
        )
        owner_role = data.get("owner_role") or "vendor"
        ws = "vendor" if owner_role == "vendor" else "customer"
        evt = notification_data(
            data["vendor_id"],
            action,
            "Campaign Paused" if paused else "Campaign Resumed",
            reason or (f"Your campaign '{data.get('title')}' was paused by Admin." if paused else f"Your campaign '{data.get('title')}' was resumed by Admin."),
            promotion_id,
            workspace_type=ws,
        )
        transaction.set(doc(NOTIFICATIONS, f"{action}_{promotion_id}_{ts}"), evt)
        return evt

    evt = tx(db().transaction())
    deliver_push(evt, lookup=doc)
    return jsonify(to_dict(ref.get()))


@promotions_bp.post("/promotions/<promotion_id>/admin-disable")
@promotions_bp.post("/admin/campaigns/<promotion_id>/disable")
@require_role("admin", "super_admin")
def admin_disable_campaign(promotion_id):
    actor_account = _account("admin", "super_admin")
    payload = _payload({"reason"})
    reason = _text(payload.get("reason"), "reason", 500)
    ref = _reference(promotion_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def tx(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise PromotionError("Campaign not found", 404)
        data = snap.to_dict() or {}
        ts = now_iso()
        transaction.update(ref, {
            "disabled_by_admin": True,
            "is_paused": True,
            "moderation_reason": reason or data.get("moderation_reason"),
            "updated_at": ts,
        })
        transaction.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                actor_account.get("email") or "",
                "campaign_disabled",
                promotion_id,
                "promotion",
                actor_role=actor_account.get("role") or "admin",
                actor_name=actor_account.get("full_name") or actor_account.get("email") or g.user_id,
                target_name=data.get("title") or promotion_id,
                summary="Campaign disabled by admin",
                reason=reason or None,
                before={"disabled_by_admin": bool(data.get("disabled_by_admin")), "is_paused": bool(data.get("is_paused"))},
                after={"disabled_by_admin": True, "is_paused": True},
            ),
        )
        owner_role = data.get("owner_role") or "vendor"
        ws = "vendor" if owner_role == "vendor" else "customer"
        evt = notification_data(
            data["vendor_id"],
            "campaign_disabled",
            "Campaign Disabled",
            reason or f"Your campaign '{data.get('title')}' was disabled by Admin.",
            promotion_id,
            workspace_type=ws,
        )
        transaction.set(doc(NOTIFICATIONS, f"campaign_disabled_{promotion_id}_{ts}"), evt)
        return evt

    evt = tx(db().transaction())
    deliver_push(evt, lookup=doc)
    return jsonify(to_dict(ref.get()))


@promotions_bp.post("/admin/campaigns")
@require_role("admin", "super_admin")
def admin_create_campaign():
    account = _account("admin", "super_admin")
    payload = _payload(CAMPAIGN_CONTENT_FIELDS)
    if not payload.get("target_type"):
        payload["target_type"] = "platform"
    content = _content(payload, "platform", account)
    _ensure_unique_promo_code("platform", content.get("promo_code"))
    ref = col(PROMOTIONS).document()
    audit_ref = col(AUDIT_LOGS).document()
    ts = now_iso()
    is_draft = bool(content.get("is_draft"))
    status_val = "draft" if is_draft else "approved"

    @firestore.transactional
    def tx(transaction):
        doc_payload = {
            **content,
            "vendor_id": "platform",
            "owner_role": "admin",
            "created_by_admin": g.user_id,
            "status": status_val,
            "is_paused": False,
            "disabled_by_admin": False,
            "revision": 1,
            "approved_revision": None if is_draft else 1,
            "price_paise": 0,
            "used_count": 0,
            "total_used_count": 0,
            "moderation_reason": None,
            "moderated_at": None if is_draft else ts,
            "moderated_by": None if is_draft else g.user_id,
            "analytics": {
                "impressions": 0,
                "clicks": 0,
                "code_copies": 0,
                "applications": 0,
                "redemptions": 0,
                "total_discount_paise": 0,
                "revenue_impact_paise": 0,
            },
            "created_at": ts,
            "updated_at": ts,
        }
        transaction.set(ref, doc_payload)
        transaction.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                account.get("email") or "",
                "admin_campaign_created",
                ref.id,
                "promotion",
                actor_role=account.get("role") or "admin",
                actor_name=account.get("full_name") or account.get("email") or g.user_id,
                target_name=content["title"],
                summary=f"Admin created {'draft ' if is_draft else ''}campaign '{content['title']}'",
                after={"status": status_val, "target_type": content["target_type"], "funding_source": content.get("funding_source")},
            ),
        )
        return doc_payload

    created = tx(db().transaction())
    if not is_draft:
        _notify_customers_for_promotion(ref.id, {**created, "_explicit_campaign_ad_notify": True}, 1)
    return jsonify(to_dict(ref.get())), 201


@promotions_bp.put("/admin/campaigns/<promotion_id>")
@require_role("admin", "super_admin")
def admin_update_campaign(promotion_id):
    account = _account("admin", "super_admin")
    payload = _payload(CAMPAIGN_CONTENT_FIELDS)
    if not payload:
        raise PromotionError("At least one campaign field is required")
    ref = _reference(promotion_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def tx(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise PromotionError("Campaign not found", 404)
        data = snap.to_dict() or {}
        if data.get("owner_role") != "admin" and data.get("vendor_id") != "platform":
            raise PromotionError("Only platform campaigns can be edited via admin campaign editor", 403)
        merged = {key: data.get(key) for key in CAMPAIGN_CONTENT_FIELDS}
        merged.update(payload)
        content = _content(merged, "platform", account)
        _ensure_unique_promo_code("platform", content.get("promo_code"), exclude_id=promotion_id)
        is_draft = bool(content.get("is_draft"))
        new_rev = int(data.get("revision") or 0) + 1
        status_val = "draft" if is_draft else "approved"
        ts = now_iso()
        transaction.update(ref, {
            **content,
            "status": status_val,
            "revision": new_rev,
            "approved_revision": None if is_draft else new_rev,
            "moderated_at": None if is_draft else ts,
            "moderated_by": None if is_draft else g.user_id,
            "updated_at": ts,
        })
        transaction.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                account.get("email") or "",
                "admin_campaign_updated",
                promotion_id,
                "promotion",
                actor_role=account.get("role") or "admin",
                actor_name=account.get("full_name") or account.get("email") or g.user_id,
                target_name=content["title"],
                summary=f"Admin updated campaign '{content['title']}'",
            ),
        )

    tx(db().transaction())
    return jsonify(to_dict(ref.get()))


@promotions_bp.post("/campaigns/<campaign_id>/track")
def track_campaign_event(campaign_id):
    _id(campaign_id, "campaign_id")
    payload = _payload({"event_type", "session_key"})
    event_type = payload.get("event_type")
    if event_type not in {"impression", "click", "code_copy", "application"}:
        raise PromotionError("event_type must be impression, click, code_copy, or application")
    metric_field = {
        "impression": "impressions",
        "click": "clicks",
        "code_copy": "code_copies",
        "application": "applications",
    }[event_type]
    customer_id = _optional_authenticated_customer_id()
    raw_session = _text(payload.get("session_key"), "session_key", 64)
    actor_key = customer_id or raw_session or "anonymous"
    day_bucket = datetime.now(timezone.utc).strftime("%Y%m%d")
    dedup_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{campaign_id}_{event_type}_{actor_key}_{day_bucket}")[:128]
    ref = _reference(campaign_id)
    dedup_ref = doc(CAMPAIGN_ANALYTICS_EVENTS, dedup_id)

    @firestore.transactional
    def tx(transaction):
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise PromotionError("Campaign not found", 404)
        evt_snap = dedup_ref.get(transaction=transaction)
        if evt_snap.exists:
            return False, (snap.to_dict() or {}).get("analytics") or {}
        data = snap.to_dict() or {}
        analytics = dict(data.get("analytics") or {})
        analytics[metric_field] = int(analytics.get(metric_field) or 0) + 1
        transaction.set(dedup_ref, {
            "campaign_id": campaign_id,
            "event_type": event_type,
            "actor_key": actor_key,
            "day_bucket": day_bucket,
            "created_at": now_iso(),
        })
        transaction.update(ref, {"analytics": analytics})
        return True, analytics

    recorded, analytics = tx(db().transaction())
    return jsonify({"recorded": recorded, "analytics": analytics})


def _build_campaign_analytics_payload(campaign_id, data):
    analytics = dict(data.get("analytics") or {})
    impressions = int(analytics.get("impressions") or 0)
    clicks = int(analytics.get("clicks") or 0)
    code_copies = int(analytics.get("code_copies") or 0)
    applications = int(analytics.get("applications") or 0)
    redemptions = int(analytics.get("redemptions") or data.get("total_used_count") or data.get("used_count") or 0)
    total_discount_paise = int(analytics.get("total_discount_paise") or 0)
    revenue_impact_paise = int(analytics.get("revenue_impact_paise") or 0)
    ctr = round((clicks / impressions), 4) if impressions > 0 else 0.0
    ctr_percent = round((clicks / impressions) * 100, 2) if impressions > 0 else None
    conversion_rate = round((redemptions / clicks) * 100, 2) if clicks > 0 else None
    return {
        "campaign_id": campaign_id,
        "title": data.get("title") or "",
        "starts_at": data.get("starts_at"),
        "ends_at": data.get("ends_at"),
        "impressions": impressions,
        "clicks": clicks,
        "ctr": ctr,
        "ctr_percent": ctr_percent,
        "code_copies": code_copies,
        "applications": applications,
        "redemptions": redemptions,
        "total_discount": round(total_discount_paise / 100, 2),
        "total_discount_granted": round(total_discount_paise / 100, 2),
        "revenue_impact": round(revenue_impact_paise / 100, 2),
        "conversion_rate_percent": conversion_rate,
    }


@promotions_bp.get("/campaigns/<campaign_id>/analytics")
@require_role("vendor", "service", "admin", "super_admin")
def get_campaign_analytics(campaign_id):
    account = _account("vendor", "service", "admin", "super_admin")
    snap = _reference(campaign_id).get()
    if not snap.exists:
        raise PromotionError("Campaign not found", 404)
    data = snap.to_dict() or {}
    role = account.get("role")
    if role in {"vendor", "service"} and data.get("vendor_id") != g.user_id:
        raise PromotionError("Forbidden: not your campaign", 403)
    return jsonify(_build_campaign_analytics_payload(campaign_id, data))


@promotions_bp.get("/admin/campaigns/analytics")
@require_role("admin", "super_admin")
def admin_campaigns_analytics():
    _account("admin", "super_admin")
    now = datetime.now(timezone.utc)
    all_docs = [to_dict(s) for s in col(PROMOTIONS).stream() if (s.to_dict() or {}).get("status") != "draft"]
    pending = sum(1 for d in all_docs if d.get("status") == "pending")
    rejected = sum(1 for d in all_docs if d.get("status") == "rejected")
    active = 0
    scheduled = 0
    paused = 0
    expired = 0
    disabled = 0
    total_redemptions = 0
    total_impressions = 0
    total_clicks = 0
    total_discount_granted = 0.0
    total_revenue_impact = 0.0
    campaigns = []
    for d in all_docs:
        payload = _build_campaign_analytics_payload(d["uid"], d)
        total_redemptions += payload["redemptions"]
        total_impressions += payload["impressions"]
        total_clicks += payload["clicks"]
        total_discount_granted += payload["total_discount"]
        total_revenue_impact += payload["revenue_impact"]
        if d.get("disabled_by_admin"):
            disabled += 1
        elif d.get("status") == "approved":
            if d.get("is_paused"):
                paused += 1
            else:
                try:
                    s_dt = _date(d.get("starts_at"), "starts_at")
                    e_dt = _date(d.get("ends_at"), "ends_at")
                    if now < s_dt:
                        scheduled += 1
                    elif now >= e_dt:
                        expired += 1
                    else:
                        active += 1
                except PromotionError:
                    pass
        campaigns.append(payload)
    overview = {
        "total_campaigns": len(all_docs),
        "pending_approval": pending,
        "pending_campaigns": pending,
        "active_campaigns": active,
        "scheduled_campaigns": scheduled,
        "paused_campaigns": paused,
        "expired_campaigns": expired,
        "rejected_campaigns": rejected,
        "disabled_campaigns": disabled,
        "impressions": total_impressions,
        "clicks": total_clicks,
        "redemptions": total_redemptions,
        "total_redemptions": total_redemptions,
        "total_discount": round(total_discount_granted, 2),
        "revenue_impact": round(total_revenue_impact, 2),
    }
    return jsonify({
        **overview,
        "overview": overview,
        "campaigns": campaigns,
    })
