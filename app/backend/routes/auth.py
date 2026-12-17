"""`/auth/*` endpoints consumed by `AuthRemoteDataSource` (Flutter)."""

import hashlib
import hmac
import secrets
import json
import logging
import os
import random
import re
import smtplib
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from flask import Blueprint, g, jsonify, request
from firebase_admin import auth as firebase_auth
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud import firestore

from auth_utils import create_token, hash_password, require_auth, verify_password
from db import USERS, col, doc, db, now_iso, safe_delete_fields, to_dict

auth_bp = Blueprint("auth", __name__)
log = logging.getLogger(__name__)

@auth_bp.before_request
def _validate_auth_json():
    if request.method != "POST":
        return None
    payload = request.get_json(silent=True)
    if payload is None:
        return None
    if not isinstance(payload, dict):
        return jsonify({"detail": "JSON object required"}), 422
    fields = {"email", "username", "password", "new_password", "full_name",
              "role", "phone", "city_id", "otp", "id_token", "registration_proof",
              "terms_version", "privacy_version", "terms_consented_at"}
    if any(value is not None and (not isinstance(value, str) or len(value) > 4096)
           for key, value in payload.items() if key in fields):
        return jsonify({"detail": "Authentication fields must be strings"}), 422
    return None


_ALLOWED_ROLES = {"customer", "vendor", "service"}
_OTP_TTL_MINUTES = int(os.getenv("AUTH_OTP_TTL_MINUTES", "10"))


def _find_user_by_email(email: str):
    email = (email or "").strip().lower()
    if not email:
        return None
    query = (
        col(USERS)
        .where(filter=FieldFilter("email", "==", email))
        .limit(1)
        .stream()
    )
    return next(iter(query), None)


def _find_user_by_username(username: str):
    username = (username or "").strip().lower()
    if not username:
        return None
    query = (
        col(USERS)
        .where(filter=FieldFilter("username", "==", username))
        .limit(1)
        .stream()
    )
    return next(iter(query), None)


def _find_user_by_phone(phone: str):
    raw = (phone or "").strip()
    if not raw:
        return None
    # Try exact match first
    query = col(USERS).where(filter=FieldFilter("phone", "==", raw)).limit(1).stream()
    match = next(iter(query), None)
    if match is not None:
        return match

    # Try normalized variants (+91, without spaces, 10-digit)
    digits = re.sub(r"\D", "", raw)
    if digits:
        candidates = [digits]
        if len(digits) == 10:
            candidates.extend([f"+91{digits}", f"91{digits}", f"+{digits}"])
        elif len(digits) > 10 and digits.startswith("91") and len(digits) == 12:
            ten = digits[2:]
            candidates.extend([ten, f"+91{ten}", f"+{digits}"])
        elif not raw.startswith("+"):
            candidates.append(f"+{digits}")

        for cand in candidates:
            if cand != raw:
                q = col(USERS).where(filter=FieldFilter("phone", "==", cand)).limit(1).stream()
                m = next(iter(q), None)
                if m is not None:
                    return m
    return None


def _normalize_role(role: str) -> str:
    role = (role or "customer").strip().lower()
    if role in {"shopowner", "shopkeeper"}:
        return "vendor"
    return role if role in _ALLOWED_ROLES else "customer"



class RegistrationError(ValueError):
    def __init__(self, detail, status=422, field=None):
        self.detail, self.status, self.field = detail, status, field
        super().__init__(detail)


@auth_bp.errorhandler(RegistrationError)
def _registration_error(error):
    return jsonify({"detail": error.detail}), error.status


def _registration_email(value):
    if not isinstance(value, str):
        raise RegistrationError("A valid email is required")
    email = value.strip().lower()
    if len(email) > 254 or email.count("@") != 1:
        raise RegistrationError("A valid email is required")
    local, domain = email.split("@")
    if (not 1 <= len(local) <= 64 or local.startswith(".") or local.endswith(".") or ".." in local
        or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+", local)
        or len(domain) > 253 or "." not in domain):
        raise RegistrationError("A valid email is required")
    labels = domain.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        raise RegistrationError("A valid email is required")
    if len(labels[-1]) < 2:
        raise RegistrationError("A valid email is required")
    return email


def _registration_username(value, email):
    if value in (None, ""):
        username = re.sub(r"[^a-z0-9_.-]", "_", email.split("@", 1)[0])
        if len(username) < 3:
            username += "_user"
    elif isinstance(value, str):
        username = value.strip().lower()
    else:
        raise RegistrationError("username must be text")
    if not re.fullmatch(r"[a-z0-9_.-]{3,64}", username) or not any(char.isalnum() for char in username):
        raise RegistrationError("username must contain 3 to 64 letters, numbers, dots, hyphens or underscores")
    return username


def _registration_text(value, field, maximum):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > maximum:
        raise RegistrationError(f"{field} must be text of at most {maximum} characters")
    return value.strip()


def _identifier_reservation(field, value):
    return doc("auth_identifiers", field + "_" + hashlib.sha256(value.encode()).hexdigest())


def _create_account_atomic(data, *, requires_otp=False, registration_proof=None):
    """Reserve unique identifiers and consume signup OTP with the new account.

    Legacy users are queried without rewriting them. Reservation documents also
    protect concurrent empty-query results, including Google signup. Stale
    reservations can be reused after their account is deleted or identifier is
    changed by a separately authorized administrative operation.
    """
    ref = col(USERS).document()
    reservations = [(field, data[field], _identifier_reservation(field, data[field])) for field in ("email", "username")]
    otp_ref = _otp_ref(data["email"]) if requires_otp else None

    @firestore.transactional
    def create(tx):
        reserved = [(field, value, reservation, reservation.get(transaction=tx)) for field, value, reservation in reservations]
        existing = [(field, list(tx.get(col(USERS).where(filter=FieldFilter(field, "==", value)))))
                    for field, value, _ in reservations]
        owners = []
        for field, value, _, snap in reserved:
            if not snap.exists:
                continue
            owner_id = (snap.to_dict() or {}).get("user_id")
            if not isinstance(owner_id, str) or not owner_id or "/" in owner_id:
                raise RegistrationError("Account identifier reservation needs reconciliation", 409)
            owners.append((field, value, doc(USERS, owner_id).get(transaction=tx)))
        otp_snapshot = otp_ref.get(transaction=tx) if otp_ref else None
        for field, matches in existing:
            if matches:
                raise RegistrationError(f"{field.title()} already registered", field=field)
        for field, value, owner in owners:
            if owner.exists and (owner.to_dict() or {}).get(field) == value:
                raise RegistrationError(f"{field.title()} already registered", field=field)
        if otp_ref:
            otp_data = otp_snapshot.to_dict() or {}
            expires = _parse_iso(otp_data.get("expires_at"))
            if (not otp_snapshot.exists or otp_data.get("verified") is not True or expires is None or expires <= _utcnow()
                or otp_data.get("purpose") != "registration" or otp_data.get("email") != data["email"]
                or not isinstance(registration_proof, str) or not registration_proof
                or not hmac.compare_digest(otp_data.get("proof_hash") or "", hashlib.sha256(registration_proof.encode()).hexdigest())):
                raise RegistrationError("Please verify OTP before registering", 400)
        from subscription_service import vendor_activation_plan
        activate_subscription = vendor_activation_plan(tx, ref.id, ref.id, lookup=doc) if data.get("role") == "vendor" else (lambda: None)
        timestamp = now_iso()
        created = {**data, "created_at": timestamp, "updated_at": timestamp}
        tx.set(ref, created)
        activate_subscription()
        for field, value, reservation in reservations:
            tx.set(reservation, {"kind": field, "value": value, "user_id": ref.id, "created_at": timestamp})
        if otp_ref:
            tx.delete(otp_ref)
        return {**created, "uid": ref.id}
    return create(db().transaction())

def _otp_ref(email: str):
    key = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return col("auth_otps").document(key)


def _password_reset_otp_ref(email: str):
    key = hashlib.sha256(
        f"password-reset:{email.strip().lower()}".encode()
    ).hexdigest()
    return col("auth_otps").document(key)


def _check_otp(ref, otp, *, purpose=None, mark_verified=False, proof_hash=None):
    @firestore.transactional
    def verify(tx):
        snap = ref.get(transaction=tx)
        data = snap.to_dict() or {}
        if not snap.exists or (purpose and data.get("purpose") != purpose):
            return None, "Invalid or expired OTP", 400
        expires = _parse_iso(data.get("expires_at"))
        if expires is None or (expires <= _utcnow() if purpose == "registration" else expires < _utcnow()):
            tx.delete(ref)
            return None, "OTP expired", 400
        attempts = int(data.get("failed_attempts") or 0)
        if attempts >= 5:
            return None, "Too many OTP attempts; request a new code", 429
        if not verify_password(otp, data.get("otp_hash") or ""):
            tx.update(ref, {"failed_attempts": attempts + 1})
            return None, "Invalid OTP", 400
        if mark_verified:
            tx.update(ref, {"verified": True, "verified_at": now_iso(), **({"proof_hash": proof_hash} if proof_hash else {})})
        return data, None, 200
    return verify(db().transaction())


def _save_otp(ref, data):
    @firestore.transactional
    def save(tx):
        snap = ref.get(transaction=tx)
        previous = snap.to_dict() or {}
        created = _parse_iso(previous.get("created_at"))
        if created and (_utcnow() - created).total_seconds() < 60:
            return False
        tx.set(ref, {**data, "failed_attempts": 0})
        return True
    return save(db().transaction())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _send_otp_email(
        email: str,
        otp: str,
        *,
        subject: str = "Your LocalShop Finder verification code",
        message_prefix: str = "Your LocalShop Finder verification code",
) -> None:
    """Send OTP email when Brevo/Sendinblue or SMTP env vars are configured."""
    sendinblue_key = os.getenv("SENDINBLUE_API_KEY")
    from_email = os.getenv("FROM_EMAIL")
    message_text = (
        f"{message_prefix} is {otp}. "
        f"It expires in {_OTP_TTL_MINUTES} minutes."
    )
    if sendinblue_key and from_email:
        payload = json.dumps({
            "sender": {
                "email": from_email,
                "name": "LocalShop Finder",
            },
            "to": [{"email": email}],
            "subject": subject,
            "textContent": message_text,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.sendinblue.com/v3/smtp/email",
            data=payload,
            headers={
                "api-key": sendinblue_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise RuntimeError(
                f"Brevo email API failed with {exc.code}: {body}"
            ) from exc
        return

    host = os.getenv("SMTP_HOST")
    username = os.getenv("SMTP_USERNAME")
    password = os.getenv("SMTP_PASSWORD")
    sender = os.getenv("SMTP_SENDER") or username
    if not host or not username or not password or not sender:
        if os.getenv("FLASK_ENV", "").lower() == "production":
            raise RuntimeError("OTP email delivery is not configured")
        log.info("OTP email delivery is not configured in development")
        return

    port = int(os.getenv("SMTP_PORT", "587"))
    message = EmailMessage()
    message["From"] = sender
    message["To"] = email
    message["Subject"] = subject
    message.set_content(message_text)
    with smtplib.SMTP(host, port, timeout=10) as smtp:
        smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(message)


def _login_response(snapshot):
    data = snapshot.to_dict() or {}
    if data.get("role") not in {"admin", "super_admin"}:
        from services.maintenance_service import public_maintenance_payload, sync_maintenance_transitions
        state = sync_maintenance_transitions(lookup=doc, col_lookup=col, db_lookup=db)
        if state.get("is_active"):
            payload = public_maintenance_payload(state)
            payload["detail"] = payload["message"]
            return jsonify(payload), 503
    user = safe_delete_fields(to_dict(snapshot), "password_hash")
    token = create_token(snapshot.id, data.get("role") or "customer")
    return jsonify({
        "success": True,
        "access_token": token,
        "token": token,
        "user": user,
    })


@auth_bp.post("/auth/send_otp")
@auth_bp.post("/send_otp")
def send_otp():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"detail": "Email is required"}), 422
    if _find_user_by_email(email) is not None:
        return jsonify({
            "detail": "Email already registered"
        }), 422

    otp = f"{random.SystemRandom().randint(0, 999999):06d}"
    expires_at = _utcnow() + timedelta(minutes=_OTP_TTL_MINUTES)
    if not _save_otp(_otp_ref(email), {
        "email": email,
        "purpose": "registration",
        "otp_hash": hash_password(otp),
        "verified": False,
        "created_at": now_iso(),
        "expires_at": expires_at.isoformat(),
    }):
        return jsonify({"detail": "Wait 60 seconds before requesting another OTP"}), 429

    try:
        _send_otp_email(email, otp)
    except Exception as exc:
        log.warning("Failed to send OTP email to %s: %s", email, exc)
        return jsonify({"detail": "Failed to send OTP"}), 500

    response = {"success": True, "message": "OTP sent to email"}
    if os.getenv("AUTH_OTP_DEBUG_RESPONSE") == "1" and os.getenv("FLASK_ENV", "").lower() != "production":
        response["otp"] = otp
    return jsonify(response)


@auth_bp.post("/auth/verify_otp")
@auth_bp.post("/verify_otp")
def verify_otp():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    otp = (payload.get("otp") or "").strip()
    if not email or not otp:
        return jsonify({"detail": "Email and OTP are required"}), 422

    ref = _otp_ref(email)
    proof = secrets.token_urlsafe(32)
    challenge, error, status = _check_otp(ref, otp, purpose="registration", mark_verified=True,
                                  proof_hash=hashlib.sha256(proof.encode()).hexdigest())
    if error:
        return jsonify({"detail": error}), status
    expires_at = _parse_iso(challenge["expires_at"]).astimezone(timezone.utc).isoformat()
    return jsonify({"success": True, "status": "success", "message": "OTP verified", "registration_proof": proof, "expires_at": expires_at})


@auth_bp.post("/auth/login")
@auth_bp.post("/login")
def login():
    payload = request.get_json(silent=True) or {}
    identifier = payload.get("email") or payload.get("username") or payload.get("phone") or ""
    password = payload.get("password") or ""
    if not identifier or not password:
        return jsonify({"detail": "Email/username/phone and password are required"}), 422

    snapshot = _find_user_by_email(identifier)
    if snapshot is None:
        snapshot = _find_user_by_username(identifier)
    if snapshot is None:
        snapshot = _find_user_by_phone(identifier)
    if snapshot is None:
        return jsonify({"detail": "Invalid credentials"}), 401

    data = snapshot.to_dict() or {}
    if data.get("is_suspended"):
        return jsonify({"detail": "Account is suspended"}), 403
    if not verify_password(password, data.get("password_hash") or ""):
        return jsonify({"detail": "Invalid credentials"}), 401

    return _login_response(snapshot)


@auth_bp.get("/auth/check-username")
@auth_bp.get("/check-username")
def check_username():
    raw_user = (request.args.get("username") or "").strip().lower()
    if not raw_user:
        return jsonify({"available": False, "detail": "Username is required"}), 400
    if not re.fullmatch(r"[a-z0-9_.-]{3,64}", raw_user) or not any(c.isalnum() for c in raw_user):
        return jsonify({"available": False, "detail": "username must contain 3 to 64 letters, numbers, dots, hyphens or underscores"}), 400
    snapshot = _find_user_by_username(raw_user)
    if snapshot is not None:
        return jsonify({"available": False, "username": raw_user})
    reservation = _identifier_reservation("username", raw_user).get()
    if reservation.exists:
        return jsonify({"available": False, "username": raw_user})
    return jsonify({"available": True, "username": raw_user})


@auth_bp.post("/auth/forgot_password")
@auth_bp.post("/forgot_password")
def forgot_password():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"detail": "Email is required"}), 422

    snapshot = _find_user_by_email(email)
    response = {
        "success": True,
        "message": "If an account exists, a reset OTP has been sent",
    }
    if snapshot is None:
        return jsonify(response)

    data = snapshot.to_dict() or {}
    if data.get("is_suspended"):
        return jsonify(response)

    otp = f"{random.SystemRandom().randint(0, 999999):06d}"
    expires_at = _utcnow() + timedelta(minutes=_OTP_TTL_MINUTES)
    if not _save_otp(_password_reset_otp_ref(email), {
        "email": email,
        "otp_hash": hash_password(otp),
        "purpose": "password_reset",
        "created_at": now_iso(),
        "expires_at": expires_at.isoformat(),
    }):
        return jsonify({"detail": "Wait 60 seconds before requesting another OTP"}), 429

    try:
        _send_otp_email(
            email,
            otp,
            subject="Reset your LocalShop Finder password",
            message_prefix="Your LocalShop Finder password reset code",
        )
    except Exception as exc:
        log.warning(
            "Failed to send password reset OTP email to %s: %s",
            email,
            exc,
        )
        return jsonify({"detail": "Failed to send password reset OTP"}), 500

    if os.getenv("AUTH_OTP_DEBUG_RESPONSE") == "1" and os.getenv("FLASK_ENV", "").lower() != "production":
        response["otp"] = otp
    return jsonify(response)


@auth_bp.post("/auth/reset_password")
@auth_bp.post("/reset_password")
def reset_password():
    payload = request.get_json(silent=True) or {}

    email = (payload.get("email") or "").strip().lower()
    otp = (payload.get("otp") or "").strip()
    new_password = payload.get("new_password") or payload.get("password") or ""


    if not email or not otp or len(new_password) < 8:
        return jsonify({"detail": "Email, OTP and password of at least 8 characters are required"}), 422

    ref = _password_reset_otp_ref(email)

    otp_snapshot = ref.get()


    if not otp_snapshot.exists:
        return jsonify({"detail": "Invalid or expired OTP"}), 400

    otp_data = otp_snapshot.to_dict() or {}

    if otp_data.get("purpose") != "password_reset":
        return jsonify({"detail": "Invalid or expired OTP"}), 400
    expires_at = _parse_iso(otp_data.get("expires_at"))


    if expires_at is None or expires_at < _utcnow():
        ref.delete()
        return jsonify({"detail": "OTP expired"}), 400

    otp_data, error, status = _check_otp(ref, otp, purpose="password_reset")
    if error:
        return jsonify({"detail": error}), status

    user_snapshot = _find_user_by_email(email)


    if user_snapshot is None:
        return jsonify({"detail": "User not found"}), 404

    new_hash = hash_password(new_password)
    user_ref = doc(USERS, user_snapshot.id)
    @firestore.transactional
    def _reset(tx):
        # Consume the OTP in the same transaction as the password update.
        current = ref.get(transaction=tx)
        user = user_ref.get(transaction=tx)
        current_data = current.to_dict() or {}
        if (not current.exists or not user.exists
            or current_data.get("purpose") != "password_reset"
            or current_data.get("otp_hash") != otp_data.get("otp_hash")):
            return False
        expires = _parse_iso(current_data.get("expires_at"))
        if expires is None or expires < _utcnow() or (user.to_dict() or {}).get("is_suspended"):
            return False
        tx.update(user_ref, {"password_hash": new_hash, "updated_at": now_iso(),
            "password_reset_at": now_iso()})
        tx.delete(ref)
        return True
    if not _reset(db().transaction()):
        return jsonify({"detail": "Invalid or expired OTP"}), 400

    return jsonify({
        "success": True,
        "message": "Password reset successfully"
    })


@auth_bp.post("/auth/verify_reset_otp")
@auth_bp.post("/verify_reset_otp")
def verify_reset_otp():
    payload = request.get_json(silent=True) or {}

    email = (payload.get("email") or "").strip().lower()
    otp = (payload.get("otp") or "").strip()


    if not email or not otp:
        return jsonify({"detail": "Email and OTP are required"}), 422

    ref = _password_reset_otp_ref(email)

    _, error, status = _check_otp(ref, otp, purpose="password_reset", mark_verified=True)
    if error:
        return jsonify({"detail": error}), status

    return jsonify({
        "success": True,
        "message": "OTP verified",
    })

@auth_bp.post("/auth/google")
def google_login():
    payload = request.get_json(silent=True) or {}
    id_token = payload.get("id_token") or ""
    requested_role = _normalize_role(payload.get("role") or "customer")
    if not id_token:
        return jsonify({"detail": "Google id_token is required"}), 422

    try:
        decoded = firebase_auth.verify_id_token(id_token, check_revoked=True)
    except Exception as exc:
        err_name = exc.__class__.__name__
        log.warning("Google token verification failed: %s", err_name)
        revoked_err = getattr(firebase_auth, "RevokedIdTokenError", None)
        expired_err = getattr(firebase_auth, "ExpiredIdTokenError", None)
        invalid_err = getattr(firebase_auth, "InvalidIdTokenError", None)
        if revoked_err and isinstance(exc, revoked_err):
            return jsonify({"detail": "Google session has been revoked; please sign in again"}), 401
        if expired_err and isinstance(exc, expired_err):
            return jsonify({"detail": "Google token has expired; please sign in again"}), 401
        if invalid_err and isinstance(exc, invalid_err):
            return jsonify({"detail": "Invalid Google token"}), 401
        return jsonify({"detail": "Unable to verify Google token"}), 401

    email = (decoded.get("email") or "").strip().lower()
    if not email or decoded.get("email_verified") is not True:
        return jsonify({"detail": "A verified Google account email is required"}), 422

    snapshot = _find_user_by_email(email)
    if snapshot is None and decoded.get("uid"):
        fb_query = (
            col(USERS)
            .where(filter=FieldFilter("firebase_id", "==", decoded["uid"]))
            .limit(1)
            .stream()
        )
        snapshot = next(iter(fb_query), None)
    if snapshot is None:
        email = _registration_email(email)
        base_username = _registration_username(None, email)
        data = {"email": email, "full_name": _registration_text(decoded.get("name") or email.split("@")[0], "full_name", 200),
                "role": requested_role, "phone": "", "avatar_url": decoded.get("picture"), "firebase_id": decoded.get("uid"),
                "auth_provider": "google", "is_suspended": False}
        for suffix in range(1, 101):
            username = base_username if suffix == 1 else base_username[:64 - len(str(suffix))] + str(suffix)
            try:
                created = _create_account_atomic({**data, "username": username})
                snapshot = doc(USERS, created["uid"]).get()
                break
            except RegistrationError as exc:
                if exc.field == "email":
                    snapshot = _find_user_by_email(email)
                    if snapshot is None:
                        raise RegistrationError("Account creation is temporarily unavailable", 503) from None
                    break
                if exc.field != "username":
                    raise
        else:
            raise RegistrationError("Unable to allocate a username; retry later", 503)
    else:
        # Keep Google identity fields fresh for existing accounts.
        updates = {}
        data_existing = snapshot.to_dict() or {}
        firebase_uid = decoded.get("uid")
        if firebase_uid and data_existing.get("firebase_id") != firebase_uid:
            updates["firebase_id"] = firebase_uid
        picture = decoded.get("picture")
        if picture and not data_existing.get("avatar_url"):
            updates["avatar_url"] = picture
        if not data_existing.get("auth_provider"):
            updates["auth_provider"] = "google"
        if updates:
            updates["updated_at"] = now_iso()
            doc(USERS, snapshot.id).update(updates)
            snapshot = doc(USERS, snapshot.id).get()

    data = snapshot.to_dict() or {}
    if data.get("is_suspended"):
        return jsonify({"detail": "Account is suspended"}), 403
    return _login_response(snapshot)


@auth_bp.post("/auth/register")
@auth_bp.post("/auth/register_after_otp")
@auth_bp.post("/register_after_otp")
def register():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise RegistrationError("JSON object required")
    email = _registration_email(payload.get("email"))
    password = payload.get("password")
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise RegistrationError("password must contain 8 to 128 characters")
    # Passwords are hashed verbatim, including intentional surrounding spaces.
    username = _registration_username(payload.get("username"), email)
    city_id = payload.get("city_id")
    if city_id is not None and (not isinstance(city_id, str) or len(city_id) > 200 or "/" in city_id):
        raise RegistrationError("city_id must be a valid identifier")
    role = _normalize_role(payload.get("role") or "customer")
    terms_version = payload.get("terms_version") or "2026.11"
    privacy_version = payload.get("privacy_version") or "2026.11"
    terms_consented_at = payload.get("terms_consented_at") or now_iso()

    # Structured personal address fields
    country = _registration_text(payload.get("country"), "country", 100)
    state = _registration_text(payload.get("state"), "state", 100)
    district = _registration_text(payload.get("district"), "district", 100)
    taluk = _registration_text(payload.get("taluk"), "taluk", 100)
    city = _registration_text(payload.get("city"), "city", 100)
    street = _registration_text(payload.get("street"), "street", 200)
    building = _registration_text(payload.get("building"), "building", 200)
    landmark = _registration_text(payload.get("landmark"), "landmark", 200)
    postal_code = _registration_text(payload.get("postal_code") or payload.get("pincode"), "postal_code", 30)

    # Coordinates & coverage status
    lat = payload.get("latitude")
    lng = payload.get("longitude")
    accuracy = payload.get("location_accuracy")
    try:
        latitude = float(lat) if lat is not None and str(lat).strip() != "" and -90 <= float(lat) <= 90 else None
    except (ValueError, TypeError):
        latitude = None
    try:
        longitude = float(lng) if lng is not None and str(lng).strip() != "" and -180 <= float(lng) <= 180 else None
    except (ValueError, TypeError):
        longitude = None
    try:
        location_accuracy = float(accuracy) if accuracy is not None and str(accuracy).strip() != "" else None
    except (ValueError, TypeError):
        location_accuracy = None
    coverage_status = _registration_text(payload.get("coverage_status"), "coverage_status", 50) or "unknown"

    shop_data = {}
    if role == "vendor":
        shop_name = _registration_text(payload.get("shop_name"), "shop_name", 200)
        shop_country = _registration_text(payload.get("shop_country"), "shop_country", 100) or country
        shop_state = _registration_text(payload.get("shop_state"), "shop_state", 100) or state
        shop_district = _registration_text(payload.get("shop_district"), "shop_district", 100) or district
        shop_taluk = _registration_text(payload.get("shop_taluk"), "shop_taluk", 100) or taluk
        shop_city = _registration_text(payload.get("shop_city"), "shop_city", 100) or city
        shop_street = _registration_text(payload.get("shop_street"), "shop_street", 200) or street
        shop_building = _registration_text(payload.get("shop_building"), "shop_building", 200) or building
        shop_landmark = _registration_text(payload.get("shop_landmark"), "shop_landmark", 200) or landmark
        shop_postal_code = _registration_text(payload.get("shop_postal_code"), "shop_postal_code", 30) or postal_code
        shop_lat = payload.get("shop_latitude")
        shop_lng = payload.get("shop_longitude")
        try:
            shop_latitude = float(shop_lat) if shop_lat is not None and str(shop_lat).strip() != "" and -90 <= float(shop_lat) <= 90 else latitude
        except (ValueError, TypeError):
            shop_latitude = latitude
        try:
            shop_longitude = float(shop_lng) if shop_lng is not None and str(shop_lng).strip() != "" and -180 <= float(shop_lng) <= 180 else longitude
        except (ValueError, TypeError):
            shop_longitude = longitude
        shop_address = _registration_text(payload.get("shop_address"), "shop_address", 500) or ", ".join(filter(None, [shop_building, shop_street, shop_landmark, shop_city, shop_district, shop_state, shop_postal_code, shop_country]))
        shop_data = {
            "shop_name": shop_name,
            "shop_country": shop_country,
            "shop_state": shop_state,
            "shop_district": shop_district,
            "shop_taluk": shop_taluk,
            "shop_city": shop_city,
            "shop_street": shop_street,
            "shop_building": shop_building,
            "shop_landmark": shop_landmark,
            "shop_postal_code": shop_postal_code,
            "shop_latitude": shop_latitude,
            "shop_longitude": shop_longitude,
            "shop_address": shop_address,
        }

    data = {"email": email, "username": username, "password_hash": hash_password(password),
            "full_name": _registration_text(payload.get("full_name"), "full_name", 200), "role": role,
            "phone": _registration_text(payload.get("phone"), "phone", 40), "city_id": city_id, "is_suspended": False,
            "country": country, "state": state, "district": district, "taluk": taluk, "city": city,
            "street": street, "building": building, "landmark": landmark, "postal_code": postal_code,
            "latitude": latitude, "longitude": longitude, "location_accuracy": location_accuracy,
            "coverage_status": coverage_status,
            "terms_version": terms_version, "privacy_version": privacy_version, "terms_consented_at": terms_consented_at,
            **shop_data}
    user = safe_delete_fields(_create_account_atomic(data, requires_otp=True, registration_proof=payload.get("registration_proof")), "password_hash")
    token = create_token(user["uid"], role)
    return jsonify({"success": True, "access_token": token, "token": token, "user": user}), 201


@auth_bp.post("/auth/bootstrap-super-admin")
def bootstrap_super_admin():
    """One-time secret-gated bootstrap for the initial super_admin account."""
    configured_secret = (os.getenv("ADMIN_BOOTSTRAP_SECRET") or "").strip()
    if len(configured_secret) < 16:
        return jsonify({"detail": "Not found"}), 404

    provided_secret = (request.headers.get("X-Admin-Bootstrap-Secret") or "").strip()
    if not provided_secret or not hmac.compare_digest(provided_secret, configured_secret):
        return jsonify({"detail": "Unauthorized"}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise RegistrationError("JSON object required")

    raw_username = payload.get("username")
    if not isinstance(raw_username, str) or not raw_username.strip():
        raise RegistrationError("username is required")
    username = _registration_username(raw_username, "")

    raw_email = payload.get("email")
    email = _registration_email(raw_email) if raw_email not in (None, "") else _registration_email(f"{username}@alllocal.local")

    password = payload.get("password")
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise RegistrationError("password must contain 8 to 128 characters")

    full_name = _registration_text(payload.get("full_name"), "full_name", 200) or "Super Admin"
    phone = _registration_text(payload.get("phone"), "phone", 40)

    ref = col(USERS).document()
    lock_ref = doc("auth_identifiers", "bootstrap_super_admin_lock")
    reservations = [
        ("email", email, _identifier_reservation("email", email)),
        ("username", username, _identifier_reservation("username", username)),
    ]

    @firestore.transactional
    def create_super_admin(tx):
        lock_snap = lock_ref.get(transaction=tx)
        active_supers = list(
            tx.get(col(USERS).where(filter=FieldFilter("role", "==", "super_admin")))
        )
        if lock_snap.exists or any(
            not (snap.to_dict() or {}).get("is_suspended") for snap in active_supers
        ):
            raise RegistrationError("Super admin already bootstrapped", 409)

        reserved = [
            (field, value, reservation, reservation.get(transaction=tx))
            for field, value, reservation in reservations
        ]
        existing = [
            (field, list(tx.get(col(USERS).where(filter=FieldFilter(field, "==", value)))))
            for field, value, _ in reservations
        ]
        for field, matches in existing:
            if matches:
                raise RegistrationError(f"{field.title()} already registered", 409, field=field)
        for field, value, _, snap in reserved:
            if not snap.exists:
                continue
            owner_id = (snap.to_dict() or {}).get("user_id")
            if isinstance(owner_id, str) and owner_id and "/" not in owner_id:
                owner = doc(USERS, owner_id).get(transaction=tx)
                if owner.exists and (owner.to_dict() or {}).get(field) == value:
                    raise RegistrationError(f"{field.title()} already registered", 409, field=field)
            else:
                raise RegistrationError("Account identifier reservation needs reconciliation", 409)

        timestamp = now_iso()
        created = {
            "email": email,
            "username": username,
            "password_hash": hash_password(password),
            "full_name": full_name,
            "role": "super_admin",
            "phone": phone,
            "is_suspended": False,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        tx.set(ref, created)
        for field, value, reservation in reservations:
            tx.set(
                reservation,
                {"kind": field, "value": value, "user_id": ref.id, "created_at": timestamp},
            )
        tx.set(lock_ref, {"user_id": ref.id, "created_at": timestamp})
        return {**created, "uid": ref.id}

    user = safe_delete_fields(create_super_admin(db().transaction()), "password_hash")
    return jsonify({"success": True, "user": user}), 201


@auth_bp.post("/auth/logout")
@require_auth
def logout():
    # Stateless JWT — client discards the token. Endpoint exists for the
    # Flutter client contract and future server-side revocation.
    return jsonify({"ok": True})


@auth_bp.get("/auth/me")
@require_auth
def me():
    snapshot = doc(USERS, g.user_id).get()
    if not snapshot.exists:
        return jsonify({"detail": "User not found"}), 404
    return jsonify(safe_delete_fields(to_dict(snapshot), "password_hash"))


@auth_bp.get("/auth/role")
@require_auth
def role():
    snapshot = doc(USERS, g.user_id).get()
    stored_role = (snapshot.to_dict() or {}).get("role") if snapshot.exists else None
    return jsonify({"role": stored_role or g.user_role or "customer"})
