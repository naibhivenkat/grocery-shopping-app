"""Inventory aggregation and private budget suggestions, without an external LLM."""

from collections import Counter, defaultdict
import math
from routes.measurement import metadata, explicit
from routes.khata import KhataError
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_auth
from db import AI_SUMMARIES, SHOP_ITEMS, USERS, col, doc, now_iso, to_dict
from routes.provider_profiles import ValidationError, validation_response, valid_id, json_object, text, finite_number

ai_bp = Blueprint("ai", __name__)
ai_bp.register_error_handler(ValidationError, validation_response)
PUBLIC_SUMMARY_FIELDS = {"uid", "city_id", "area", "summary", "top_categories", "total_shops", "avg_rating", "generated_at"}


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def _available_items(city_id, *, shop_id=None, latitude=None, longitude=None, radius_km=25.0):
    query = col(SHOP_ITEMS)
    if shop_id:
        query = query.where(filter=FieldFilter("vendor_id", "==", shop_id))
    elif city_id:
        query = query.where(filter=FieldFilter("city_id", "==", city_id))
    vendors = {}
    vendor_coords = {}
    for snapshot in query.stream():
        item = {**(snapshot.to_dict() or {}), "uid": snapshot.id}
        if item.get("is_available") is False or item.get("disabled_by_admin"):
            continue
        try:
            metadata(item)
            item["price"] = finite_number(item.get("price"), "price", 0.01)
            if item.get("stock_quantity") is not None:
                stock = finite_number(item["stock_quantity"], "stock_quantity", 1)
                if not stock.is_integer() or stock < metadata(item)["pricing_quantity"]:
                    continue
            vendor_id = valid_id(item.get("vendor_id"), "vendor_id")
            if vendor_id not in vendors:
                user = doc(USERS, vendor_id).get()
                vendor = user.to_dict() or {} if user.exists else {}
                vendors[vendor_id] = user.exists and vendor.get("role") == "vendor" and not vendor.get("is_suspended")
                v_lat = vendor.get("latitude")
                v_lon = vendor.get("longitude")
                if isinstance(v_lat, (int, float)) and isinstance(v_lon, (int, float)):
                    vendor_coords[vendor_id] = (float(v_lat), float(v_lon))
            if not vendors[vendor_id]:
                continue
            if latitude is not None and longitude is not None and not shop_id:
                coords = vendor_coords.get(vendor_id)
                if coords is not None:
                    dist = _haversine_km(latitude, longitude, coords[0], coords[1])
                    if dist > radius_km:
                        continue
                    item["distance_km"] = round(dist, 2)
            item["category"] = text(item.get("category"), "category", 100)
            for field in ("name", "vendor_name", "area", "shop_area", "city_name"):
                item[field] = text(item.get(field), field, 200)
        except (ValidationError, KhataError):
            continue
        yield item


@ai_bp.get("/ai/summary")
def area_summaries():
    city_id = request.args.get("city_id") or ""
    if city_id:
        valid_id(city_id, "city_id")
    query = col(AI_SUMMARIES)
    if city_id:
        query = query.where(filter=FieldFilter("city_id", "==", city_id))
    cached = []
    for snapshot in query.stream():
        data = to_dict(snapshot)
        # AI_SUMMARIES also contains private per-user budget documents.
        if "user_id" in data or "suggested_items" in data or snapshot.id.startswith("budget__") or not isinstance(data.get("area"), str):
            continue
        public = {key: data.get(key) for key in PUBLIC_SUMMARY_FIELDS}
        try:
            public["avg_rating"] = finite_number(data.get("avg_rating") or 0, "avg_rating", 0, 5)
        except ValidationError:
            public["avg_rating"] = 0
        cached.append(public)
    if cached:
        return jsonify(cached)
    areas = defaultdict(list)
    for item in _available_items(city_id):
        areas[item.get("area") or item.get("shop_area") or item.get("city_name") or "General"].append(item)
    summaries = []
    for area, items in areas.items():
        categories = Counter(item["category"] or "Other" for item in items).most_common(5)
        ratings = []
        for item in items:
            try:
                rating = finite_number(item.get("average_rating") or 0, "rating", 0, 5)
                if rating:
                    ratings.append(rating)
            except ValidationError:
                pass
        summaries.append({"uid": f"{city_id}__{area}", "city_id": city_id, "area": area,
            "summary": f"{len(items)} items across {len(categories)} categories.",
            "top_categories": [name for name, _ in categories],
            "total_shops": len({item["vendor_id"] for item in items}),
            "avg_rating": sum(ratings) / len(ratings) if ratings else 0,
            "generated_at": now_iso()})
    return jsonify(summaries)


@ai_bp.post("/ai/budget-plan")
@require_auth
def budget_plan():
    payload = json_object({"budget", "city_id", "shop_id", "latitude", "longitude", "radius_km", "preferred_categories"})
    budget = finite_number(payload.get("budget"), "budget", 0.01)
    budget_paise = int((Decimal(str(budget)) * 100).quantize(Decimal("1"), rounding=ROUND_DOWN))
    city_id = payload.get("city_id")
    if city_id in (None, ""):
        city_id = ""
    else:
        valid_id(city_id, "city_id")
    shop_id = payload.get("shop_id")
    if shop_id in (None, ""):
        shop_id = None
    else:
        valid_id(shop_id, "shop_id")
    lat = payload.get("latitude")
    lon = payload.get("longitude")
    if lat is not None and lon is not None:
        lat = finite_number(lat, "latitude", -90, 90)
        lon = finite_number(lon, "longitude", -180, 180)
    else:
        lat = lon = None
    radius_km = finite_number(payload.get("radius_km", 25.0), "radius_km", 0.5, 200.0)
    preferred = payload.get("preferred_categories", [])
    if not isinstance(preferred, list) or len(preferred) > 30:
        raise ValidationError("preferred_categories must be a list of at most 30 names")
    preferred = {text(value, "category", 100, True) for value in preferred}
    items = sorted(
        _available_items(city_id, shop_id=shop_id, latitude=lat, longitude=lon, radius_km=radius_km),
        key=lambda item: (0 if item["category"] in preferred else 1, item["price"]),
    )
    if not items and lat is not None and lon is not None and not shop_id and not city_id:
        # If no vendors have coordinates within radius_km, do not invent items; return empty list cleanly.
        items = []
    suggested, total_paise = [], 0
    for item in items:
        price_paise = int((Decimal(str(item["price"])) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if total_paise + price_paise > budget_paise:
            continue
        suggested.append({"item_id": item["uid"], "vendor_id": item["vendor_id"],
            "item_name": item["name"], "shop_name": item["vendor_name"],
            "price": price_paise / 100, "category": item["category"],
            "stock_quantity": item.get("stock_quantity"),
            "is_available": item.get("is_available", True) is not False,
            **({**metadata(item), "quantity": metadata(item)["pricing_quantity"], "quantity_unit": metadata(item)["stock_unit"]} if explicit(item) else {})})
        total_paise += price_paise
        if len(suggested) >= 20:
            break
    location_mode = "shop" if shop_id else ("gps" if lat is not None and lon is not None else ("city" if city_id else "all"))
    ref = doc(AI_SUMMARIES, f"budget__{g.user_id}")
    body = {"user_id": g.user_id, "budget": budget_paise / 100, "city_id": city_id,
        "shop_id": shop_id, "location_mode": location_mode, "is_estimate": True,
        "suggested_items": suggested, "total_cost": total_paise / 100, "created_at": now_iso()}
    ref.set(body)
    return jsonify({**body, "uid": ref.id})
