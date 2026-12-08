"""Tests for global maintenance mode, idempotent notifications, and audit logs."""

import copy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import auth_utils
import db as storage
import main
from routes import admin, auth, profile, promotions, shop_applications
from services import maintenance_service
try:
    from test_core_routes import CoreStore
    from test_khata import Query, Ref
except ModuleNotFoundError:
    from tests.test_core_routes import CoreStore
    from tests.test_khata import Query, Ref


class MaintenanceAndAuditTests(unittest.TestCase):
    def setUp(self):
        self.store = CoreStore()
        self.store.data = {
            (storage.USERS, "admin-1"): {
                "email": "admin@localshop.test",
                "full_name": "Main Admin",
                "role": "admin",
                "password_hash": auth_utils.hash_password("adminpass123"),
                "is_suspended": False,
            },
            (storage.USERS, "cust-1"): {
                "email": "cust1@localshop.test",
                "full_name": "Customer One",
                "role": "customer",
                "password_hash": auth_utils.hash_password("custpass123"),
                "is_suspended": False,
            },
            (storage.USERS, "cust-muted"): {
                "email": "muted@localshop.test",
                "full_name": "Muted Customer",
                "role": "customer",
                "notifications_enabled": False,
                "is_suspended": False,
            },
            (storage.USERS, "vendor-1"): {
                "email": "vendor1@localshop.test",
                "full_name": "Vendor One",
                "shop_name": "Fresh Mart",
                "role": "vendor",
                "is_suspended": False,
            },
            (storage.USERS, "service-1"): {
                "email": "service1@localshop.test",
                "full_name": "Service One",
                "role": "service",
                "is_suspended": False,
            },
            (storage.USERS, "cust-deleted"): {
                "email": "deleted@localshop.test",
                "role": "customer",
                "is_deleted": True,
            },
        }
        self.app = main.create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

        def set_ref(ref, data, merge=False):
            ref.store.data[ref.key] = (
                {**ref.store.data.get(ref.key, {}), **copy.deepcopy(data)}
                if merge
                else copy.deepcopy(data)
            )

        def decode_test_token(token):
            user = (self.store.data.get((storage.USERS, token)) or {})
            if not user:
                return auth_utils._orig_decode_token(token)
            return {"sub": token, "role": user.get("role", "customer")}

        auth_utils._orig_decode_token = getattr(auth_utils, "_orig_decode_token", auth_utils.decode_token)
        patches = [
            patch.object(storage, "doc", self.store.doc),
            patch.object(storage, "col", self.store.col),
            patch.object(storage, "db", lambda: self.store),
            patch.object(auth_utils, "decode_token", decode_test_token),
            patch.object(auth_utils, "col", self.store.col),
            patch.object(maintenance_service, "deliver_push", lambda *args, **kwargs: None),
            patch.object(promotions, "deliver_push", lambda *args, **kwargs: None),
            patch.object(shop_applications, "deliver_push", lambda *args, **kwargs: None),
            patch.object(Ref, "set", set_ref, create=True),
            patch.object(Ref, "update", lambda ref, data: set_ref(ref, data, True), create=True),
            patch.object(Query, "_client", property(lambda query: query.store), create=True),
            patch.object(Query, "limit", lambda query, n: query, create=True),
            patch.object(CoreStore, "batch", lambda store: store.transaction(), create=True),
        ]
        for module in (admin, auth, profile, promotions, shop_applications):
            patches += [
                patch.object(module, "col", self.store.col),
                patch.object(module, "doc", self.store.doc),
            ]
            if hasattr(module, "db"):
                patches.append(patch.object(module, "db", lambda: self.store))
            if hasattr(module, "firestore"):
                patches.append(patch.object(module.firestore, "transactional", self.store.transactional))
        patches.append(patch.object(maintenance_service.firestore, "transactional", self.store.transactional))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_maintenance_enforcement_login_and_admin_bypass(self):
        # 1. Disabled by default -> customer endpoints & login work
        st = self.client.get("/maintenance-status")
        self.assertEqual(st.status_code, 200)
        self.assertFalse(st.json["maintenance_mode"])

        login_ok = self.client.post("/auth/login", json={"email": "cust1@localshop.test", "password": "custpass123"})
        self.assertEqual(login_ok.status_code, 200)

        # 2. Unauthorized user cannot enable maintenance
        unauth = self.client.post(
            "/admin/maintenance",
            json={"maintenance_mode": True},
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(unauth.status_code, 403)

        # 3. Invalid schedule rejected without activating
        now = datetime.now(timezone.utc)
        bad_sched = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": False,
                "starts_at": (now + timedelta(hours=2)).isoformat(),
                "ends_at": (now + timedelta(hours=1)).isoformat(),
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(bad_sched.status_code, 422)
        self.assertFalse(self.client.get("/maintenance-status").json["maintenance_mode"])

        # 4. Admin enables maintenance immediately with future end time
        ends_at = (now + timedelta(hours=2)).isoformat()
        en = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": True,
                "title": "Database Upgrade",
                "message": "Upgrading LocalShop servers.",
                "reason": "System Upgrade",
                "instructions": "Orders resume after maintenance.",
                "ends_at": ends_at,
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(en.status_code, 200)
        self.assertTrue(en.json["is_active"])

        # Public status exposes safe maintenance fields (no admin email)
        pub = self.client.get("/maintenance-status")
        self.assertEqual(pub.status_code, 200)
        self.assertTrue(pub.json["maintenance_mode"])
        self.assertEqual(pub.json["code"], "MAINTENANCE_MODE_ACTIVE")
        self.assertEqual(pub.json["title"], "Database Upgrade")
        self.assertNotIn("updated_by_email", pub.json)

        # Customer login blocked with 503 + MAINTENANCE_MODE_ACTIVE
        cust_login = self.client.post("/auth/login", json={"email": "cust1@localshop.test", "password": "custpass123"})
        self.assertEqual(cust_login.status_code, 503)
        self.assertEqual(cust_login.json["code"], "MAINTENANCE_MODE_ACTIVE")

        # Existing authenticated customer blocked on protected routes
        for route in ("/orders", "/profile", "/notifications"):
            res = self.client.get(route, headers={"Authorization": "Bearer cust-1"})
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json["code"], "MAINTENANCE_MODE_ACTIVE")

        # Unauthenticated protected route still returns 401 and unknown/method errors retain 404/405
        self.assertEqual(self.client.get("/orders").status_code, 401)
        self.assertEqual(self.client.get("/no-such-route").status_code, 404)
        self.assertEqual(self.client.delete("/health").status_code, 405)

        # Admin login & admin APIs remain accessible
        adm_login = self.client.post("/auth/login", json={"email": "admin@localshop.test", "password": "adminpass123"})
        self.assertEqual(adm_login.status_code, 200)
        adm_get = self.client.get("/admin/maintenance", headers={"Authorization": "Bearer admin-1"})
        self.assertEqual(adm_get.status_code, 200)
        self.assertTrue(adm_get.json["is_active"])

        # Extend maintenance end time
        new_end = (now + timedelta(hours=4)).isoformat()
        ext = self.client.post(
            "/admin/maintenance",
            json={"ends_at": new_end},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(ext.status_code, 200)
        self.assertEqual(ext.json["ends_at"], new_end)

        # Start notification created once for cust-1 (not cust-muted)
        event_id = ext.json["event_id"]
        self.assertIn((storage.NOTIFICATIONS, f"maint_start_{event_id}_cust-1"), self.store.data)
        self.assertNotIn((storage.NOTIFICATIONS, f"maint_start_{event_id}_cust-muted"), self.store.data)

        # Disable maintenance -> end notification sent once, customer access restored
        dis = self.client.post(
            "/admin/maintenance",
            json={"maintenance_mode": False},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(dis.status_code, 200)
        self.assertFalse(dis.json["is_active"])
        self.assertIn((storage.NOTIFICATIONS, f"maint_end_{event_id}_cust-1"), self.store.data)

        cust_login_after = self.client.post("/auth/login", json={"email": "cust1@localshop.test", "password": "custpass123"})
        self.assertEqual(cust_login_after.status_code, 200)

    def test_scheduled_maintenance_transitions_and_advance_notification_deduplication(self):
        # Verify UTC -> Asia/Kolkata conversion (17:30 UTC == 11:00 PM IST, 18:30 UTC == 12:00 AM IST next day)
        utc_start = datetime(2026, 12, 10, 17, 30, tzinfo=timezone.utc)
        utc_end = datetime(2026, 12, 10, 18, 30, tzinfo=timezone.utc)
        self.assertEqual(
            maintenance_service.format_local_window(utc_start, utc_end, "Asia/Kolkata"),
            "10 Dec 2026, 11:00 PM IST to 11 Dec 2026, 12:00 AM IST",
        )
        same_day_start = datetime(2026, 12, 10, 16, 30, tzinfo=timezone.utc)
        same_day_end = datetime(2026, 12, 10, 17, 30, tzinfo=timezone.utc)
        self.assertEqual(
            maintenance_service.format_local_window(same_day_start, same_day_end, "Asia/Kolkata"),
            "10 Dec 2026 from 10:00 PM to 11:00 PM IST",
        )

        now = datetime.now(timezone.utc)
        start = now + timedelta(minutes=30)
        end = now + timedelta(minutes=90)

        sched = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": False,
                "title": "Nightly Window",
                "message": "Scheduled upgrade window.",
                "starts_at": start.isoformat(),
                "ends_at": end.isoformat(),
                "audience": "all_users",
                "timezone": "Asia/Kolkata",
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(sched.status_code, 200)
        self.assertEqual(sched.json["status"], "scheduled")
        self.assertFalse(sched.json["is_active"])
        event_id = sched.json["event_id"]

        # Event A: Advance notification was created AUTOMATICALLY for customer, vendor, and service (not muted/deleted)
        self.assertTrue(sched.json["notification_status"]["advance"]["sent"])
        self.assertIn((storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_cust-1"), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_vendor-1"), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_service-1"), self.store.data)
        self.assertNotIn((storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_cust-muted"), self.store.data)
        self.assertNotIn((storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_cust-deleted"), self.store.data)
        self.assertEqual(self.store.data[(storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_vendor-1")]["workspace_type"], "vendor")
        self.assertIn("IST", self.store.data[(storage.NOTIFICATIONS, f"maint_scheduled_{event_id}_cust-1")]["body"])

        # Duplicate manual trigger without force=True blocked (409)
        adv_dup = self.client.post(
            "/admin/maintenance/notify-advance",
            json={"audience": "all_users"},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(adv_dup.status_code, 409)

        # Simulate server clock advancing into maintenance window -> auto Event B (start)
        state_active = maintenance_service.sync_maintenance_transitions(now=start + timedelta(minutes=1))
        self.assertEqual(state_active["status"], "active")
        self.assertTrue(state_active["is_active"])
        self.assertIn((storage.NOTIFICATIONS, f"maint_start_{event_id}_cust-1"), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f"maint_start_{event_id}_vendor-1"), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f"maint_start_{event_id}_service-1"), self.store.data)

        # Calling sync again does NOT duplicate notifications
        maintenance_service.sync_maintenance_transitions(now=start + timedelta(minutes=5))
        start_notifs = [k for k in self.store.data if k[0] == storage.NOTIFICATIONS and k[1].startswith(f"maint_start_{event_id}_")]
        self.assertEqual(len(start_notifs), 3)

        # Simulate server clock advancing past end -> auto Event C (end) with deep link
        state_done = maintenance_service.sync_maintenance_transitions(now=end + timedelta(minutes=1))
        self.assertEqual(state_done["status"], "completed")
        self.assertFalse(state_done["is_active"])
        end_notif = self.store.data[(storage.NOTIFICATIONS, f"maint_end_{event_id}_cust-1")]
        self.assertEqual(end_notif["deep_link"], "/")
        self.assertIn((storage.NOTIFICATIONS, f"maint_end_{event_id}_vendor-1"), self.store.data)
        self.assertIn((storage.NOTIFICATIONS, f"maint_end_{event_id}_service-1"), self.store.data)

    def test_audit_logs_cover_promotion_moderation_maintenance_and_legacy_normalization(self):
        now = datetime.now(timezone.utc)
        self.store.data[("promotions", "promo-1")] = {
            "vendor_id": "vendor-1",
            "shop_id": "vendor-1",
            "target_type": "shop",
            "target_name": "Fresh Mart",
            "title": "Festive 10",
            "promo_code": "FEST10",
            "discount_type": "percentage",
            "discount_value": 10,
            "minimum_order_amount": 100,
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=5)).isoformat(),
            "status": "pending",
            "revision": 1,
        }
        # Legacy historical audit log missing actor_role and target_type
        self.store.data[(storage.AUDIT_LOGS, "legacy-1")] = {
            "action": "shop_application_approved",
            "actor_id": "admin-old",
            "application_id": "app-99",
            "created_at": "2026-01-01T00:00:00+00:00",
        }

        mod = self.client.post(
            "/promotions/promo-1/moderation",
            json={"decision": "approved", "revision": 1},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(mod.status_code, 200)

        logs_res = self.client.get("/admin/audit-logs?event_type=promotion", headers={"Authorization": "Bearer admin-1"})
        self.assertEqual(logs_res.status_code, 200)
        self.assertEqual(len(logs_res.json), 1)
        promo_log = logs_res.json[0]
        self.assertEqual(promo_log["action"], "promotion_approved")
        self.assertEqual(promo_log["actor_role"], "admin")
        self.assertEqual(promo_log["target_name"], "FEST10")
        self.assertEqual(promo_log["after"]["status"], "approved")

        all_logs = self.client.get("/admin/audit-logs", headers={"Authorization": "Bearer admin-1"}).json
        legacy = next(item for item in all_logs if item["uid"] == "legacy-1")
        self.assertEqual(legacy["target_type"], "shop_application")
        self.assertEqual(legacy["target_id"], "app-99")
        self.assertEqual(legacy["actor_role"], "Not recorded")

    def test_customer_extended_profile_fields_persist_and_reload(self):
        put_res = self.client.put(
            "/profile",
            json={
                "full_name": "Customer One Updated",
                "alternate_phone": "+919876543210",
                "city": "Bengaluru",
                "locality": "Indiranagar",
                "landmark": "Near Metro",
                "pincode": "560038",
                "language": "hi",
                "notifications_enabled": True,
                "maintenance_notifications_enabled": False,
            },
            headers={"Authorization": "Bearer cust-1"},
        )
        self.assertEqual(put_res.status_code, 200)
        get_res = self.client.get("/profile", headers={"Authorization": "Bearer cust-1"})
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json["alternate_phone"], "+919876543210")
        self.assertEqual(get_res.json["city"], "Bengaluru")
        self.assertEqual(get_res.json["locality"], "Indiranagar")
        self.assertEqual(get_res.json["landmark"], "Near Metro")
        self.assertEqual(get_res.json["pincode"], "560038")
        self.assertEqual(get_res.json["maintenance_notifications_enabled"], False)

    def test_extend_30m_repeated_idempotent_and_end_immediately_clears_window(self):
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=5)
        end = now + timedelta(minutes=30)

        # 1. Start active maintenance
        start_res = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": True,
                "title": "Core Upgrade",
                "message": "Upgrading DB",
                "starts_at": start.isoformat(),
                "ends_at": end.isoformat(),
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(start_res.status_code, 200)
        self.assertTrue(start_res.json["is_active"])
        event_id = start_res.json["event_id"]
        orig_start = start_res.json["starts_at"]

        # 2. Extend +30m
        ext1 = self.client.post(
            "/admin/maintenance/extend",
            json={"minutes": 30, "idempotency_key": "ext-1"},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(ext1.status_code, 200)
        self.assertTrue(ext1.json["applied"])
        self.assertEqual(ext1.json["event_id"], event_id)
        self.assertEqual(ext1.json["starts_at"], orig_start)
        end_after_1 = datetime.fromisoformat(ext1.json["ends_at"])
        self.assertEqual(int((end_after_1 - end).total_seconds()), 1800)

        # 3. Retry same idempotency_key -> no duplicate extension
        ext1_retry = self.client.post(
            "/admin/maintenance/extend",
            json={"minutes": 30, "idempotency_key": "ext-1"},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(ext1_retry.status_code, 200)
        self.assertFalse(ext1_retry.json["applied"])
        self.assertEqual(ext1_retry.json["ends_at"], ext1.json["ends_at"])

        # 4. Extend second time -> +60m total
        ext2 = self.client.post(
            "/admin/maintenance/extend",
            json={"minutes": 30, "idempotency_key": "ext-2"},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(ext2.status_code, 200)
        self.assertTrue(ext2.json["applied"])
        end_after_2 = datetime.fromisoformat(ext2.json["ends_at"])
        self.assertEqual(int((end_after_2 - end).total_seconds()), 3600)

        # 5. End maintenance -> immediately inactive, clears window, cannot reactivate
        end_res = self.client.post(
            "/admin/maintenance/end",
            json={},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(end_res.status_code, 200)
        self.assertFalse(end_res.json["is_active"])
        self.assertEqual(end_res.json["status"], "disabled")
        self.assertIsNone(end_res.json["starts_at"])
        self.assertIsNone(end_res.json["ends_at"])

        # Customer public status immediately inactive
        pub = self.client.get("/maintenance-status")
        self.assertEqual(pub.status_code, 200)
        self.assertFalse(pub.json["maintenance_mode"])
        self.assertEqual(pub.json["status"], "disabled")

        # Calling end again is idempotent and does not duplicate end notification
        end_retry = self.client.post(
            "/admin/maintenance/end",
            json={},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(end_retry.status_code, 200)
        self.assertFalse(end_retry.json["is_active"])

        end_notifs = [
            v for (col, _), v in self.store.data.items()
            if col == storage.NOTIFICATIONS and v.get("type") == "maintenance_end"
        ]
        self.assertEqual(len(end_notifs), 3)  # cust-1, vendor-1, service-1 (1 each)

        # Audit logs record before and after for extension & disable
        logs = self.client.get("/admin/audit-logs", headers={"Authorization": "Bearer admin-1"}).json
        actions = [l["action"] for l in logs]
        self.assertIn("maintenance_extended", actions)
        self.assertIn("maintenance_disabled", actions)
        disabled_log = next(l for l in logs if l["action"] == "maintenance_disabled")
        self.assertTrue(disabled_log["before"]["maintenance_mode"])
        self.assertFalse(disabled_log["after"]["maintenance_mode"])

    def test_scheduled_maintenance_cancelled_before_start_sends_no_end_notice(self):
        now = datetime.now(timezone.utc)
        sched = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": False,
                "title": "Future Window",
                "message": "Planned",
                "starts_at": (now + timedelta(hours=2)).isoformat(),
                "ends_at": (now + timedelta(hours=3)).isoformat(),
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(sched.status_code, 200)
        self.assertEqual(sched.json["status"], "scheduled")

        cancelled = self.client.post(
            "/admin/maintenance/end",
            json={},
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json["status"], "disabled")
        self.assertFalse(cancelled.json["is_active"])

        end_notifs = [
            v for (col, _), v in self.store.data.items()
            if col == storage.NOTIFICATIONS and v.get("type") == "maintenance_end"
        ]
        self.assertEqual(len(end_notifs), 0)

    def test_settings_disable_clears_active_scheduled_window(self):
        now = datetime.now(timezone.utc)
        self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": True,
                "title": "Active Window",
                "message": "Down",
                "starts_at": (now - timedelta(minutes=10)).isoformat(),
                "ends_at": (now + timedelta(minutes=40)).isoformat(),
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        # Simulate Settings toggling maintenance_mode=false OR Console sending stale ends_at with mode=false
        off = self.client.post(
            "/admin/maintenance",
            json={
                "maintenance_mode": False,
                "starts_at": (now - timedelta(minutes=10)).isoformat(),
                "ends_at": (now + timedelta(minutes=40)).isoformat(),
            },
            headers={"Authorization": "Bearer admin-1"},
        )
        self.assertEqual(off.status_code, 200)
        self.assertFalse(off.json["is_active"])
        self.assertEqual(off.json["status"], "disabled")
