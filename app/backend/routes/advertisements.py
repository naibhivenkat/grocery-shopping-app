"""Admin-managed global advertisements, separate from vendor promotions.

The authenticated feed returns one scheduled advertisement. Session display
frequency belongs to the client; no customer identifiers or impressions persist.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_role
from db import AUDIT_LOGS, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from notification_delivery import deliver_push, notification_data
from routes.khata import KhataError, _khata_error, _payload
from routes.promotions import PROMOTIONS, PromotionError, _date, _id, _image, _text

advertisements_bp = Blueprint('advertisements', __name__)
advertisements_bp.register_error_handler(KhataError, _khata_error)
advertisements_bp.register_error_handler(PromotionError, lambda error: (jsonify({'detail': error.detail}), error.status))
ADVERTISEMENTS = 'advertisements'
ADVERTISEMENT_EVENTS = 'advertisement_events'
ADVERTISEMENT_USER_STATE = 'advertisement_user_state'
ADVERTISEMENT_REACH = 'advertisement_reach'
ADVERTISEMENT_USAGE_LEDGER = 'advertisement_usage_ledger'
_IST = ZoneInfo('Asia/Kolkata')

FIELDS = {
    'title', 'body', 'image_url', 'starts_at', 'ends_at', 'is_active', 'priority',
    'target_audience', 'placement', 'hourly_cap', 'daily_cap', 'is_paused',
    'ad_type', 'cta_label', 'destination_type', 'destination_value',
    'vendor_id', 'shop_id', 'linked_promotion_id',
    'target_state', 'target_district', 'target_city', 'target_locality', 'target_pincode',
    'target_lat', 'target_lng', 'target_radius_km',
    'location_targeting_enabled', 'location_targeting_mode', 'presentation_format',
    'minute_cap', 'total_impression_cap', 'per_user_cap',
    'dismiss_cooldown_minutes', 'popup_countdown_seconds',
    'budget_total_paise', 'budget_daily_paise',
    'cost_per_impression_paise', 'cost_per_reach_paise', 'cost_per_click_paise',
    'negotiated_price_paise', 'distance_pricing_rules',
}
PUBLIC_FIELDS = {
    'uid', 'title', 'body', 'image_url', 'starts_at', 'ends_at', 'priority', 'revision',
    'target_audience', 'placement', 'hourly_cap', 'daily_cap', 'is_paused',
    'creator_role', 'creator_id', 'approval_status',
    'ad_type', 'cta_label', 'destination_type', 'destination_value',
    'vendor_id', 'shop_id', 'linked_promotion_id',
    'target_state', 'target_district', 'target_city', 'target_locality', 'target_pincode',
    'target_radius_km', 'location_targeting_enabled', 'location_targeting_mode', 'presentation_format', 'popup_countdown_seconds', 'dismiss_cooldown_minutes',
    'minute_cap', 'total_impression_cap', 'per_user_cap',
}
_AUDIENCES = {'customer', 'vendor', 'all'}
_PLACEMENTS = {'home_popup', 'home_banner', 'scrolling_banner', 'banner_carousel'}
_AD_TYPES = {'greeting', 'announcement', 'shop', 'product', 'area', 'festival', 'promotional'}
_TARGETING_MODES = {'none', 'pincode', 'district', 'state', 'radius'}
_PRESENTATION_FORMATS = {'standard', 'compact'}
_TEXT_ONLY_ALLOWED_TYPES = {'greeting'}
_DISTRICT_ALIASES = {
    'chickmagalur': 'chikkamagaluru',
    'chikmagalur': 'chikkamagaluru',
    'bangalore': 'bengaluru',
    'bangalore urban': 'bengaluru urban',
    'bangalore rural': 'bengaluru rural',
    'mysore': 'mysuru',
    'mangalore': 'mangaluru',
    'belgaum': 'belagavi',
    'bellary': 'ballari',
    'shimoga': 'shivamogga',
    'hubli': 'hubballi',
    'gulbarga': 'kalaburagi',
    'bijapur': 'vijayapura',
    'tumkur': 'tumakuru',
}


def _normalize_district(raw):
    val = (raw or '').strip().lower()
    if not val:
        return ''
    return _DISTRICT_ALIASES.get(val, val)


def _is_image_optional(placement, ad_type, presentation_format):
    return (
        placement == 'scrolling_banner'
        or presentation_format == 'compact'
        or ad_type in _TEXT_ONLY_ALLOWED_TYPES
    )
_DEST_TYPES = {'none', 'shop', 'product', 'promotion', 'route', 'external_url'}
_ALLOWED_ROUTES = {
    '/customer/home',
    '/customer/advertisements',
    '/customer/promotions',
    '/customer/catalog',
    '/customer/favorites',
    '/customer/cart',
    '/customer/orders',
    '/customer/khata',
    '/customer/services',
    '/customer/bookings',
    '/customer/profile',
    '/customer/settings',
    '/owner/home',
    '/owner/advertisements',
    '/owner/promotions',
    '/owner/orders',
    '/owner/manage-items',
    '/owner/add-item',
    '/owner/billing',
    '/owner/khata',
    '/owner/analytics',
    '/owner/subscription',
    '/owner/profile',
    '/owner/shop-location',
    '/owner/settings',
}
_BLOCKED_PAGE_PATTERNS = re.compile(
    r'(/search/|/tag/|/discover/|/explore/|\.html?(\?|$)|\.php(\?|$)|\.aspx(\?|$))', re.IGNORECASE
)


def _admin(tx):
    snapshot = doc(USERS, g.user_id).get(transaction=tx)
    account = snapshot.to_dict() or {}
    if not snapshot.exists or account.get('is_suspended') or account.get('role') not in {'admin', 'super_admin'}:
        raise KhataError('Current administrator permissions required', 403)


def _validate_ad_image_url(raw_url):
    image = _image(raw_url)
    if image is None:
        raise KhataError('An advertisement image is required')
    parsed = urlsplit(image)
    path = parsed.path or ''
    if _BLOCKED_PAGE_PATTERNS.search(path):
        raise KhataError('image_url must point directly to a JPEG, PNG, or WebP image file (not a web search or HTML page)')
    return image


def _opt_int(payload, field, minimum, maximum):
    val = payload.get(field)
    if val is None or val == '':
        return None
    if type(val) is not int or not minimum <= val <= maximum:
        raise KhataError(f'{field} must be an integer between {minimum} and {maximum}')
    return val


def _opt_float(payload, field, minimum, maximum):
    val = payload.get(field)
    if val is None or val == '':
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise KhataError(f'{field} must be a number between {minimum} and {maximum}')
    fval = float(val)
    if not math.isfinite(fval) or not minimum <= fval <= maximum:
        raise KhataError(f'{field} must be a finite number between {minimum} and {maximum}')
    return fval


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def _content(payload):
    starts = _date(payload.get('starts_at'), 'starts_at')
    ends = _date(payload.get('ends_at'), 'ends_at')
    if ends <= starts:
        raise KhataError('ends_at must be after starts_at')
    active = payload.get('is_active', False)
    priority = payload.get('priority', 0)
    if type(active) is not bool:
        raise KhataError('is_active must be true or false')
    if type(priority) is not int or not 0 <= priority <= 1000:
        raise KhataError('priority must be an integer from 0 to 1000')
    audience = (payload.get('target_audience') or 'customer').strip().lower()
    if audience not in _AUDIENCES:
        raise KhataError('target_audience must be customer, vendor, or all')
    placement = (payload.get('placement') or 'home_popup').strip().lower()
    if placement not in _PLACEMENTS:
        raise KhataError('placement must be home_popup, home_banner, scrolling_banner, or banner_carousel')
    ad_type = (payload.get('ad_type') or 'announcement').strip().lower()
    if ad_type not in _AD_TYPES:
        raise KhataError('Unsupported ad_type')
    presentation_format = (payload.get('presentation_format') or 'standard').strip().lower()
    if presentation_format not in _PRESENTATION_FORMATS:
        raise KhataError('presentation_format must be standard or compact')
    raw_image = payload.get('image_url')
    if raw_image and str(raw_image).strip():
        image = _validate_ad_image_url(raw_image)
    elif _is_image_optional(placement, ad_type, presentation_format):
        image = None
    else:
        raise KhataError('An advertisement image is required')
    dest_type = (payload.get('destination_type') or 'none').strip().lower()
    if dest_type not in _DEST_TYPES:
        raise KhataError('Unsupported destination_type')
    dest_value = _text(payload.get('destination_value'), 'destination_value', 2048) if payload.get('destination_value') else None
    if dest_type == 'external_url' and dest_value:
        _image(dest_value)
    elif dest_type == 'route' and dest_value:
        if dest_value not in _ALLOWED_ROUTES:
            raise KhataError('destination_value route is not permitted')
    elif dest_type in {'shop', 'product', 'promotion'} and dest_value:
        _id(dest_value, 'destination_value')

    cta_label = _text(payload.get('cta_label'), 'cta_label', 40) if payload.get('cta_label') else None
    vendor_id = _id(payload['vendor_id'], 'vendor_id') if payload.get('vendor_id') else None
    shop_id = _id(payload['shop_id'], 'shop_id') if payload.get('shop_id') else vendor_id
    linked_promotion_id = _id(payload['linked_promotion_id'], 'linked_promotion_id') if payload.get('linked_promotion_id') else None

    target_lat = _opt_float(payload, 'target_lat', -90.0, 90.0)
    target_lng = _opt_float(payload, 'target_lng', -180.0, 180.0)
    target_radius_km = _opt_float(payload, 'target_radius_km', 0.1, 200.0)
    location_targeting_enabled = payload.get('location_targeting_enabled')
    if location_targeting_enabled is not None and type(location_targeting_enabled) is not bool:
        raise KhataError('location_targeting_enabled must be true or false')
    raw_mode = payload.get('location_targeting_mode')
    location_targeting_mode = str(raw_mode).strip().lower() if raw_mode not in (None, '') else None
    if location_targeting_mode is not None and location_targeting_mode not in _TARGETING_MODES:
        raise KhataError('location_targeting_mode must be none, pincode, district, state, or radius')

    is_paused = payload.get('is_paused', False)
    if type(is_paused) is not bool:
        raise KhataError('is_paused must be true or false')
    countdown = payload.get('popup_countdown_seconds', 3)
    if type(countdown) is not int or not 0 <= countdown <= 15:
        raise KhataError('popup_countdown_seconds must be an integer between 0 and 15')

    rules_raw = payload.get('distance_pricing_rules')
    distance_pricing_rules = None
    if rules_raw is not None:
        if not isinstance(rules_raw, dict):
            raise KhataError('distance_pricing_rules must be an object')
        distance_pricing_rules = {}
        for k, v in rules_raw.items():
            if type(v) is not int or v < 0:
                raise KhataError('distance_pricing_rules values must be non-negative integer paise')
            distance_pricing_rules[str(k)] = v

    target_state = _text(payload.get('target_state'), 'target_state', 80) if payload.get('target_state') else None
    target_district = _text(payload.get('target_district'), 'target_district', 80) if payload.get('target_district') else None
    target_city = _text(payload.get('target_city'), 'target_city', 80) if payload.get('target_city') else None
    target_locality = _text(payload.get('target_locality'), 'target_locality', 120) if payload.get('target_locality') else None
    target_pincode = _text(payload.get('target_pincode'), 'target_pincode', 12) if payload.get('target_pincode') else None

    if location_targeting_enabled is False or location_targeting_mode == 'none':
        target_state = None
        target_district = None
        target_city = None
        target_locality = None
        target_pincode = None
        target_lat = None
        target_lng = None
        target_radius_km = None
    elif location_targeting_mode == 'pincode':
        if not target_pincode or not re.fullmatch(r'\d{6}', target_pincode.strip()):
            raise KhataError('target_pincode must be a valid 6-digit PIN code for pincode targeting')
        target_state = None
        target_district = None
        target_city = None
        target_locality = None
        target_lat = None
        target_lng = None
        target_radius_km = None
    elif location_targeting_mode == 'district':
        if not target_state or not target_district:
            raise KhataError('target_state and target_district are required for district targeting')
        target_city = None
        target_locality = None
        target_pincode = None
        target_lat = None
        target_lng = None
        target_radius_km = None
    elif location_targeting_mode == 'state':
        if not target_state:
            raise KhataError('target_state is required for state targeting')
        target_district = None
        target_city = None
        target_locality = None
        target_pincode = None
        target_lat = None
        target_lng = None
        target_radius_km = None
    elif location_targeting_mode == 'radius':
        if target_lat is None or target_lng is None or target_radius_km is None:
            raise KhataError('target_lat, target_lng, and target_radius_km are required for radius targeting')
        target_state = None
        target_district = None
        target_city = None
        target_locality = None
        target_pincode = None

    return {
        'title': _text(payload.get('title'), 'title', 100, required=True),
        'body': _text(payload.get('body'), 'body', 1000),
        'image_url': image,
        'starts_at': starts.isoformat(),
        'ends_at': ends.isoformat(),
        'is_active': active,
        'priority': priority,
        'target_audience': audience,
        'placement': placement,
        'ad_type': ad_type,
        'presentation_format': presentation_format,
        'cta_label': cta_label,
        'destination_type': dest_type,
        'destination_value': dest_value,
        'vendor_id': vendor_id,
        'shop_id': shop_id,
        'linked_promotion_id': linked_promotion_id,
        'target_state': target_state,
        'target_district': target_district,
        'target_city': target_city,
        'target_locality': target_locality,
        'target_pincode': target_pincode,
        'target_lat': target_lat,
        'target_lng': target_lng,
        'target_radius_km': target_radius_km,
        'location_targeting_enabled': location_targeting_enabled,
        'location_targeting_mode': location_targeting_mode,
        'minute_cap': _opt_int(payload, 'minute_cap', 1, 100),
        'hourly_cap': _opt_int(payload, 'hourly_cap', 1, 1000),
        'daily_cap': _opt_int(payload, 'daily_cap', 1, 10000),
        'total_impression_cap': _opt_int(payload, 'total_impression_cap', 1, 10_000_000),
        'per_user_cap': _opt_int(payload, 'per_user_cap', 1, 10000),
        'dismiss_cooldown_minutes': _opt_int(payload, 'dismiss_cooldown_minutes', 0, 43200) or 0,
        'popup_countdown_seconds': countdown,
        'budget_total_paise': _opt_int(payload, 'budget_total_paise', 0, 1_000_000_000),
        'budget_daily_paise': _opt_int(payload, 'budget_daily_paise', 0, 1_000_000_000),
        'cost_per_impression_paise': _opt_int(payload, 'cost_per_impression_paise', 0, 1_000_000) or 0,
        'cost_per_reach_paise': _opt_int(payload, 'cost_per_reach_paise', 0, 1_000_000) or 0,
        'cost_per_click_paise': _opt_int(payload, 'cost_per_click_paise', 0, 1_000_000) or 0,
        'negotiated_price_paise': _opt_int(payload, 'negotiated_price_paise', 0, 1_000_000_000),
        'distance_pricing_rules': distance_pricing_rules,
        'is_paused': is_paused,
    }


def _revision(payload):
    revision = payload.get('revision')
    if type(revision) is not int or revision < 1:
        raise KhataError('The reviewed advertisement revision is required')
    return revision


def _resolve_audience():
    ws = (request.args.get('workspace') or '').strip().lower()
    if ws in {'customer', 'vendor'}:
        return ws
    role = str(getattr(g, 'user_role', '') or '').strip().lower()
    return 'vendor' if role == 'vendor' else 'customer'


def _buckets(now):
    ist = now.astimezone(_IST)
    return ist.strftime('%Y-%m-%dT%H:%M'), ist.strftime('%Y-%m-%dT%H'), ist.strftime('%Y-%m-%d')


def _matches_location(ad_value, *, state=None, district=None, city=None, locality=None, pincode=None, lat=None, lng=None):
    if ad_value.get('location_targeting_enabled') is False:
        return True
    mode = (ad_value.get('location_targeting_mode') or '').strip().lower()
    if mode == 'none':
        return True
    if mode == 'pincode':
        required = (ad_value.get('target_pincode') or '').strip().lower()
        return bool(required and pincode and pincode.strip().lower() == required)
    if mode == 'district':
        req_dist = _normalize_district(ad_value.get('target_district'))
        if not req_dist or _normalize_district(district) != req_dist:
            return False
        req_state = (ad_value.get('target_state') or '').strip().lower()
        if req_state and (not state or state.strip().lower() != req_state):
            return False
        return True
    if mode == 'state':
        req_state = (ad_value.get('target_state') or '').strip().lower()
        return bool(req_state and state and state.strip().lower() == req_state)
    for key, given in (
        ('target_state', state),
        ('target_district', district),
        ('target_city', city),
        ('target_locality', locality),
        ('target_pincode', pincode),
    ):
        required = (ad_value.get(key) or '').strip().lower()
        if required:
            if key == 'target_district':
                if not given or _normalize_district(given) != _normalize_district(required):
                    return False
            elif not given or given.strip().lower() != required:
                return False
    radius = ad_value.get('target_radius_km')
    t_lat, t_lng = ad_value.get('target_lat'), ad_value.get('target_lng')
    if radius is not None and t_lat is not None and t_lng is not None:
        if lat is None or lng is None:
            return False
        if _haversine_km(t_lat, t_lng, lat, lng) > float(radius):
            return False
    return True


def _parse_req_location():
    def _q(name):
        return (request.args.get(name) or '').strip() or None
    lat = lng = None
    try:
        if request.args.get('lat') not in (None, ''):
            lat = float(request.args.get('lat'))
        if request.args.get('lng') not in (None, ''):
            lng = float(request.args.get('lng'))
    except ValueError:
        lat = lng = None
    return {
        'state': _q('state'),
        'district': _q('district'),
        'city': _q('city'),
        'locality': _q('locality'),
        'pincode': _q('pincode'),
        'lat': lat,
        'lng': lng,
    }


def _budget_available(raw, day_bucket, extra_paise=0):
    total_budget = raw.get('budget_total_paise')
    spent_total = int(raw.get('spent_total_paise') or 0)
    if isinstance(total_budget, int) and total_budget > 0 and spent_total + extra_paise > total_budget:
        return False
    daily_budget = raw.get('budget_daily_paise')
    spent_daily = int(raw.get('spent_daily_paise') or 0) if raw.get('spent_day_bucket') == day_bucket else 0
    if isinstance(daily_budget, int) and daily_budget > 0 and spent_daily + extra_paise > daily_budget:
        return False
    return True


def _normalize_legacy_ad(raw):
    data = dict(raw or {})
    if not data.get('image_url'):
        media = data.get('media') if isinstance(data.get('media'), dict) else {}
        for fallback in (data.get('imageUrl'), data.get('image'), data.get('url'), media.get('image_url'), media.get('url')):
            if isinstance(fallback, str) and fallback.strip() and urlsplit(fallback.strip()).scheme == 'https':
                data['image_url'] = fallback.strip()
                break
    if not data.get('target_audience'):
        data['target_audience'] = 'customer'
    if not data.get('placement'):
        data['placement'] = 'home_popup'
    return data


def _eligible_ads(now, audience, placement=None, location=None, state=None):
    minute_bucket, hour_bucket, day_bucket = _buckets(now)
    minute_counts = (state or {}).get('minute_counts') if (state or {}).get('minute_bucket') == minute_bucket else {}
    hour_counts = (state or {}).get('hour_counts') if (state or {}).get('hour_bucket') == hour_bucket else {}
    day_counts = (state or {}).get('day_counts') if (state or {}).get('day_bucket') == day_bucket else {}
    user_counts = (state or {}).get('user_counts') or {}
    dismissed_until = (state or {}).get('dismissed_until') or {}
    minute_counts = minute_counts if isinstance(minute_counts, dict) else {}
    hour_counts = hour_counts if isinstance(hour_counts, dict) else {}
    day_counts = day_counts if isinstance(day_counts, dict) else {}
    user_counts = user_counts if isinstance(user_counts, dict) else {}
    dismissed_until = dismissed_until if isinstance(dismissed_until, dict) else {}

    loc = location or {}
    candidates = []
    for snapshot in col(ADVERTISEMENTS).stream():
        data = _normalize_legacy_ad(to_dict(snapshot))
        if data.get('is_active') is not True or data.get('is_paused') is True or data.get('deleted_at'):
            continue
        approval = data.get('approval_status')
        if approval is not None and approval != 'approved':
            continue
        try:
            value = _content(data)
            if not _date(value['starts_at'], 'starts_at') <= now < _date(value['ends_at'], 'ends_at'):
                continue
            if type(data.get('revision')) is not int or data['revision'] < 1:
                continue
        except (KhataError, PromotionError):
            continue
        if value['target_audience'] not in {'all', audience}:
            continue
        if placement and value['placement'] != placement:
            continue
        if value.get('location_targeting_enabled') is not False and not _matches_location(value, **loc):
            continue
        if not _budget_available(data, day_bucket):
            continue
        t_cap = value.get('total_impression_cap')
        if t_cap is not None and int(data.get('impression_count') or 0) >= t_cap:
            continue
        if state is not None:
            m_cap = value.get('minute_cap')
            h_cap = value.get('hourly_cap')
            d_cap = value.get('daily_cap')
            u_cap = value.get('per_user_cap')
            if m_cap is not None and int(minute_counts.get(snapshot.id) or 0) >= m_cap:
                continue
            if h_cap is not None and int(hour_counts.get(snapshot.id) or 0) >= h_cap:
                continue
            if d_cap is not None and int(day_counts.get(snapshot.id) or 0) >= d_cap:
                continue
            if u_cap is not None and int(user_counts.get(snapshot.id) or 0) >= u_cap:
                continue
            du = dismissed_until.get(snapshot.id)
            if du:
                try:
                    if datetime.fromisoformat(str(du).replace('Z', '+00:00')) > now:
                        continue
                except ValueError:
                    pass
        merged = {**data, **value}
        creator_rank = 1 if merged.get('creator_role') == 'vendor' else 0
        candidates.append((creator_rank, -value['priority'], snapshot.id, {key: merged.get(key) for key in PUBLIC_FIELDS}))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in candidates]


@advertisements_bp.get('/advertisements/active')
@require_role('customer', 'vendor', 'service')
def active_advertisement():
    now = datetime.now(timezone.utc)
    audience = _resolve_audience()
    placement = (request.args.get('placement') or '').strip().lower() or None
    state_snap = doc(ADVERTISEMENT_USER_STATE, f'{g.user_id}__{audience}').get()
    state = state_snap.to_dict() or {} if state_snap.exists else {}
    ordered = _eligible_ads(now, audience, placement=placement, location=_parse_req_location(), state=state)
    if not ordered:
        return jsonify(None)
    completed = set(state.get('completed_ad_ids') or [])
    last_ad_id = state.get('last_ad_id')
    remaining = [ad for ad in ordered if ad['uid'] not in completed]
    if remaining:
        return jsonify(remaining[0])
    # All eligible ads in current cycle completed -> start next cycle cleanly
    if last_ad_id and len(ordered) > 1 and ordered[0]['uid'] == last_ad_id:
        return jsonify(ordered[1])
    return jsonify(ordered[0])


@advertisements_bp.get('/advertisements/feed')
@require_role('customer', 'vendor', 'service')
def advertisement_feed():
    now = datetime.now(timezone.utc)
    audience = _resolve_audience()
    placement = (request.args.get('placement') or '').strip().lower() or None
    if placement and placement not in _PLACEMENTS:
        raise KhataError('Invalid placement')
    state_snap = doc(ADVERTISEMENT_USER_STATE, f'{g.user_id}__{audience}').get()
    state = state_snap.to_dict() or {} if state_snap.exists else {}
    ordered = _eligible_ads(now, audience, placement=placement, location=_parse_req_location(), state=state)
    return jsonify(ordered)


@advertisements_bp.post('/advertisements/<advertisement_id>/events')
@require_role('customer', 'vendor', 'service')
def record_advertisement_event(advertisement_id):
    payload = _payload()
    event_type = (payload.get('event') or '').strip().lower()
    if event_type not in {'displayed', 'clicked', 'dismissed', 'listing_view'}:
        raise KhataError('event must be displayed, clicked, dismissed, or listing_view')
    idem_key = (request.headers.get('Idempotency-Key') or payload.get('idempotency_key') or '').strip()
    if not idem_key or len(idem_key) > 200:
        raise KhataError('idempotency_key is required')
    ad_id = _id(advertisement_id, 'advertisement_id')
    ws = (payload.get('workspace') or '').strip().lower()
    audience = ws if ws in {'customer', 'vendor'} else ('vendor' if getattr(g, 'user_role', '') == 'vendor' else 'customer')
    area_label = _text(payload.get('area'), 'area', 80) if payload.get('area') else None
    ev_hash = hashlib.sha256(f'{g.user_id}:{ad_id}:{idem_key}'.encode('utf-8')).hexdigest()[:32]
    ev_ref = doc(ADVERTISEMENT_EVENTS, f'adev_{ev_hash}')
    ad_ref = doc(ADVERTISEMENTS, ad_id)
    state_ref = doc(ADVERTISEMENT_USER_STATE, f'{g.user_id}__{audience}')
    reach_ref = doc(ADVERTISEMENT_REACH, f'{ad_id}__{g.user_id}')
    ledger_ref = col(ADVERTISEMENT_USAGE_LEDGER).document()
    now = datetime.now(timezone.utc)
    minute_bucket, hour_bucket, day_bucket = _buckets(now)
    ts = now.isoformat()

    @firestore.transactional
    def record(tx):
        ad_snap = ad_ref.get(transaction=tx)
        if not ad_snap.exists or (ad_snap.to_dict() or {}).get('deleted_at'):
            raise KhataError('Advertisement not found', 404)
        ev_snap = ev_ref.get(transaction=tx)
        if ev_snap.exists:
            prev = ev_snap.to_dict() or {}
            if prev.get('event') != event_type:
                raise KhataError('Idempotency key already used for a different event', 409)
            return {'recorded': True, 'idempotent_replay': True, 'event': event_type, 'advertisement_id': ad_id}, 200
        ad = ad_snap.to_dict() or {}
        if event_type == 'displayed':
            if ad.get('is_active') is not True or ad.get('is_paused') is True:
                raise KhataError('Advertisement is no longer active', 409)
            approval = ad.get('approval_status')
            if approval is not None and approval != 'approved':
                raise KhataError('Advertisement is not approved', 409)
            state_snap = state_ref.get(transaction=tx)
            state = state_snap.to_dict() or {} if state_snap.exists else {}
            reach_snap = reach_ref.get(transaction=tx)
            is_new_reach = not reach_snap.exists

            m_counts = dict(state.get('minute_counts') or {}) if state.get('minute_bucket') == minute_bucket else {}
            h_counts = dict(state.get('hour_counts') or {}) if state.get('hour_bucket') == hour_bucket else {}
            d_counts = dict(state.get('day_counts') or {}) if state.get('day_bucket') == day_bucket else {}
            u_counts = dict(state.get('user_counts') or {})
            completed = list(state.get('completed_ad_ids') or [])
            cycle_id = int(state.get('cycle_id') or 1)

            m_val = int(m_counts.get(ad_id) or 0)
            h_val = int(h_counts.get(ad_id) or 0)
            d_val = int(d_counts.get(ad_id) or 0)
            u_val = int(u_counts.get(ad_id) or 0)
            imp_val = int(ad.get('impression_count') or 0)

            if isinstance(ad.get('minute_cap'), int) and m_val >= ad['minute_cap']:
                raise KhataError('Advertisement per-minute frequency cap reached', 429)
            if isinstance(ad.get('hourly_cap'), int) and h_val >= ad['hourly_cap']:
                raise KhataError('Advertisement hourly frequency cap reached', 429)
            if isinstance(ad.get('daily_cap'), int) and d_val >= ad['daily_cap']:
                raise KhataError('Advertisement daily frequency cap reached', 429)
            if isinstance(ad.get('per_user_cap'), int) and u_val >= ad['per_user_cap']:
                raise KhataError('Advertisement per-user cap reached', 429)
            if isinstance(ad.get('total_impression_cap'), int) and imp_val >= ad['total_impression_cap']:
                raise KhataError('Advertisement total impression cap reached', 429)

            est_cost = int(ad.get('cost_per_impression_paise') or 0) + (
                int(ad.get('cost_per_reach_paise') or 0) if is_new_reach else 0
            )
            if not _budget_available(ad, day_bucket, est_cost):
                raise KhataError('Advertisement budget exhausted', 429)

            m_counts[ad_id] = m_val + 1
            h_counts[ad_id] = h_val + 1
            d_counts[ad_id] = d_val + 1
            u_counts[ad_id] = u_val + 1
            p_key = ad.get('placement') or 'home_popup'
            is_popup = p_key == 'home_popup'
            if is_popup:
                if ad_id in completed:
                    cycle_id += 1
                    completed = [ad_id]
                else:
                    completed.append(ad_id)

            state_updates = {
                **state,
                'user_id': g.user_id,
                'audience': audience,
                'cycle_id': cycle_id,
                'completed_ad_ids': completed,
                'minute_bucket': minute_bucket,
                'minute_counts': m_counts,
                'hour_bucket': hour_bucket,
                'hour_counts': h_counts,
                'day_bucket': day_bucket,
                'day_counts': d_counts,
                'user_counts': u_counts,
                'updated_at': ts,
            }
            if is_popup:
                state_updates['last_ad_id'] = ad_id
                state_updates['last_popup_displayed_at'] = ts
            tx.set(state_ref, state_updates)
            if is_new_reach:
                tx.set(reach_ref, {'advertisement_id': ad_id, 'user_id': g.user_id, 'audience': audience, 'first_seen_at': ts})
            placement_counts = dict(ad.get('placement_counts') or {})
            placement_counts[p_key] = int(placement_counts.get(p_key) or 0) + 1
            area_counts = dict(ad.get('area_counts') or {})
            if area_label:
                area_counts[area_label] = int(area_counts.get(area_label) or 0) + 1
            spent_total = int(ad.get('spent_total_paise') or 0) + est_cost
            spent_daily = (int(ad.get('spent_daily_paise') or 0) if ad.get('spent_day_bucket') == day_bucket else 0) + est_cost
            ad_updates = {
                'impression_count': imp_val + 1,
                'unique_reach_count': int(ad.get('unique_reach_count') or 0) + (1 if is_new_reach else 0),
                'customer_reach_count': int(ad.get('customer_reach_count') or 0) + (1 if is_new_reach and audience == 'customer' else 0),
                'vendor_reach_count': int(ad.get('vendor_reach_count') or 0) + (1 if is_new_reach and audience == 'vendor' else 0),
                'placement_counts': placement_counts,
                'area_counts': area_counts,
                'spent_total_paise': spent_total,
                'spent_daily_paise': spent_daily,
                'spent_day_bucket': day_bucket,
                'updated_at': ts,
            }
            tx.update(ad_ref, ad_updates)
            if est_cost > 0:
                tx.set(ledger_ref, {
                    'advertisement_id': ad_id,
                    'event': 'displayed',
                    'estimated_cost_paise': est_cost,
                    'is_estimate': True,
                    'day_bucket': day_bucket,
                    'created_at': ts,
                })
        elif event_type == 'clicked':
            est_cost = int(ad.get('cost_per_click_paise') or 0)
            spent_total = int(ad.get('spent_total_paise') or 0) + est_cost
            spent_daily = (int(ad.get('spent_daily_paise') or 0) if ad.get('spent_day_bucket') == day_bucket else 0) + est_cost
            tx.update(ad_ref, {
                'click_count': int(ad.get('click_count') or 0) + 1,
                'spent_total_paise': spent_total,
                'spent_daily_paise': spent_daily,
                'spent_day_bucket': day_bucket,
                'updated_at': ts,
            })
            if est_cost > 0:
                tx.set(ledger_ref, {
                    'advertisement_id': ad_id,
                    'event': 'clicked',
                    'estimated_cost_paise': est_cost,
                    'is_estimate': True,
                    'day_bucket': day_bucket,
                    'created_at': ts,
                })
        elif event_type == 'dismissed':
            state_snap = state_ref.get(transaction=tx)
            state = state_snap.to_dict() or {} if state_snap.exists else {}
            cooldown_mins = int(ad.get('dismiss_cooldown_minutes') or 0)
            if cooldown_mins > 0:
                du = dict(state.get('dismissed_until') or {})
                du[ad_id] = (now + timedelta(minutes=cooldown_mins)).isoformat()
                tx.set(state_ref, {**state, 'user_id': g.user_id, 'audience': audience, 'dismissed_until': du, 'updated_at': ts})
            tx.update(ad_ref, {'dismiss_count': int(ad.get('dismiss_count') or 0) + 1, 'updated_at': ts})
        elif event_type == 'listing_view':
            tx.update(ad_ref, {'listing_view_count': int(ad.get('listing_view_count') or 0) + 1, 'updated_at': ts})
        tx.set(ev_ref, {
            'user_id': g.user_id,
            'advertisement_id': ad_id,
            'event': event_type,
            'audience': audience,
            'created_at': ts,
        })
        return {'recorded': True, 'idempotent_replay': False, 'event': event_type, 'advertisement_id': ad_id}, 201

    body, status = record(db().transaction())
    return jsonify(body), status


def _analytics_payload(ad_id, ad):
    now = datetime.now(timezone.utc)
    _, _, day_bucket = _buckets(now)
    impressions = int(ad.get('impression_count') or 0)
    clicks = int(ad.get('click_count') or 0)
    ctr = round((clicks / impressions) * 100.0, 2) if impressions > 0 else 0.0
    spent_total = int(ad.get('spent_total_paise') or 0)
    spent_daily = int(ad.get('spent_daily_paise') or 0) if ad.get('spent_day_bucket') == day_bucket else 0
    budget_total = ad.get('budget_total_paise')
    t_cap = ad.get('total_impression_cap')
    return {
        'advertisement_id': ad_id,
        'title': ad.get('title') or '',
        'approval_status': ad.get('approval_status') or 'approved',
        'is_active': ad.get('is_active') is True,
        'is_paused': ad.get('is_paused') is True,
        'starts_at': ad.get('starts_at'),
        'ends_at': ad.get('ends_at'),
        'impression_count': impressions,
        'unique_reach_count': int(ad.get('unique_reach_count') or 0),
        'click_count': clicks,
        'dismiss_count': int(ad.get('dismiss_count') or 0),
        'listing_view_count': int(ad.get('listing_view_count') or 0),
        'ctr': ctr,
        'customer_reach_count': int(ad.get('customer_reach_count') or 0),
        'vendor_reach_count': int(ad.get('vendor_reach_count') or 0),
        'area_counts': ad.get('area_counts') or {},
        'placement_counts': ad.get('placement_counts') or {},
        'remaining_impressions': max(0, t_cap - impressions) if isinstance(t_cap, int) else None,
        'total_impression_cap': t_cap,
        'budget_total_paise': budget_total,
        'budget_daily_paise': ad.get('budget_daily_paise'),
        'spent_total_paise': spent_total,
        'spent_daily_paise': spent_daily,
        'budget_remaining_paise': max(0, budget_total - spent_total) if isinstance(budget_total, int) else None,
        'is_estimate_only': True,
    }


@advertisements_bp.get('/admin/advertisements/<advertisement_id>/analytics')
@require_role('admin', 'super_admin')
def admin_advertisement_analytics(advertisement_id):
    ad_id = _id(advertisement_id, 'advertisement_id')
    snap = doc(ADVERTISEMENTS, ad_id).get()
    if not snap.exists:
        raise KhataError('Advertisement not found', 404)
    return jsonify(_analytics_payload(ad_id, snap.to_dict() or {}))


@advertisements_bp.get('/vendor/advertisements/<advertisement_id>/analytics')
@require_role('vendor')
def vendor_advertisement_analytics(advertisement_id):
    ad_id = _id(advertisement_id, 'advertisement_id')
    snap = doc(ADVERTISEMENTS, ad_id).get()
    if not snap.exists:
        raise KhataError('Advertisement not found', 404)
    data = snap.to_dict() or {}
    if data.get('creator_id') != g.user_id:
        raise KhataError('Not your advertisement', 403)
    return jsonify(_analytics_payload(ad_id, data))


_VENDOR_ROLES = {'vendor', 'shop_owner', 'seller', 'merchant'}
_PINCODE_RE = re.compile(r'^[1-9][0-9]{5}$')


def _shop_location_record(uid, data):
    details = data.get('shop_address_details') if isinstance(data.get('shop_address_details'), dict) else {}
    shop_name = (data.get('shop_name') or '').strip()
    owner_name = (data.get('full_name') or data.get('name') or data.get('username') or shop_name or 'Vendor').strip()
    city = (details.get('city') or data.get('shop_city') or data.get('city') or data.get('city_name') or data.get('city_id') or '').strip()
    district = (details.get('district') or data.get('shop_district') or data.get('district') or '').strip()
    state = (details.get('state') or data.get('shop_state') or data.get('state') or '').strip()
    locality = (details.get('area') or data.get('locality') or data.get('area') or '').strip()
    pincode = (details.get('pincode') or data.get('shop_postal_code') or data.get('postal_code') or data.get('pincode') or '').strip()
    address = (data.get('shop_address') or data.get('address') or '').strip()
    lat = data.get('latitude') if data.get('latitude') is not None else data.get('shop_latitude')
    lng = data.get('longitude') if data.get('longitude') is not None else data.get('shop_longitude')
    if isinstance(lat, bool) or not isinstance(lat, (int, float)) or not math.isfinite(float(lat)):
        lat = None
    if isinstance(lng, bool) or not isinstance(lng, (int, float)) or not math.isfinite(float(lng)):
        lng = None
    return {
        'shop_id': uid,
        'uid': uid,
        'shop_name': shop_name or owner_name,
        'owner_name': owner_name,
        'phone': (data.get('phone') or '').strip(),
        'email': (data.get('email') or '').strip(),
        'shop_address': address,
        'locality': locality,
        'city': city,
        'district': district,
        'state': state,
        'pincode': pincode,
        'latitude': float(lat) if lat is not None else None,
        'longitude': float(lng) if lng is not None else None,
        'is_suspended': bool(data.get('is_suspended', False)),
    }


def _validate_shop_destination(dest_type, dest_value, tx=None):
    if dest_type != 'shop' or not dest_value:
        return
    snap = doc(USERS, dest_value).get(transaction=tx) if tx is not None else doc(USERS, dest_value).get()
    if not snap.exists:
        raise KhataError('Selected shop does not exist', 422)
    data = snap.to_dict() or {}
    if data.get('deleted_at'):
        raise KhataError('Selected shop is no longer available', 422)
    role = str(data.get('role') or data.get('suspended_role') or '').strip().lower()
    if role not in _VENDOR_ROLES:
        raise KhataError('Selected destination is not a valid shop', 422)


def _fetch_pincode_json(pincode):
    url = f'https://api.postalpincode.in/pincode/{quote(pincode, safe="")}'
    req = Request(url, headers={'User-Agent': 'AllLocalAdmin/1.0', 'Accept': 'application/json'})
    with urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode('utf-8'))


@advertisements_bp.get('/admin/advertisements/shops/search')
@require_role('admin', 'super_admin')
def search_shops_for_advertisement():
    q = (request.args.get('q') or request.args.get('search') or '').strip().lower()
    try:
        limit = int(request.args.get('limit') or 10)
    except ValueError:
        raise KhataError('limit must be an integer between 1 and 20', 422)
    limit = max(1, min(limit, 20))
    matches = []
    for snap in col(USERS).stream():
        data = snap.to_dict() or {}
        if data.get('deleted_at'):
            continue
        role = str(data.get('role') or data.get('suspended_role') or '').strip().lower()
        if role not in _VENDOR_ROLES:
            continue
        uid = snap.id
        rec = _shop_location_record(uid, data)
        if q:
            haystack = ' '.join([
                rec['shop_name'],
                rec['owner_name'],
                rec['phone'],
                rec['email'],
                uid,
            ]).lower()
            if q not in haystack:
                continue
        matches.append(rec)
    matches.sort(key=lambda r: (r['is_suspended'], r['shop_name'].lower(), r['uid']))
    return jsonify(matches[:limit])


def _lookup_pincode_payload(pincode):
    clean = (pincode or '').strip()
    if not _PINCODE_RE.match(clean):
        raise KhataError('Enter a valid 6-digit Indian PIN code', 422)
    try:
        raw = _fetch_pincode_json(clean)
    except (URLError, TimeoutError, OSError, ValueError):
        raise KhataError('Location lookup service is temporarily unavailable', 503)
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], dict):
        raise KhataError('PIN code not found', 404)
    entry = raw[0]
    if entry.get('Status') != 'Success' or not isinstance(entry.get('PostOffice'), list) or not entry['PostOffice']:
        raise KhataError('No locations found for this PIN code', 404)
    localities = []
    seen = set()
    for po in entry['PostOffice']:
        if not isinstance(po, dict):
            continue
        loc_name = str(po.get('Name') or '').strip()
        raw_district = str(po.get('District') or '').strip()
        raw_division = str(po.get('Division') or '').strip()
        raw_block = str(po.get('Block') or '').strip()
        # Never confuse an administrative division with a district.
        if 'division' in raw_district.lower():
            if not raw_division:
                raw_division = raw_district
            raw_district = ''
        city = raw_block if raw_block and raw_block.upper() != 'NA' else (raw_district or loc_name)
        state = str(po.get('State') or '').strip()
        key = (loc_name.lower(), city.lower(), raw_district.lower(), state.lower())
        if key in seen:
            continue
        seen.add(key)
        localities.append({
            'locality': loc_name,
            'city': city,
            'district': raw_district,
            'division': raw_division,
            'state': state,
            'pincode': clean,
            # Official India Post API does not supply verified GPS coordinates.
            'latitude': None,
            'longitude': None,
        })
    if not localities:
        raise KhataError('No locations found for this PIN code', 404)
    return {
        'pincode': clean,
        'localities': localities,
        'source': 'india_post',
        'has_coordinates': False,
    }


@advertisements_bp.get('/locations/pincode/<pincode>')
@require_role('customer', 'vendor', 'service', 'admin', 'super_admin')
def public_lookup_pincode_location(pincode):
    return jsonify(_lookup_pincode_payload(pincode))


@advertisements_bp.get('/admin/advertisements/locations/pincode/<pincode>')
@require_role('admin', 'super_admin')
def lookup_pincode_location(pincode):
    return jsonify(_lookup_pincode_payload(pincode))


@advertisements_bp.get('/admin/advertisements/routes')
@require_role('admin', 'super_admin')
def list_allowed_advertisement_routes():
    return jsonify({'routes': sorted(_ALLOWED_ROUTES)})


@advertisements_bp.get('/admin/advertisements')
@require_role('admin', 'super_admin')
def list_advertisements():
    values = []
    for snapshot in col(ADVERTISEMENTS).stream():
        raw = snapshot.to_dict() or {}
        if raw.get('deleted_at'):
            continue
        item = _normalize_legacy_ad(to_dict(snapshot))
        values.append(item)
    values.sort(key=lambda value: (value.get('updated_at') or '', value['uid']), reverse=True)
    return jsonify(values)


def _notify_customers_for_advertisement(ad_id, data):
    now = datetime.now(timezone.utc)
    if data.get('is_active') is not True or data.get('is_paused') is True or data.get('deleted_at'):
        return []
    approval = data.get('approval_status')
    if approval is not None and approval != 'approved':
        return []
    try:
        if _date(data.get('starts_at'), 'starts_at') > now:
            return []
        if _date(data.get('ends_at'), 'ends_at') <= now:
            return []
    except PromotionError:
        return []
    audience = (data.get('target_audience') or 'customer').strip().lower()
    target_roles = {'customer', 'vendor'} if audience == 'all' else {audience if audience in {'customer', 'vendor'} else 'customer'}
    revision = data.get('revision', 1)
    title = data.get('title') or 'Featured Offer'
    body = data.get('body') or 'New featured offer available. Tap to view.'
    events = []
    pending_writes = []
    for role_name in sorted(target_roles):
        role_events = 0
        query_roles = sorted(_VENDOR_ROLES) if role_name == 'vendor' else [role_name]
        for q_role in query_roles:
            for snap in col(USERS).where(filter=FieldFilter('role', '==', q_role)).stream():
                u = snap.to_dict() or {}
                if u.get('is_suspended') or u.get('notifications_enabled') is False or u.get('promotion_notifications_enabled') is False:
                    continue
                notif_id = f'cust_ad_{ad_id}_{revision}_{snap.id}'
                notif_ref = doc(NOTIFICATIONS, notif_id)
                if notif_ref.get().exists:
                    continue
                dest_type = (data.get('destination_type') or 'none').strip().lower()
                dest_value = str(data.get('destination_value') or '').strip()
                shop_id = str(data.get('shop_id') or data.get('vendor_id') or '').strip()
                if dest_type == 'route' and dest_value in _ALLOWED_ROUTES:
                    deep_link = dest_value
                elif dest_type == 'promotion':
                    deep_link = '/owner/promotions' if role_name == 'vendor' else '/customer/promotions'
                elif dest_type == 'shop' and dest_value:
                    deep_link = '/customer/catalog' if role_name != 'vendor' else '/owner/advertisements'
                else:
                    deep_link = '/owner/advertisements' if role_name == 'vendor' else '/customer/advertisements'
                event = {
                    **notification_data(snap.id, 'advertisement', title, body, ad_id, workspace_type=role_name),
                    'advertisement_id': ad_id,
                    'target_audience': audience,
                    'destination_type': dest_type,
                    'destination_value': dest_value,
                    'shop_id': shop_id,
                    'deep_link': deep_link,
                    'image_url': data.get('image_url'),
                }
                pending_writes.append((notif_ref, event))
                events.append(event)
                # Dual-workspace shop owners can browse the Customer workspace
                # with the same account; persist an inbox copy for Customer too
                # when an 'all' audience ad is published (without sending a
                # duplicate push notification).
                if audience == 'all' and role_name == 'vendor':
                    cust_notif_ref = doc(NOTIFICATIONS, f'cust_ad_{ad_id}_{revision}_customer_{snap.id}')
                    if not cust_notif_ref.get().exists:
                        cust_deep_link = (
                            dest_value
                            if dest_type == 'route' and dest_value in _ALLOWED_ROUTES
                            else (
                                '/customer/promotions'
                                if dest_type == 'promotion'
                                else ('/customer/catalog' if dest_type == 'shop' and dest_value else '/customer/advertisements')
                            )
                        )
                        cust_event = {
                            **notification_data(snap.id, 'advertisement', title, body, ad_id, workspace_type='customer'),
                            'advertisement_id': ad_id,
                            'target_audience': audience,
                            'destination_type': dest_type,
                            'destination_value': dest_value,
                            'shop_id': shop_id,
                            'deep_link': cust_deep_link,
                            'image_url': data.get('image_url'),
                        }
                        pending_writes.append((cust_notif_ref, cust_event))
                role_events += 1
                if role_events >= 200:
                    break
            if role_events >= 200:
                break
    if pending_writes:
        @firestore.transactional
        def persist(tx):
            for n_ref, n_event in pending_writes:
                tx.set(n_ref, n_event)
        persist(db().transaction())
    return events


@advertisements_bp.post('/admin/advertisements')
@require_role('admin', 'super_admin')
def create_advertisement():
    payload = _payload()
    idem_key = (request.headers.get('Idempotency-Key') or '').strip()
    if set(payload) - FIELDS:
        raise KhataError('Unsupported advertisement fields')
    content = _content(payload)
    _validate_shop_destination(content.get('destination_type'), content.get('destination_value'))
    if idem_key:
        det_id = 'ad_' + hashlib.sha256(f'{g.user_id}:{idem_key}'.encode('utf-8')).hexdigest()[:24]
        ref = doc(ADVERTISEMENTS, det_id)
    else:
        ref = col(ADVERTISEMENTS).document()
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def create(tx):
        _admin(tx)
        if idem_key:
            existing = ref.get(transaction=tx)
            if existing.exists:
                return {**to_dict(existing), 'already_exists': True}, False
        timestamp = now_iso()
        data = {
            **content,
            'revision': 1,
            'creator_id': g.user_id,
            'creator_role': 'admin',
            'approval_status': 'approved',
            'impression_count': 0,
            'unique_reach_count': 0,
            'click_count': 0,
            'dismiss_count': 0,
            'listing_view_count': 0,
            'customer_reach_count': 0,
            'vendor_reach_count': 0,
            'area_counts': {},
            'placement_counts': {},
            'spent_total_paise': 0,
            'spent_daily_paise': 0,
            'created_by': g.user_id,
            'updated_by': g.user_id,
            'created_at': timestamp,
            'updated_at': timestamp,
            'deleted_at': None,
        }
        tx.create(ref, data)
        tx.set(audit_ref, {'action': 'advertisement_created', 'advertisement_id': ref.id,
                           'actor_id': g.user_id, 'revision': 1, 'created_at': timestamp})
        return {**data, 'uid': ref.id, 'already_exists': False}, True

    created, is_new = create(db().transaction())
    if is_new:
        for event in _notify_customers_for_advertisement(ref.id, created):
            deliver_push(event, lookup=doc)
        return jsonify(created), 201
    return jsonify(created), 200


@advertisements_bp.put('/admin/advertisements/<advertisement_id>')
@require_role('admin', 'super_admin')
def update_advertisement(advertisement_id):
    payload = _payload()
    if set(payload) - (FIELDS | {'revision'}) or not (set(payload) & FIELDS):
        raise KhataError('Supply revision and advertisement fields to update')
    revision = _revision(payload)
    ref = doc(ADVERTISEMENTS, _id(advertisement_id, 'advertisement_id'))
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def update(tx):
        _admin(tx)
        snapshot = ref.get(transaction=tx)
        data = snapshot.to_dict() or {}
        if not snapshot.exists or data.get('deleted_at'):
            raise KhataError('Advertisement not found', 404)
        if data.get('revision') != revision:
            raise KhataError('Advertisement changed; review the latest revision', 409)
        content = _content({**data, **{key: value for key, value in payload.items() if key in FIELDS}})
        _validate_shop_destination(content.get('destination_type'), content.get('destination_value'), tx=tx)
        timestamp = now_iso()
        changes = {**content, 'revision': revision + 1, 'updated_at': timestamp, 'updated_by': g.user_id}
        tx.update(ref, changes)
        tx.set(audit_ref, {'action': 'advertisement_updated', 'advertisement_id': ref.id,
                           'actor_id': g.user_id, 'revision': revision + 1, 'created_at': timestamp})
        return {**data, **changes, 'uid': ref.id}

    updated = update(db().transaction())
    for event in _notify_customers_for_advertisement(ref.id, updated):
        deliver_push(event, lookup=doc)
    return jsonify(updated)


@advertisements_bp.delete('/admin/advertisements/<advertisement_id>')
@require_role('admin', 'super_admin')
def delete_advertisement(advertisement_id):
    payload = _payload()
    if set(payload) != {'revision'}:
        raise KhataError('Supply the advertisement revision only')
    revision = _revision(payload)
    ref = doc(ADVERTISEMENTS, _id(advertisement_id, 'advertisement_id'))
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def remove(tx):
        _admin(tx)
        snapshot = ref.get(transaction=tx)
        data = snapshot.to_dict() or {}
        if not snapshot.exists:
            raise KhataError('Advertisement not found', 404)
        if data.get('deleted_at') and data.get('revision') == revision + 1:
            return {'uid': ref.id, 'deleted': True, 'revision': data['revision']}
        if data.get('revision') != revision or data.get('deleted_at'):
            raise KhataError('Advertisement changed; review the latest revision', 409)
        timestamp = now_iso()
        tx.update(ref, {'deleted_at': timestamp, 'is_active': False, 'revision': revision + 1,
                        'updated_at': timestamp, 'updated_by': g.user_id})
        tx.set(audit_ref, {'action': 'advertisement_deleted', 'advertisement_id': ref.id,
                           'actor_id': g.user_id, 'revision': revision + 1, 'created_at': timestamp})
        return {'uid': ref.id, 'deleted': True, 'revision': revision + 1}

    return jsonify(remove(db().transaction()))


@advertisements_bp.post('/admin/advertisements/<advertisement_id>/pause')
@require_role('admin', 'super_admin')
def pause_advertisement(advertisement_id):
    payload = _payload()
    paused = payload.get('is_paused')
    if type(paused) is not bool:
        raise KhataError('is_paused must be true or false')
    revision = _revision(payload)
    ref = doc(ADVERTISEMENTS, _id(advertisement_id, 'advertisement_id'))
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def toggle(tx):
        _admin(tx)
        snapshot = ref.get(transaction=tx)
        data = snapshot.to_dict() or {}
        if not snapshot.exists or data.get('deleted_at'):
            raise KhataError('Advertisement not found', 404)
        if data.get('revision') != revision:
            raise KhataError('Advertisement changed; review the latest revision', 409)
        ts = now_iso()
        changes = {'is_paused': paused, 'revision': revision + 1, 'updated_at': ts, 'updated_by': g.user_id}
        tx.update(ref, changes)
        tx.set(audit_ref, {'action': 'advertisement_paused' if paused else 'advertisement_resumed',
                           'advertisement_id': ref.id, 'actor_id': g.user_id, 'revision': revision + 1, 'created_at': ts})
        return {**data, **changes, 'uid': ref.id}

    return jsonify(toggle(db().transaction()))


@advertisements_bp.post('/admin/advertisements/<advertisement_id>/moderate')
@require_role('admin', 'super_admin')
def moderate_advertisement(advertisement_id):
    payload = _payload()
    status = (payload.get('status') or '').strip().lower()
    if status not in {'approved', 'rejected'}:
        raise KhataError('status must be approved or rejected')
    reason = _text(payload.get('reason'), 'reason', 500) if payload.get('reason') else None
    if status == 'rejected' and not reason:
        raise KhataError('A rejection reason is required')
    revision = _revision(payload)
    ref = doc(ADVERTISEMENTS, _id(advertisement_id, 'advertisement_id'))
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def moderate(tx):
        _admin(tx)
        snapshot = ref.get(transaction=tx)
        data = snapshot.to_dict() or {}
        if not snapshot.exists or data.get('deleted_at'):
            raise KhataError('Advertisement not found', 404)
        if data.get('revision') != revision:
            raise KhataError('Advertisement changed; review the latest revision', 409)
        ts = now_iso()
        changes = {
            'approval_status': status,
            'rejection_reason': reason if status == 'rejected' else None,
            'is_active': status == 'approved',
            'revision': revision + 1,
            'updated_at': ts,
            'updated_by': g.user_id,
        }
        tx.update(ref, changes)
        tx.set(audit_ref, {'action': f'advertisement_{status}', 'advertisement_id': ref.id,
                           'actor_id': g.user_id, 'revision': revision + 1, 'created_at': ts})
        vendor_event = None
        if data.get('creator_role') == 'vendor' and data.get('creator_id'):
            msg = f"Your advertisement '{data.get('title', 'Ad')}' was approved." if status == 'approved' else f"Your advertisement '{data.get('title', 'Ad')}' was rejected: {reason}"
            vendor_event = notification_data(data['creator_id'], 'advertisement_moderation', f'Advertisement {status}', msg, ref.id, workspace_type='vendor')
            tx.set(col(NOTIFICATIONS).document(), vendor_event)
        return {**data, **changes, 'uid': ref.id}, vendor_event

    updated, vendor_event = moderate(db().transaction())
    if vendor_event:
        deliver_push(vendor_event, lookup=doc)
    if updated.get('approval_status') == 'approved':
        for event in _notify_customers_for_advertisement(ref.id, updated):
            deliver_push(event, lookup=doc)
    return jsonify(updated)


@advertisements_bp.get('/vendor/advertisements')
@require_role('vendor')
def list_vendor_advertisements():
    values = [
        to_dict(snapshot)
        for snapshot in col(ADVERTISEMENTS).where(filter=FieldFilter('creator_id', '==', g.user_id)).stream()
        if not (snapshot.to_dict() or {}).get('deleted_at')
    ]
    values.sort(key=lambda value: (value.get('updated_at') or '', value['uid']), reverse=True)
    return jsonify(values)


def _validate_linked_promotion(linked_id, owner_id=None):
    if not linked_id:
        return
    snap = doc(PROMOTIONS, linked_id).get()
    if not snap.exists:
        raise KhataError('Linked promotion not found', 400)
    if owner_id is not None:
        promo = snap.to_dict() or {}
        owners = {
            val for val in (promo.get('owner_id'), promo.get('vendor_id'), promo.get('shop_id'))
            if val is not None
        }
        if owner_id not in owners:
            raise KhataError('Cannot link a promotion owned by another vendor', 403)


@advertisements_bp.post('/vendor/advertisements')
@require_role('vendor')
def create_vendor_advertisement():
    payload = _payload()
    allowed = FIELDS - {'is_paused', 'vendor_id', 'shop_id'}
    if set(payload) - allowed:
        raise KhataError('Unsupported advertisement fields')
    content = _content({
        **payload,
        'vendor_id': g.user_id,
        'shop_id': g.user_id,
        'is_active': True,
        'target_audience': payload.get('target_audience') or 'customer',
    })
    _validate_linked_promotion(content.get('linked_promotion_id'), owner_id=g.user_id)
    ref = col(ADVERTISEMENTS).document()
    ts = now_iso()
    data = {
        **content,
        'revision': 1,
        'creator_id': g.user_id,
        'creator_role': 'vendor',
        'approval_status': 'pending_approval',
        'rejection_reason': None,
        'impression_count': 0,
        'unique_reach_count': 0,
        'click_count': 0,
        'dismiss_count': 0,
        'listing_view_count': 0,
        'customer_reach_count': 0,
        'vendor_reach_count': 0,
        'area_counts': {},
        'placement_counts': {},
        'spent_total_paise': 0,
        'spent_daily_paise': 0,
        'created_by': g.user_id,
        'updated_by': g.user_id,
        'created_at': ts,
        'updated_at': ts,
        'deleted_at': None,
    }

    @firestore.transactional
    def create(tx):
        tx.create(ref, data)

    create(db().transaction())
    return jsonify({**data, 'uid': ref.id}), 201


@advertisements_bp.put('/vendor/advertisements/<advertisement_id>')
@require_role('vendor')
def update_vendor_advertisement(advertisement_id):
    payload = _payload()
    allowed = FIELDS - {'is_paused', 'vendor_id', 'shop_id'}
    if set(payload) - (allowed | {'revision'}) or not (set(payload) & allowed):
        raise KhataError('Supply revision and advertisement fields to update')
    revision = _revision(payload)
    ref = doc(ADVERTISEMENTS, _id(advertisement_id, 'advertisement_id'))

    @firestore.transactional
    def update(tx):
        snapshot = ref.get(transaction=tx)
        data = snapshot.to_dict() or {}
        if not snapshot.exists or data.get('deleted_at'):
            raise KhataError('Advertisement not found', 404)
        if data.get('creator_id') != g.user_id:
            raise KhataError('Not your advertisement', 403)
        if data.get('revision') != revision:
            raise KhataError('Advertisement changed; review the latest revision', 409)
        content = _content({
            **data,
            **{k: v for k, v in payload.items() if k in allowed},
            'vendor_id': g.user_id,
            'shop_id': g.user_id,
            'is_active': True,
        })
        ts = now_iso()
        changes = {
            **content,
            'approval_status': 'pending_approval',
            'rejection_reason': None,
            'revision': revision + 1,
            'updated_at': ts,
            'updated_by': g.user_id,
        }
        tx.update(ref, changes)
        return {**data, **changes, 'uid': ref.id}

    if 'linked_promotion_id' in payload and payload.get('linked_promotion_id'):
        _validate_linked_promotion(payload['linked_promotion_id'], owner_id=g.user_id)
    return jsonify(update(db().transaction()))
