"""Admin-managed global advertisements, separate from vendor promotions.

The authenticated feed returns one scheduled advertisement. Session display
frequency belongs to the client; no customer identifiers or impressions persist.
"""
from datetime import datetime, timezone
import hashlib

from firebase_admin import firestore
from flask import Blueprint, g, jsonify, request
from google.cloud.firestore_v1.base_query import FieldFilter

from auth_utils import require_role
from db import AUDIT_LOGS, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from notification_delivery import deliver_push, notification_data
from routes.khata import KhataError, _khata_error, _payload
from routes.promotions import PromotionError, _date, _id, _image, _text

advertisements_bp = Blueprint('advertisements', __name__)
advertisements_bp.register_error_handler(KhataError, _khata_error)
advertisements_bp.register_error_handler(PromotionError, lambda error: (jsonify({'detail': error.detail}), error.status))
ADVERTISEMENTS = 'advertisements'
ADVERTISEMENT_EVENTS = 'advertisement_events'
ADVERTISEMENT_USER_STATE = 'advertisement_user_state'
FIELDS = {
    'title', 'body', 'image_url', 'starts_at', 'ends_at', 'is_active', 'priority',
    'target_audience', 'placement', 'hourly_cap', 'daily_cap', 'is_paused',
}
PUBLIC_FIELDS = {
    'uid', 'title', 'body', 'image_url', 'starts_at', 'ends_at', 'priority', 'revision',
    'target_audience', 'placement', 'hourly_cap', 'daily_cap', 'is_paused',
    'creator_role', 'approval_status',
}
_AUDIENCES = {'customer', 'vendor', 'all'}
_PLACEMENTS = {'home_popup', 'home_banner'}


def _admin(tx):
    snapshot = doc(USERS, g.user_id).get(transaction=tx)
    account = snapshot.to_dict() or {}
    if not snapshot.exists or account.get('is_suspended') or account.get('role') not in {'admin', 'super_admin'}:
        raise KhataError('Current administrator permissions required', 403)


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
    image = _image(payload.get('image_url'))
    if image is None:
        raise KhataError('An advertisement image is required')
    audience = (payload.get('target_audience') or 'customer').strip().lower()
    if audience not in _AUDIENCES:
        raise KhataError('target_audience must be customer, vendor, or all')
    placement = (payload.get('placement') or 'home_popup').strip().lower()
    if placement not in _PLACEMENTS:
        raise KhataError('placement must be home_popup or home_banner')
    hourly_cap = payload.get('hourly_cap')
    if hourly_cap is not None and (type(hourly_cap) is not int or not 1 <= hourly_cap <= 1000):
        raise KhataError('hourly_cap must be an integer between 1 and 1000')
    daily_cap = payload.get('daily_cap')
    if daily_cap is not None and (type(daily_cap) is not int or not 1 <= daily_cap <= 10000):
        raise KhataError('daily_cap must be an integer between 1 and 10000')
    is_paused = payload.get('is_paused', False)
    if type(is_paused) is not bool:
        raise KhataError('is_paused must be true or false')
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
        'hourly_cap': hourly_cap,
        'daily_cap': daily_cap,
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
    return now.strftime('%Y-%m-%dT%H'), now.strftime('%Y-%m-%d')


@advertisements_bp.get('/advertisements/active')
@require_role('customer', 'vendor', 'service')
def active_advertisement():
    now = datetime.now(timezone.utc)
    audience = _resolve_audience()
    hour_bucket, day_bucket = _buckets(now)
    state_snap = doc(ADVERTISEMENT_USER_STATE, f'{g.user_id}__{audience}').get()
    state = state_snap.to_dict() or {} if state_snap.exists else {}
    hour_counts = state.get('hour_counts') if state.get('hour_bucket') == hour_bucket else {}
    day_counts = state.get('day_counts') if state.get('day_bucket') == day_bucket else {}
    hour_counts = hour_counts if isinstance(hour_counts, dict) else {}
    day_counts = day_counts if isinstance(day_counts, dict) else {}
    last_ad_id = state.get('last_ad_id')

    candidates = []
    for snapshot in col(ADVERTISEMENTS).stream():
        data = to_dict(snapshot)
        if data.get('is_active') is not True or data.get('is_paused') is True or data.get('deleted_at'):
            continue
        approval = data.get('approval_status')
        if approval is not None and approval != 'approved':
            continue
        try:
            # Validate persisted data too: malformed legacy/admin records never
            # become a broken popup or an unsafe image URL in the active feed.
            value = _content(data)
            if not _date(value['starts_at'], 'starts_at') <= now < _date(value['ends_at'], 'ends_at'):
                continue
            if type(data.get('revision')) is not int or data['revision'] < 1:
                continue
        except (KhataError, PromotionError):
            continue
        if value['target_audience'] not in {'all', audience}:
            continue
        h_cap = value.get('hourly_cap')
        d_cap = value.get('daily_cap')
        if h_cap is not None and int(hour_counts.get(snapshot.id) or 0) >= h_cap:
            continue
        if d_cap is not None and int(day_counts.get(snapshot.id) or 0) >= d_cap:
            continue
        merged = {**data, **value}
        creator_rank = 1 if merged.get('creator_role') == 'vendor' else 0
        candidates.append((creator_rank, -value['priority'], snapshot.id, {key: merged.get(key) for key in PUBLIC_FIELDS}))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    if not candidates:
        return jsonify(None)
    ordered = [item[3] for item in candidates]
    if last_ad_id and len(ordered) > 1:
        ids = [ad['uid'] for ad in ordered]
        if last_ad_id in ids:
            idx = ids.index(last_ad_id)
            return jsonify(ordered[(idx + 1) % len(ordered)])
    return jsonify(ordered[0])


@advertisements_bp.post('/advertisements/<advertisement_id>/events')
@require_role('customer', 'vendor', 'service')
def record_advertisement_event(advertisement_id):
    payload = _payload()
    event_type = (payload.get('event') or '').strip().lower()
    if event_type not in {'displayed', 'clicked', 'dismissed'}:
        raise KhataError('event must be displayed, clicked, or dismissed')
    idem_key = (request.headers.get('Idempotency-Key') or payload.get('idempotency_key') or '').strip()
    if not idem_key or len(idem_key) > 200:
        raise KhataError('idempotency_key is required')
    ad_id = _id(advertisement_id, 'advertisement_id')
    ws = (payload.get('workspace') or '').strip().lower()
    audience = ws if ws in {'customer', 'vendor'} else ('vendor' if getattr(g, 'user_role', '') == 'vendor' else 'customer')
    ev_hash = hashlib.sha256(f'{g.user_id}:{ad_id}:{idem_key}'.encode('utf-8')).hexdigest()[:32]
    ev_ref = doc(ADVERTISEMENT_EVENTS, f'adev_{ev_hash}')
    ad_ref = doc(ADVERTISEMENTS, ad_id)
    state_ref = doc(ADVERTISEMENT_USER_STATE, f'{g.user_id}__{audience}')
    now = datetime.now(timezone.utc)
    hour_bucket, day_bucket = _buckets(now)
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
            state_snap = state_ref.get(transaction=tx)
            state = state_snap.to_dict() or {} if state_snap.exists else {}
            h_counts = dict(state.get('hour_counts') or {}) if state.get('hour_bucket') == hour_bucket else {}
            d_counts = dict(state.get('day_counts') or {}) if state.get('day_bucket') == day_bucket else {}
            h_val = int(h_counts.get(ad_id) or 0)
            d_val = int(d_counts.get(ad_id) or 0)
            h_cap = ad.get('hourly_cap')
            d_cap = ad.get('daily_cap')
            if isinstance(h_cap, int) and h_val >= h_cap:
                raise KhataError('Advertisement hourly frequency cap reached', 429)
            if isinstance(d_cap, int) and d_val >= d_cap:
                raise KhataError('Advertisement daily frequency cap reached', 429)
            h_counts[ad_id] = h_val + 1
            d_counts[ad_id] = d_val + 1
            tx.set(state_ref, {
                'user_id': g.user_id,
                'audience': audience,
                'last_ad_id': ad_id,
                'hour_bucket': hour_bucket,
                'hour_counts': h_counts,
                'day_bucket': day_bucket,
                'day_counts': d_counts,
                'updated_at': ts,
            })
            tx.update(ad_ref, {'impression_count': int(ad.get('impression_count') or 0) + 1, 'updated_at': ts})
        elif event_type == 'clicked':
            tx.update(ad_ref, {'click_count': int(ad.get('click_count') or 0) + 1, 'updated_at': ts})
        elif event_type == 'dismissed':
            tx.update(ad_ref, {'dismiss_count': int(ad.get('dismiss_count') or 0) + 1, 'updated_at': ts})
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


@advertisements_bp.get('/admin/advertisements')
@require_role('admin', 'super_admin')
def list_advertisements():
    values = [to_dict(snapshot) for snapshot in col(ADVERTISEMENTS).stream()
              if not (snapshot.to_dict() or {}).get('deleted_at')]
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
        for snap in col(USERS).where(filter=FieldFilter('role', '==', role_name)).stream():
            u = snap.to_dict() or {}
            if u.get('is_suspended') or u.get('notifications_enabled') is False or u.get('promotion_notifications_enabled') is False:
                continue
            notif_id = f'cust_ad_{ad_id}_{revision}_{snap.id}'
            notif_ref = doc(NOTIFICATIONS, notif_id)
            if notif_ref.get().exists:
                continue
            event = {
                **notification_data(snap.id, 'advertisement', title, body, ad_id, workspace_type=role_name),
                'advertisement_id': ad_id,
                'image_url': data.get('image_url'),
            }
            pending_writes.append((notif_ref, event))
            events.append(event)
            if len(events) >= 200:
                break
        if len(events) >= 200:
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
            'click_count': 0,
            'dismiss_count': 0,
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


@advertisements_bp.post('/vendor/advertisements')
@require_role('vendor')
def create_vendor_advertisement():
    payload = _payload()
    allowed = FIELDS - {'is_paused'}
    if set(payload) - allowed:
        raise KhataError('Unsupported advertisement fields')
    content = _content({**payload, 'is_active': True, 'target_audience': payload.get('target_audience') or 'customer'})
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
        'click_count': 0,
        'dismiss_count': 0,
        'created_by': g.user_id,
        'updated_by': g.user_id,
        'created_at': ts,
        'updated_at': ts,
        'deleted_at': None,
    }
    ref.set(data)
    return jsonify({**data, 'uid': ref.id}), 201


@advertisements_bp.put('/vendor/advertisements/<advertisement_id>')
@require_role('vendor')
def update_vendor_advertisement(advertisement_id):
    payload = _payload()
    allowed = FIELDS - {'is_paused'}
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
        content = _content({**data, **{k: v for k, v in payload.items() if k in allowed}, 'is_active': True})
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

    return jsonify(update(db().transaction()))
