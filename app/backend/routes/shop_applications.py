"""Customer shop applications with revision-checked administrative approval."""
import math
import re
from firebase_admin import firestore
from flask import Blueprint, g, jsonify

from auth_utils import build_audit_record, require_auth, require_role
from db import AUDIT_LOGS, CITIES, NOTIFICATIONS, USERS, col, db, doc, now_iso, to_dict
from notification_delivery import deliver_push, notification_data
from routes.khata import KhataError, _identifier, _khata_error, _payload, _text
import subscription_service as subscriptions
from routes.subscriptions import subscription_error

shop_applications_bp = Blueprint('shop_applications', __name__)
shop_applications_bp.register_error_handler(KhataError, _khata_error)
shop_applications_bp.register_error_handler(subscriptions.SubscriptionError, subscription_error)
APPLICATIONS = 'shop_applications'

FIELDS = {
    'shop_name', 'address', 'phone', 'city_id',
    'latitude', 'longitude', 'locality', 'location_address', 'accuracy',
    'shop_type', 'category', 'business_type', 'description', 'business_reg_id', 'gstin',
    'owner_name', 'applicant_name', 'country_code', 'email', 'alt_phone',
    'country', 'country_iso', 'state', 'district', 'taluk', 'city', 'street', 'building', 'landmark', 'postal_code',
    'location_source', 'location_captured_at', 'location_confirmed',
    'opening_time', 'closing_time', 'working_days', 'delivery_available', 'pickup_available', 'delivery_radius_km',
    'customer_phone', 'operational_notes'
}


def _haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (math.sin(d_lat / 2) ** 2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(d_lon / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r * c


def _account(tx, identifier, roles):
    snapshot = doc(USERS, identifier).get(transaction=tx)
    account = snapshot.to_dict() or {}
    if not snapshot.exists or account.get('is_suspended') or account.get('role') not in roles:
        raise KhataError('Current account permissions required', 403)
    return account


def _validate_phone(phone_str):
    cleaned = re.sub(r'[\s\-\(\)]', '', phone_str)
    if not re.match(r'^\+?[0-9]{5,20}$', cleaned):
        raise KhataError('Invalid phone number format', 422)
    return phone_str.strip()


def _validate_email(email_str):
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email_str.strip()):
        raise KhataError('Invalid email format', 422)
    return email_str.strip().lower()


def _content(payload):
    if not isinstance(payload, dict) or (set(payload) - FIELDS):
        raise KhataError('Invalid shop application parameters', 422)
    result = {}

    # Core required fields
    for field, limit in (('shop_name', 200), ('address', 1000), ('phone', 40)):
        if field not in payload or payload[field] is None:
            raise KhataError(f'{field.replace("_", " ").capitalize()} is required', 422)
        val = _text(payload[field], field, limit)
        if not val:
            raise KhataError(f'{field.replace("_", " ").capitalize()} is required', 422)
        if field == 'phone':
            val = _validate_phone(val)
        result[field] = val

    # Shop & Business details
    if 'shop_type' in payload and payload['shop_type'] is not None:
        result['shop_type'] = _text(payload['shop_type'], 'shop_type', 100)
    elif 'category' in payload and payload['category'] is not None:
        result['shop_type'] = _text(payload['category'], 'category', 100)
    if 'category' in payload and payload['category'] is not None:
        result['category'] = _text(payload['category'], 'category', 100)

    if 'business_type' in payload and payload['business_type'] is not None:
        result['business_type'] = _text(payload['business_type'], 'business_type', 100)
    if 'description' in payload and payload['description'] is not None:
        result['description'] = _text(payload['description'], 'description', 1000)
    if 'business_reg_id' in payload and payload['business_reg_id'] is not None:
        result['business_reg_id'] = _text(payload['business_reg_id'], 'business_reg_id', 100)
    if 'gstin' in payload and payload['gstin'] is not None:
        result['gstin'] = _text(payload['gstin'], 'gstin', 20)

    # Owner details
    if 'owner_name' in payload and payload['owner_name'] is not None:
        result['owner_name'] = _text(payload['owner_name'], 'owner_name', 200)
    if 'applicant_name' in payload and payload['applicant_name'] is not None:
        result['applicant_name'] = _text(payload['applicant_name'], 'applicant_name', 200)
    if 'country_code' in payload and payload['country_code'] is not None:
        result['country_code'] = _text(payload['country_code'], 'country_code', 10)
    if 'email' in payload and payload['email'] is not None and str(payload['email']).strip():
        result['email'] = _validate_email(str(payload['email']))
    if 'alt_phone' in payload and payload['alt_phone'] is not None and str(payload['alt_phone']).strip():
        result['alt_phone'] = _validate_phone(str(payload['alt_phone']))

    # Global structured address
    if 'country' in payload and payload['country'] is not None:
        result['country'] = _text(payload['country'], 'country', 100)
    if 'country_iso' in payload and payload['country_iso'] is not None:
        iso = str(payload['country_iso']).strip().upper()
        if not re.match(r'^[A-Z]{2}$', iso):
            raise KhataError('Invalid country ISO code (must be 2 uppercase letters)', 422)
        result['country_iso'] = iso
    for addr_field in ('state', 'district', 'taluk', 'city', 'street', 'building', 'landmark'):
        if addr_field in payload and payload[addr_field] is not None:
            result[addr_field] = _text(payload[addr_field], addr_field, 200)
    if 'postal_code' in payload and payload['postal_code'] is not None:
        result['postal_code'] = _text(payload['postal_code'], 'postal_code', 20)

    # GPS coordinates validation
    has_coords = ('latitude' in payload and 'longitude' in payload and
                  payload['latitude'] is not None and payload['longitude'] is not None)
    has_city = 'city_id' in payload and payload['city_id'] is not None

    if not has_coords and not has_city:
        raise KhataError('Shop location (GPS coordinates or valid city) is required', 422)

    if has_coords:
        lat = payload['latitude']
        lng = payload['longitude']
        if not isinstance(lat, (int, float)) or isinstance(lat, bool) or not math.isfinite(lat) or not (-90.0 <= lat <= 90.0):
            raise KhataError('Latitude must be a valid number between -90 and 90', 422)
        if not isinstance(lng, (int, float)) or isinstance(lng, bool) or not math.isfinite(lng) or not (-180.0 <= lng <= 180.0):
            raise KhataError('Longitude must be a valid number between -180 and 180', 422)
        result['latitude'] = float(lat)
        result['longitude'] = float(lng)
        if 'locality' in payload and payload['locality'] is not None:
            result['locality'] = _text(payload['locality'], 'locality', 200)
        if 'location_address' in payload and payload['location_address'] is not None:
            result['location_address'] = _text(payload['location_address'], 'location_address', 500)
        if 'accuracy' in payload and payload['accuracy'] is not None:
            acc = payload['accuracy']
            if isinstance(acc, (int, float)) and not isinstance(acc, bool) and math.isfinite(acc) and acc >= 0:
                result['accuracy'] = float(acc)
        if 'location_source' in payload and payload['location_source'] is not None:
            src = _text(payload['location_source'], 'location_source', 50)
            if src not in {'gps_device', 'map_pin_confirmed', 'manual_confirmed', 'device_gps'}:
                raise KhataError('Invalid location source', 422)
            result['location_source'] = src
        else:
            result['location_source'] = 'gps_device'
        if 'location_captured_at' in payload and payload['location_captured_at'] is not None:
            result['location_captured_at'] = _text(payload['location_captured_at'], 'location_captured_at', 50)
        if 'location_confirmed' in payload:
            confirmed = payload['location_confirmed']
            if not isinstance(confirmed, bool):
                raise KhataError('location_confirmed must be a boolean', 422)
            if not confirmed:
                raise KhataError('Shop location must be confirmed', 422)
            result['location_confirmed'] = True
        else:
            result['location_confirmed'] = True

    if has_city:
        result['city_id'] = _identifier(payload['city_id'], 'city_id')

    # Business operations
    for op_time in ('opening_time', 'closing_time'):
        if op_time in payload and payload[op_time] is not None:
            result[op_time] = _text(payload[op_time], op_time, 20)
    if 'working_days' in payload and payload['working_days'] is not None:
        days = payload['working_days']
        if isinstance(days, list):
            result['working_days'] = [str(d)[:10] for d in days[:7]]
        elif isinstance(days, str):
            result['working_days'] = [d.strip() for d in days.split(',')[:7]]
    for bool_field in ('delivery_available', 'pickup_available'):
        if bool_field in payload and payload[bool_field] is not None:
            result[bool_field] = bool(payload[bool_field])
    if 'delivery_radius_km' in payload and payload['delivery_radius_km'] is not None:
        rad = payload['delivery_radius_km']
        if isinstance(rad, (int, float)) and not isinstance(rad, bool) and math.isfinite(rad) and rad >= 0:
            result['delivery_radius_km'] = float(rad)
    if 'customer_phone' in payload and payload['customer_phone'] is not None and str(payload['customer_phone']).strip():
        result['customer_phone'] = _validate_phone(str(payload['customer_phone']))
    if 'operational_notes' in payload and payload['operational_notes'] is not None:
        result['operational_notes'] = _text(payload['operational_notes'], 'operational_notes', 1000)

    return result


@shop_applications_bp.get('/shop-applications/mine')
@require_auth
def mine():
    snapshot = doc(APPLICATIONS, g.user_id).get()
    return jsonify(to_dict(snapshot) if snapshot.exists else None)


@shop_applications_bp.post('/shop-applications')
@require_role('customer', 'vendor')
def apply():
    content = _content(_payload())
    ref = doc(APPLICATIONS, g.user_id)
    audit_ref = col(AUDIT_LOGS).document()

    @firestore.transactional
    def submit(tx):
        account = _account(tx, g.user_id, {'customer', 'vendor'})
        snap = ref.get(transaction=tx)
        existing = snap.to_dict() or {}
        if account['role'] == 'vendor':
            if existing.get('status') == 'approved':
                return {**existing, 'uid': ref.id}, 200
            raise KhataError('This account already has a shop', 409)
        if existing.get('status') == 'pending':
            if all(existing.get(field) == value for field, value in content.items()):
                return {**existing, 'uid': ref.id}, 200
            raise KhataError('An application is already awaiting review', 409)
        if existing and existing.get('status') != 'rejected':
            raise KhataError('Application requires administrative reconciliation', 409)

        # Service area and coverage resolution (Global Registration Principle)
        if 'latitude' in content and 'longitude' in content:
            lat = content['latitude']
            lng = content['longitude']
            active_cities = []
            for city_snap in col(CITIES).stream():
                c_data = to_dict(city_snap)
                if c_data.get('is_active') is False:
                    continue
                c_lat = c_data.get('latitude')
                c_lng = c_data.get('longitude')
                if c_lat is not None and c_lng is not None:
                    radius = float(c_data.get('radius_km') or 50.0)
                    dist = _haversine_km(lat, lng, float(c_lat), float(c_lng))
                    if dist <= radius:
                        active_cities.append((city_snap.id, c_data, dist))
            if active_cities:
                active_cities.sort(key=lambda x: x[2])
                matched = active_cities[0]
                content['city_id'] = matched[0]
                content['service_area_name'] = matched[1].get('name')
                content['service_area_distance_km'] = round(matched[2], 2)
                content['coverage_status'] = 'covered'
            else:
                # Global registration principle: Accept outside active service areas with coverage_pending
                content['coverage_status'] = 'coverage_pending'
                content['service_area_name'] = None
                content['service_area_distance_km'] = None
        elif 'city_id' in content:
            city = doc(CITIES, content['city_id']).get(transaction=tx)
            if city.exists and (city.to_dict() or {}).get('is_active') is not False:
                content['coverage_status'] = 'covered'
                content['service_area_name'] = (city.to_dict() or {}).get('name')
            else:
                content['coverage_status'] = 'coverage_pending'
                content['service_area_name'] = None

        timestamp = now_iso()
        data = {**content, 'applicant_id': g.user_id, 'status': 'pending',
                'revision': existing.get('revision', 0) + 1, 'reason': None,
                'reviewed_by': None, 'reviewed_at': None,
                'created_at': existing.get('created_at') or timestamp, 'updated_at': timestamp}
        tx.set(ref, data)
        tx.set(audit_ref, {'action': 'shop_application_submitted', 'actor_id': g.user_id,
                          'application_id': ref.id, 'revision': data['revision'], 'created_at': timestamp})
        return {**data, 'uid': ref.id}, 201

    body, status = submit(db().transaction())
    return jsonify(body), status


@shop_applications_bp.get('/admin/shop-applications')
@require_role('admin', 'super_admin')
def applications():
    items = [to_dict(snapshot) for snapshot in col(APPLICATIONS).stream()]
    user_cache = {}
    for item in items:
        app_id = item.get('applicant_id') or item.get('uid')
        if app_id and (not item.get('applicant_name') or not item.get('applicant_email')):
            if app_id not in user_cache:
                u_snap = doc(USERS, app_id).get()
                user_cache[app_id] = u_snap.to_dict() or {} if u_snap.exists else {}
            u_data = user_cache[app_id]
            if not item.get('applicant_name'):
                item['applicant_name'] = u_data.get('full_name') or u_data.get('username') or u_data.get('name') or ''
            if not item.get('applicant_email'):
                item['applicant_email'] = u_data.get('email') or ''
            if not item.get('phone') and u_data.get('phone'):
                item['phone'] = u_data.get('phone')
    items.sort(key=lambda value: value.get('updated_at') or '', reverse=True)
    return jsonify(items)


@shop_applications_bp.post('/admin/shop-applications/<application_id>/decision')
@require_role('admin', 'super_admin')
def decide(application_id):
    payload = _payload()
    if set(payload) - {'decision', 'reason', 'revision'}:
        raise KhataError('Supply decision, reason and revision only')
    decision = payload.get('decision')
    if not isinstance(decision, str) or decision not in {'approved', 'rejected'}:
        raise KhataError('Decision must be approved or rejected')
    revision = payload.get('revision')
    if type(revision) is not int or revision < 1:
        raise KhataError('A positive reviewed revision is required')
    reason = _text(payload.get('reason'), 'reason', 500)
    if decision == 'rejected' and not reason:
        raise KhataError('A rejection reason is required')
    applicant_id = _identifier(application_id, 'application_id')
    ref = doc(APPLICATIONS, applicant_id)
    user_ref = doc(USERS, applicant_id)
    audit_ref = col(AUDIT_LOGS).document()
    notification_ref = col(NOTIFICATIONS).document()

    @firestore.transactional
    def review(tx):
        actor_account = _account(tx, g.user_id, {'admin', 'super_admin'})
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise KhataError('Application not found', 404)
        application = snap.to_dict() or {}
        applicant = _account(tx, applicant_id, {'customer', 'vendor'})
        if application.get('applicant_id') != applicant_id:
            raise KhataError('Application applicant mismatch', 409)
        if application.get('revision') != revision:
            raise KhataError('Application changed; review the latest revision', 409)
        if application.get('status') != 'pending':
            if (application.get('status') == decision and application.get('reason') == (reason or None)
                    and application.get('reviewed_by') == g.user_id):
                return {**application, 'uid': ref.id}, None
            raise KhataError('Application has already been reviewed', 409)
        if applicant.get('role') != 'customer':
            raise KhataError('Applicant is no longer a customer', 409)

        # Only check city active status if coverage was claimed to be covered and city_id exists
        coverage_status = application.get('coverage_status', 'coverage_pending')
        if decision == 'approved' and coverage_status == 'covered' and application.get('city_id'):
            city = doc(CITIES, _identifier(application.get('city_id'), 'city_id')).get(transaction=tx)
            if not city.exists or (city.to_dict() or {}).get('is_active') is False:
                coverage_status = 'coverage_pending'

        activate_subscription = subscriptions.vendor_activation_plan(tx, applicant_id, g.user_id, lookup=doc) if decision == 'approved' else (lambda: None)
        timestamp = now_iso()
        changes = {'status': decision, 'reason': reason or None, 'reviewed_by': g.user_id,
                   'reviewed_at': timestamp, 'updated_at': timestamp, 'coverage_status': coverage_status}
        tx.set(ref, changes, merge=True)
        if decision == 'approved':
            vendor_profile = {
                'role': 'vendor',
                'shop_name': application['shop_name'],
                'shop_address': application['address'],
                'phone': application['phone'],
                'city_id': application.get('city_id'),
                'coverage_status': coverage_status,
                'shop_approval_status': 'approved',
                'updated_at': timestamp,
            }
            for opt_field in ('country', 'country_iso', 'state', 'district', 'taluk', 'city', 'locality',
                              'street', 'building', 'landmark', 'postal_code', 'latitude', 'longitude',
                              'accuracy', 'category', 'shop_type', 'business_type', 'description',
                              'opening_time', 'closing_time', 'working_days', 'delivery_available',
                              'pickup_available', 'delivery_radius_km'):
                if application.get(opt_field) is not None:
                    vendor_profile[opt_field] = application[opt_field]
            tx.set(user_ref, vendor_profile, merge=True)
        activate_subscription()
        tx.set(
            audit_ref,
            build_audit_record(
                g.user_id,
                actor_account.get('email') or '',
                'shop_application_' + decision,
                ref.id,
                'shop_application',
                actor_role=actor_account.get('role') or 'admin',
                actor_name=actor_account.get('full_name') or actor_account.get('email') or g.user_id,
                target_name=application.get('shop_name') or ref.id,
                summary=f"Shop application {decision}: {application.get('shop_name') or ref.id}",
                reason=reason or None,
                before={'status': application.get('status'), 'revision': revision},
                after={'status': decision, 'revision': revision},
                metadata={'application_id': ref.id, 'revision': revision},
            ),
        )
        event = notification_data(applicant_id, 'shop_application_' + decision,
                                  'Shop application ' + decision,
                                  'Your shop application was ' + decision + '.', applicant_id)
        tx.set(notification_ref, event)
        return {**application, **changes, 'uid': ref.id}, event

    body, event = review(db().transaction())
    deliver_push(event, lookup=doc)
    return jsonify(body)
