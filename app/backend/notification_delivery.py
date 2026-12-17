"""Modern-schema push delivery; durable inbox records are committed by callers.

FCM is a post-commit best-effort signal. A provider failure never rolls back a
confirmed order/payment or the inbox event and never encourages duplicate writes.
"""
import logging
import hashlib

from firebase_admin import messaging
import db as storage
from db import now_iso

logger = logging.getLogger(__name__)


def device_token_id(token):
    return hashlib.sha256(token.encode()).hexdigest()


_VENDOR_NOTIFICATION_PREFIXES = (
    "subscription_",
    "payout_",
    "campaign_",
)
_VENDOR_NOTIFICATION_TYPES = {
    "new_order",
    "khata_order_request",
    "khata_limit_request",
    "khata_payment_pending",
    "excess_credit_request",
    "order_amendment_request",
    "promotion_review",
    "payment_approved",
    "payment_rejected",
}


def infer_workspace_type(kind: str) -> str:
    clean = str(kind or "").strip().lower()
    if clean in _VENDOR_NOTIFICATION_TYPES or clean.startswith(_VENDOR_NOTIFICATION_PREFIXES):
        return "vendor"
    return "customer"


def notification_data(user_id, kind, title, body, reference_id, *, workspace_type=None):
    resolved_workspace = (
        workspace_type
        if workspace_type in {"customer", "vendor"}
        else infer_workspace_type(kind)
    )
    clean_kind = str(kind or "").strip().lower()
    payload = {
        "user_id": user_id,
        "type": kind,
        "workspace_type": resolved_workspace,
        "title": title,
        "body": body,
        "reference_id": reference_id,
        "is_read": False,
        "created_at": now_iso(),
    }
    if reference_id and (
        clean_kind.startswith(("order", "khata_order", "refund", "excess_credit"))
        or clean_kind in {"payment_received", "new_order"}
    ):
        payload["order_id"] = reference_id
    return payload


def deliver_push(event, *, lookup=None):
    """Read tokens from localshop/v1/users, rather than the old root users path."""
    result = {"attempted": 0, "sent": 0, "failed": 0, "responses": []}
    if not event:
        return result
    try:
        snapshot = (lookup or storage.doc)(storage.USERS, event["user_id"]).get()
        user = snapshot.to_dict() or {}
        if not snapshot.exists or user.get("is_suspended"):
            return result
        tokens = user.get("fcm_tokens") or []
        if not isinstance(tokens, list):
            return result
        for token in dict.fromkeys(item for item in tokens if isinstance(item, str) and item):
            try:
                # The same installation can switch accounts while offline, so
                # an old per-user token array is not evidence of current ownership.
                ownership = (lookup or storage.doc)("device_tokens", device_token_id(token)).get()
                if not ownership.exists or (ownership.to_dict() or {}).get("user_id") != event["user_id"]:
                    continue
                fcm_data = {
                    field: str(event[field])
                    for field in ("user_id", "type", "reference_id")
                }
                if event.get("order_id") is not None:
                    fcm_data["order_id"] = str(event["order_id"])
                if event.get("workspace_type") is not None and (
                    event.get("order_id") is not None
                    or (event.get("workspace_type") == "vendor" and event.get("type") != "chat_message")
                ):
                    fcm_data["workspace_type"] = str(event["workspace_type"])
                result["attempted"] += 1
                msg_id = messaging.send(messaging.Message(token=token,
                    notification=messaging.Notification(title=event["title"], body=event["body"]),
                    data=fcm_data,
                    android=messaging.AndroidConfig(priority="high")))
                result["sent"] += 1
                if msg_id:
                    result["responses"].append(str(msg_id))
            except Exception:
                # Do not log token values or let push failures affect the business action.
                result["failed"] += 1
                logger.warning("Notification push delivery failed", exc_info=False)
    except Exception:
        logger.warning("Notification token lookup failed", exc_info=False)
    return result
