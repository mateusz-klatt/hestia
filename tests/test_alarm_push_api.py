"""Alarm push registration through the web auth and device-token middleware."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from hestia import alarm, alarm_push, api_contract, auth, authz, db, store_sql, web
from hestia.budget import device_token

PATH = api_contract.ALARM_PUSH_PATH
VERSION = {"X-Hestia-Contract-Version": "0.91.0"}
SECRET = b"synthetic-push-session-key"
INSTALL = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb"
REGISTRATION = {"provider": "fcm", "token": "synthetic-registration", "device_install_id": INSTALL}
REMOVE = {"device_install_id": INSTALL}


class AlarmPushApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.addCleanup(alarm.reset_limits)
        alarm.reset_limits()
        self.enterContext(mock.patch.dict(os.environ, {
            "HESTIA_DB": str(Path(directory.name) / "test.db"), "HESTIA_PERSIST": "sqlite",
            "HESTIA_PUBLIC_ORIGIN": "https://hestia.example.test",
            "HESTIA_APNS_KEY_ID": "", "HESTIA_APNS_TEAM_ID": "", "HESTIA_APNS_KEY_PATH": "",
            "HESTIA_APNS_TOPIC": "", "HESTIA_FCM_SERVICE_ACCOUNT_PATH": "",
        }))
        self.enterContext(mock.patch.object(web, "_AUTH_ENABLED", True))
        self.enterContext(mock.patch.object(web, "_SESSION_SECRET", SECRET))
        engine, self.sessions = db.init_db()
        store_sql.cutover_users(engine, {"manager": "synthetic", "other-manager": "synthetic"})
        with self.sessions.begin() as session:
            session.add(db.User(username="member", password_hash="synthetic", role="viewer"))
        self.client = TestClient(TestServer(web.make_app(SimpleNamespace(audit_engine=None))))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def _session(self, actor):
        return auth.make_session(actor, now=web._now(), secret=SECRET)

    def _bearer(self, actor="manager"):
        return {**VERSION, "Authorization": "Bearer " + self._session(actor)}

    def _active(self):
        with self.sessions() as session:
            return list(session.scalars(select(db.PushToken).where(db.PushToken.revoked_at.is_(None))))

    def _device_headers(self, owner, actor, scopes, *, install=INSTALL, seed=1):
        encoded = base64.urlsafe_b64encode(bytes([seed]) * device_token._TOKEN_BYTES).rstrip(b"=").decode()
        bearer = device_token.DEVICE_TOKEN_PREFIX + encoded
        digest = device_token._session_mac(SECRET, device_token._DEVICE_TOKEN_DOMAIN, bearer)
        now = web._now()
        with self.sessions.begin() as session:
            session.add(db.BudgetReceiptDeviceToken(
                id=install, owner=owner, actor=actor, device_name="Synthetic phone", token_hmac=digest,
                issued_permissions=json.dumps(scopes), created_at=now, expires_at=now + 600,
                hard_expires_at=now + 600, sliding_written_at=now,
            ))
        return {**VERSION, "Authorization": "Bearer " + bearer}

    async def test_manager_sessions_auth_and_cookie_origin(self):
        for actor, status in ((None, 401), ("member", 403), ("manager", 200)):
            with self.subTest(actor=actor):
                headers = self._bearer(actor) if actor else VERSION
                response = await self.client.post(PATH, json=REGISTRATION, headers=headers)
                self.assertEqual(response.status, status)
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
            self.assertEqual(response.status, 401)
        cookies = {web._SESSION_COOKIE: self._session("manager")}
        for origin, status in ((None, 403), ("https://other.example.test", 403), ("https://hestia.example.test", 200)):
            with self.subTest(origin=origin):
                headers = {**VERSION, "Origin": origin} if origin else VERSION
                response = await self.client.delete(PATH, json=REMOVE, cookies=cookies, headers=headers)
                self.assertEqual(response.status, status)
        self.assertEqual(self._active(), [])

    async def test_contract_ownership_and_sql_failure(self):
        for version in ("", "0.90.0", "invalid"):
            with self.subTest(version=version):
                headers = self._bearer()
                if version:
                    headers.update({"X-Hestia-Contract-Version": version})
                else:
                    del headers["X-Hestia-Contract-Version"]
                response = await self.client.post(PATH, json=REGISTRATION, headers=headers)
                self.assertEqual(response.status, 400)
        for invalid in (REGISTRATION | {"username": "other-manager"}, REGISTRATION | {"provider": "apns"},
                        REGISTRATION | {"device_install_id": "invalid"}, REGISTRATION | {"env": "sandbox"}):
            with self.subTest(invalid=invalid):
                response = await self.client.post(PATH, json=invalid, headers=self._bearer())
                self.assertEqual(response.status, 400)
        saved = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual(saved.status, 200)
        api_contract.AlarmOk.model_validate(await saved.json())
        response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer("other-manager"))
        self.assertEqual(response.status, 409)
        response = await self.client.delete(PATH, json=REMOVE, headers=self._bearer("other-manager"))
        self.assertEqual(response.status, 200)
        [row] = self._active()
        self.assertEqual(row.username, "manager")
        with mock.patch.object(alarm_push, "register_token", side_effect=SQLAlchemyError("synthetic-registration")):
            response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
            self.assertEqual(response.status, 503)
            self.assertEqual((await response.json())["error"], "alarm_push_unavailable")

    async def test_catalog_alarm_view_required_even_for_legacy_admin(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
        denied = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual(denied.status, 403)
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="manager", permission_id="alarm.view"))
        accepted = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual(accepted.status, 200)

    async def test_rate_limit_is_shared_across_methods_and_scoped_to_user(self):
        with mock.patch("hestia.alarm_push_api.time.time", return_value=1000):
            for _ in range(5):
                response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
                self.assertEqual(response.status, 200)
                response = await self.client.delete(PATH, json=REMOVE, headers=self._bearer())
                self.assertEqual(response.status, 200)
            response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
            self.assertEqual(response.status, 429)
            self.assertEqual(response.headers["Retry-After"], "60")
            self.assertEqual((await response.json())["error"], "alarm_rate_limited")
            response = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer("other-manager"))
            self.assertEqual(response.status, 200)

    async def test_presence_credentials_can_only_mutate_their_binding(self):
        headers = self._device_headers("member", "member", ["presence.report"])
        wrong_install = await self.client.post(PATH, json=REGISTRATION | {"device_install_id": OTHER}, headers=headers)
        self.assertEqual(wrong_install.status, 403)
        accepted = await self.client.post(PATH, json=REGISTRATION, headers=headers)
        self.assertEqual(accepted.status, 200)
        [row] = self._active()
        self.assertEqual((row.username, row.device_install_id), ("member", INSTALL))
        self.assertEqual(alarm_push._destinations(("fcm",)), [])
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
        response = await self.client.delete(PATH, json=REMOVE, headers=headers)
        self.assertEqual(response.status, 403)
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", permission_id="presence.report"))
        response = await self.client.delete(PATH, json=REMOVE, headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self._active(), [])

    async def test_receipt_only_and_delegated_bindings_are_denied(self):
        receipt = self._device_headers("manager", "manager", ["budget.view"])
        delegated = self._device_headers("manager", "member", ["presence.report"], install=OTHER, seed=2)
        legacy = {**VERSION, "Authorization": receipt["Authorization"].replace(device_token.DEVICE_TOKEN_PREFIX, "")}
        for headers in (receipt, delegated, legacy):
            response = await self.client.post(PATH, json=REGISTRATION, headers=headers)
            self.assertEqual(response.status, 403)
        self.assertEqual(self._active(), [])
        # A non-hdt1 credential is rejected before the legacy receipt key is needed.
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        self.assertEqual(store.identify(legacy["Authorization"].removeprefix("Bearer "), slide=False,
                                        presence_binding=True), {"status": "unknown"})
