"""Isolated tests for one-time secret-gated super_admin bootstrap."""
import copy
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from flask import Flask

import auth_utils
import db as storage
from routes import admin, auth
from test_core_routes import CoreStore
from test_khata import Query, Ref


class AdminBootstrapTests(unittest.TestCase):
    BOOTSTRAP_SECRET = "test-bootstrap-secret-32-chars-minimum"

    def setUp(self):
        self.store = CoreStore()
        self.app = Flask(__name__)
        self.app.config["TESTING"] = True
        self.app.register_blueprint(auth.auth_bp)
        self.app.register_blueprint(admin.admin_bp)

        def update_ref(ref, data):
            ref.store.data[ref.key] = {**ref.store.data[ref.key], **copy.deepcopy(data)}

        patches = [
            patch.object(auth, "col", self.store.col),
            patch.object(auth, "doc", self.store.doc),
            patch.object(auth, "db", lambda: self.store),
            patch.object(auth.firestore, "transactional", self.store.transactional),
            patch.object(storage, "col", self.store.col),
            patch.object(storage, "doc", self.store.doc),
            patch.object(admin, "col", self.store.col),
            patch.object(admin, "doc", self.store.doc),
            patch.object(admin, "db", lambda: self.store),
            patch.object(Query, "limit", lambda query, count: query, create=True),
            patch.object(Ref, "update", update_ref, create=True),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.client = self.app.test_client()

    def _users(self):
        return [data for (name, _), data in self.store.data.items() if name == storage.USERS]

    def test_bootstrap_disabled_when_secret_missing_or_short(self):
        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": ""}, clear=False):
            res = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": "anything"},
                json={"username": "admin", "password": "TempPassword!123"},
            )
            self.assertEqual(res.status_code, 404)

        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": "too-short"}, clear=False):
            res = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": "too-short"},
                json={"username": "admin", "password": "TempPassword!123"},
            )
            self.assertEqual(res.status_code, 404)

    def test_bootstrap_rejects_invalid_or_missing_secret(self):
        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": self.BOOTSTRAP_SECRET}, clear=False):
            missing = self.client.post(
                "/auth/bootstrap-super-admin",
                json={"username": "admin", "password": "TempPassword!123"},
            )
            self.assertEqual(missing.status_code, 401)

            wrong = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": "wrong-secret-value"},
                json={"username": "admin", "password": "TempPassword!123"},
            )
            self.assertEqual(wrong.status_code, 401)
            self.assertEqual(self._users(), [])

    def test_valid_bootstrap_hashes_password_creates_identifiers_and_allows_admin_access(self):
        temp_pw = "TempAdminPass!123"
        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": self.BOOTSTRAP_SECRET}, clear=False):
            res = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": self.BOOTSTRAP_SECRET},
                json={"username": "admin", "password": temp_pw},
            )
            self.assertEqual(res.status_code, 201)
            body = res.get_json()
            self.assertTrue(body["success"])
            self.assertEqual(body["user"]["username"], "admin")
            self.assertEqual(body["user"]["role"], "super_admin")
            self.assertNotIn("password_hash", body["user"])
            self.assertNotIn(self.BOOTSTRAP_SECRET, str(body))

            users = self._users()
            self.assertEqual(len(users), 1)
            stored = users[0]
            self.assertNotEqual(stored["password_hash"], temp_pw)
            self.assertTrue(auth_utils.verify_password(temp_pw, stored["password_hash"]))
            # email + username + bootstrap_super_admin_lock
            self.assertEqual(
                sum(name == "auth_identifiers" for name, _ in self.store.data),
                3,
            )

            # Second attempt rejected
            second = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": self.BOOTSTRAP_SECRET},
                json={"username": "admin2", "password": temp_pw},
            )
            self.assertEqual(second.status_code, 409)

        # Login with username works (even when sent under "email" key like Admin Panel)
        login_res = self.client.post(
            "/auth/login",
            json={"email": "admin", "password": temp_pw},
        )
        self.assertEqual(login_res.status_code, 200)
        token = login_res.get_json()["access_token"]
        self.assertEqual(login_res.get_json()["user"]["role"], "super_admin")

        # /auth/me & /admin/stats work with token
        me_res = self.client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.get_json()["role"], "super_admin")

        stats_res = self.client.get("/admin/stats", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(stats_res.status_code, 200)

    def test_bootstrap_rejects_username_or_email_conflict(self):
        self.store.data[(storage.USERS, "u-existing")] = {
            "username": "admin",
            "email": "other@alllocal.local",
            "role": "customer",
        }
        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": self.BOOTSTRAP_SECRET}, clear=False):
            res = self.client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": self.BOOTSTRAP_SECRET},
                json={"username": "admin", "password": "TempPassword!123"},
            )
            self.assertEqual(res.status_code, 409)

    def test_concurrent_bootstrap_allows_only_one_super_admin(self):
        def attempt(_):
            client = self.app.test_client()
            return client.post(
                "/auth/bootstrap-super-admin",
                headers={"X-Admin-Bootstrap-Secret": self.BOOTSTRAP_SECRET},
                json={"username": "admin", "password": "TempPassword!123"},
            ).status_code

        with patch.dict(os.environ, {"ADMIN_BOOTSTRAP_SECRET": self.BOOTSTRAP_SECRET}, clear=False):
            with ThreadPoolExecutor(max_workers=4) as pool:
                statuses = list(pool.map(attempt, range(6)))

        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(statuses.count(409), 5)
        self.assertEqual(len(self._users()), 1)


if __name__ == "__main__":
    unittest.main()
