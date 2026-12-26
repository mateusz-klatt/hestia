"""Alarm push registration through the web auth and device-token middleware."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from hestia import alarm, alarm_push, alarm_push_api, api_contract, auth, authz, db, store_sql, web
from hestia.budget import device_token
from tests.app_startup import quiet_startup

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
        self.path = Path(directory.name) / "test.db"
        self.enterContext(mock.patch.dict(os.environ, {
            "HESTIA_DB": str(self.path), "HESTIA_PERSIST": "sqlite",
            "HESTIA_PUBLIC_ORIGIN": "https://hestia.example.test",
            "HESTIA_APNS_KEY_ID": "", "HESTIA_APNS_TEAM_ID": "", "HESTIA_APNS_KEY_PATH": "",
            "HESTIA_APNS_TOPIC": "", "HESTIA_FCM_SERVICE_ACCOUNT_PATH": "",
            "HESTIA_BUDGET_HTTP_ENABLED": "1", device_token.FLAG: "1",
        }))
        self.enterContext(mock.patch.object(web, "_AUTH_ENABLED", True))
        self.enterContext(mock.patch.object(web, "_SESSION_SECRET", SECRET))
        engine, self.sessions = db.init_db()
        store_sql.cutover_users(engine, {"manager": "synthetic", "other-manager": "synthetic"})
        with self.sessions.begin() as session:
            session.add(db.User(username="member", password_hash="synthetic", role="viewer"))
        rt = SimpleNamespace(audit_engine=None)
        self.client = TestClient(TestServer(web.make_app(rt)))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(rt.alarm_engine.shutdown)

    def _session(self, actor):
        return auth.make_session(actor, now=web._now(), secret=SECRET)

    def _bearer(self, actor="manager"):
        return {**VERSION, "Authorization": "Bearer " + self._session(actor)}

    def _active(self):
        with self.sessions() as session:
            return list(session.scalars(select(db.PushToken).where(db.PushToken.revoked_at.is_(None))))

    def _enable_device_exchange(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)

    async def _exchange_device(self, actor, *, presence_opt_in):
        bearer = auth.make_session(actor, now=web._now(), secret=SECRET,
                                   generation=0, purpose=auth.SESSION_PURPOSE_NATIVE)
        response = await self.client.post(
            device_token.EXCHANGE_PATH, json={"device_name": "Synthetic phone", "presence_opt_in": presence_opt_in},
            headers={**VERSION, "Authorization": "Bearer " + bearer},
        )
        self.assertEqual(response.status, 200)
        return await response.json()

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

    async def test_push_bearer_requires_upgraded_session_only_in_v2_phase(self):
        legacy = self._bearer()
        for method, payload in (("POST", REGISTRATION), ("DELETE", REMOVE)):
            with self.subTest(phase="legacy", method=method):
                response = await self.client.request(method, PATH, json=payload, headers=legacy)
                self.assertEqual(response.status, 200, await response.text())

        self.assertEqual(store_sql.activate_sessions_v2(path=self.path), "activated")
        native = auth.make_session("manager", now=web._now(), secret=SECRET,
                                   generation=0, purpose=auth.SESSION_PURPOSE_NATIVE)
        headers = {**VERSION, "Authorization": "Bearer " + native}
        for method, payload, active_before in (("POST", REGISTRATION, 0), ("DELETE", REMOVE, 1)):
            with self.subTest(phase="v2", method=method):
                refused = await self.client.request(method, PATH, json=payload, headers=legacy)
                self.assertEqual(refused.status, 401, await refused.text())
                self.assertEqual(len(self._active()), active_before)
                accepted = await self.client.request(method, PATH, json=payload, headers=headers)
                self.assertEqual(accepted.status, 200, await accepted.text())
        self.assertEqual(self._active(), [])

    async def test_push_v2_browser_requires_an_upgraded_cookie_and_matching_origin(self):
        store_sql.activate_sessions_v2(path=self.path)
        browser = auth.make_session("manager", now=web._now(), secret=SECRET,
                                    generation=0, purpose=auth.SESSION_PURPOSE_BROWSER)
        cookies = {web._SESSION_COOKIE: browser}
        stale = {web._SESSION_COOKIE: self._session("manager")}
        matching = {**VERSION, "Origin": "https://hestia.example.test"}
        wrong = {**VERSION, "Origin": "https://other.example.test"}
        for method, payload in (("POST", REGISTRATION), ("DELETE", REMOVE)):
            with self.subTest(method=method):
                refused = await self.client.request(method, PATH, json=payload, cookies=stale, headers=matching)
                self.assertEqual(refused.status, 401, await refused.text())
                self.assertEqual((await refused.json())["error"], "browser_session_upgrade_required")
                for headers in (VERSION, wrong):
                    refused = await self.client.request(method, PATH, json=payload, cookies=cookies, headers=headers)
                    self.assertEqual(refused.status, 403, await refused.text())
                    self.assertEqual((await refused.json())["error"], "origin_required")
                accepted = await self.client.request(method, PATH, json=payload, cookies=cookies, headers=matching)
                self.assertEqual(accepted.status, 200, await accepted.text())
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

    async def test_an_iphone_takeover_needs_the_usual_access_and_records_no_identifiers(self):
        apple = {"provider": "apns", "env": "sandbox", "token": "a" * 64, "device_install_id": INSTALL}
        current = {"X-Hestia-Contract-Version": api_contract.PUSH_REGISTRATION_VERSION_LABEL}
        for actor, status, owner in (("manager", 200, "manager"), ("member", 403, "manager"),
                                     ("other-manager", 200, "other-manager")):
            with self.subTest(actor=actor):
                response = await self.client.post(PATH, json=apple | {"registration_id": OTHER},
                                                  headers=self._bearer(actor) | current)
                self.assertEqual(response.status, status)
                self.assertEqual([row.username for row in self._active()], [owner])
        with self.sessions() as session:
            [row] = session.scalars(select(db.Audit).where(db.Audit.action == "alarm_push_takeover"))
            self.assertEqual((row.actor, row.target, row.detail, row.result), ("other-manager", "manager", None, None))

    async def test_registration_id_is_negotiated_and_never_logged(self):
        named = {"registration_id": OTHER}
        current = {"X-Hestia-Contract-Version": api_contract.PUSH_REGISTRATION_VERSION_LABEL}
        for headers in (self._bearer(), self._bearer() | {
                "X-Hestia-Contract-Version": api_contract.PRESENCE_WITHDRAW_VERSION_LABEL}):
            for method, body in (("POST", REGISTRATION), ("DELETE", REMOVE)):
                with self.subTest(version=headers["X-Hestia-Contract-Version"], method=method):
                    refused = await self.client.request(method, PATH, json=body | named, headers=headers)
                    self.assertEqual((refused.status, (await refused.json())["error"]), (400, "alarm_invalid_request"))
        headers = self._bearer() | current
        for invalid in (None, "", "short", OTHER + "0", 7):
            with self.subTest(invalid=invalid):
                response = await self.client.post(PATH, json=REGISTRATION | {"registration_id": invalid}, headers=headers)
                self.assertEqual(response.status, 400)
        self.assertEqual(self._active(), [])
        alarm.reset_limits()
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("hestia").debug("synthetic marker")  # assertLogs needs at least one record
            self.assertEqual((await self.client.post(PATH, json=REGISTRATION | named, headers=headers)).status, 200)
            self.assertEqual([row.registration_id for row in self._active()], [OTHER])
            late = await self.client.delete(PATH, json=REMOVE | {"registration_id": INSTALL}, headers=headers)
            self.assertEqual((late.status, await late.json()), (200, {"ok": True}))
            self.assertEqual(len(self._active()), 1)
            self.assertEqual((await self.client.delete(PATH, json=REMOVE | named, headers=headers)).status, 200)
            self.assertEqual(self._active(), [])
            # An older app still registers and removes without one.
            self.assertEqual((await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())).status, 200)
            self.assertEqual([row.registration_id for row in self._active()], [None])
            self.assertEqual((await self.client.delete(PATH, json=REMOVE, headers=self._bearer())).status, 200)
            self.assertEqual(self._active(), [])
        self.assertNotIn(OTHER, "\n".join(logs.output))
        self.assertNotIn(OTHER, json.dumps(store_sql.recent_audit(db.init_db()[0])))

    async def test_catalog_alarm_view_is_sufficient_and_required_even_for_a_manager(self):
        with self.sessions.begin() as session:
            session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value=authz.POLICY_PHASE_COMPAT))
            session.add(db.PermissionGrant(username="manager", permission_id="system.manage_users"))
        denied = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual(denied.status, 403)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="manager", permission_id="system.manage_users").delete()
            session.add(db.PermissionGrant(username="manager", permission_id="alarm.view"))
        accepted = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual(accepted.status, 200)

    async def test_push_writes_recheck_alarm_view_after_reading_the_body(self):
        store_sql.activate_catalog_compat(path=self.path)
        headers = self._bearer("member")
        real_body = alarm_push_api._body

        async def revoke_view(*args):
            payload = await real_body(*args)
            with self.sessions.begin() as session:
                session.execute(db.PermissionGrant.__table__.delete().where(
                    db.PermissionGrant.username == "member", db.PermissionGrant.permission_id == alarm.PERMISSION_VIEW,
                ))
            return payload

        for method, payload in (("POST", REGISTRATION), ("DELETE", REMOVE)):
            with self.sessions.begin() as session:
                session.add(db.PermissionGrant(username="member", permission_id=alarm.PERMISSION_VIEW))
            if method == "DELETE":
                accepted = await self.client.post(PATH, json=REGISTRATION, headers=headers)
                self.assertEqual(accepted.status, 200, await accepted.text())
            with mock.patch.object(alarm_push_api, "_body", side_effect=revoke_view):
                refused = await self.client.request(method, PATH, json=payload, headers=headers)
                self.assertEqual((refused.status, (await refused.json())["error"]), (403, "auth_forbidden"))
            self.assertEqual(len(self._active()), int(method == "DELETE"))

    async def test_push_refuses_a_device_that_loses_access_after_ingress(self):
        self._enable_device_exchange()
        real_body = alarm_push_api._body

        for field, value, status, code in (
            ("issued_permissions", '["budget.receipts.view"]', 403, "auth_forbidden"),
            ("revoked_at", time.time(), 401, "device_token_revoked"),
        ):
            with self.subTest(field=field):
                device = await self._exchange_device("manager", presence_opt_in=True)
                headers = {**VERSION, "Authorization": "Bearer " + device["token"]}

                async def revoke_access(*args):
                    payload = await real_body(*args)
                    with self.sessions.begin() as session:
                        setattr(session.get(db.BudgetReceiptDeviceToken, device["token_id"]), field, value)
                    return payload

                with mock.patch.object(alarm_push_api, "_body", side_effect=revoke_access):
                    refused = await self.client.post(PATH, json=REGISTRATION | {"device_install_id": device["token_id"]},
                                                     headers=headers)
                self.assertEqual((refused.status, (await refused.json())["error"]), (status, code))
        self.assertEqual(self._active(), [])

    async def test_push_refuses_an_unsupported_policy_phase_after_ingress(self):
        real_body = alarm_push_api._body

        async def change_policy(*args):
            payload = await real_body(*args)
            with self.sessions.begin() as session:
                session.merge(db.AppMeta(key=authz.POLICY_PHASE_KEY, value="unsupported"))
            return payload

        with mock.patch.object(alarm_push_api, "_body", side_effect=change_policy):
            refused = await self.client.post(PATH, json=REGISTRATION, headers=self._bearer())
        self.assertEqual((refused.status, (await refused.json())["error"]), (503, "authorization_bridge_incompatible"))
        self.assertEqual(self._active(), [])

    async def test_a_device_registers_without_alarm_view_but_gets_no_alert(self):
        self._enable_device_exchange()
        device = await self._exchange_device("manager", presence_opt_in=True)
        self.assertTrue(device["token"].startswith(device_token.DEVICE_TOKEN_PREFIX))
        headers = {**VERSION, "Authorization": "Bearer " + device["token"]}
        own_install = {"device_install_id": device["token_id"]}
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "manager",
                db.PermissionGrant.permission_id.in_((alarm.PERMISSION_VIEW, alarm.PERMISSION_CONTROL)),
            ))
        with mock.patch.object(store_sql, "load_auth_state", wraps=store_sql.load_auth_state) as load_auth_state:
            response = await self.client.post(PATH, json=REGISTRATION | own_install, headers=headers)
            self.assertEqual(response.status, 200, await response.text())
            [row] = self._active()
            self.assertEqual(alarm_push._destinations((row.provider,)), [])
            response = await self.client.delete(PATH, json=own_install, headers=headers)
            self.assertEqual(response.status, 200, await response.text())
            load_auth_state.assert_not_called()
        reported = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers=headers)
        self.assertEqual(reported.status, 200, await reported.text())
        self.assertEqual(self._active(), [])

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
        self._enable_device_exchange()
        device = await self._exchange_device("manager", presence_opt_in=True)
        self.assertIn(alarm.PERMISSION_REPORT, device["issued_permissions"])
        headers = {**VERSION, "Authorization": "Bearer " + device["token"]}
        own_install = {"device_install_id": device["token_id"]}
        wrong_install = await self.client.post(PATH, json=REGISTRATION, headers=headers)
        self.assertEqual(wrong_install.status, 403)
        accepted = await self.client.post(PATH, json=REGISTRATION | own_install, headers=headers)
        self.assertEqual(accepted.status, 200)
        [row] = self._active()
        self.assertEqual((row.username, row.device_install_id), ("manager", device["token_id"]))
        response = await self.client.delete(PATH, json=own_install, headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self._active(), [])
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "manager", db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
            ))
        denied = await self.client.post(PATH, json=REGISTRATION | own_install, headers=headers)
        self.assertEqual(denied.status, 403)

    async def test_a_replaced_phone_keeps_its_push_while_its_person_may_report(self):
        self._enable_device_exchange()
        device = await self._exchange_device("manager", presence_opt_in=True)
        with self.sessions.begin() as session:  # replaced under 0.99.0 (#476)
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            row.issued_permissions = json.dumps(sorted(set(device["issued_permissions"]) - {alarm.PERMISSION_REPORT}))
            row.presence_replaced_at = time.time()
            session.delete(session.get(db.AlarmPresence, device["token_id"]))
        headers = {**VERSION, "Authorization": "Bearer " + device["token"]}
        own_install = {"device_install_id": device["token_id"]}
        accepted = await self.client.post(PATH, json=REGISTRATION | own_install, headers=headers)
        self.assertEqual(accepted.status, 200, await accepted.text())
        self.assertEqual((await self.client.post(PATH, json=REGISTRATION, headers=headers)).status, 403)
        with self.sessions.begin() as session:
            session.execute(db.PermissionGrant.__table__.delete().where(
                db.PermissionGrant.username == "manager", db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
            ))
        denied = await self.client.post(PATH, json=REGISTRATION | own_install, headers=headers)
        self.assertEqual(denied.status, 403)

    async def test_unscoped_legacy_and_delegated_bindings_are_denied(self):
        self._enable_device_exchange()
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="member", target_owner="manager", permission_id="budget.view"))
        unscoped = await self._exchange_device("manager", presence_opt_in=False)
        viewer = await self._exchange_device("member", presence_opt_in=True)
        self.assertNotIn(alarm.PERMISSION_REPORT, viewer["issued_permissions"])
        self.assertEqual(store_sql.set_user_role("member", "operator", path=self.path), "ok")
        delegated = await self._exchange_device("member", presence_opt_in=True)
        self.assertNotIn(alarm.PERMISSION_REPORT, unscoped["issued_permissions"])
        self.assertIn(alarm.PERMISSION_REPORT, delegated["issued_permissions"])
        self.assertEqual((delegated["actor"], delegated["owner"]), ("member", "manager"))
        legacy = unscoped | {"token": unscoped["token"].removeprefix(device_token.DEVICE_TOKEN_PREFIX)}
        for device in (unscoped, viewer, delegated, legacy):
            headers = {**VERSION, "Authorization": "Bearer " + device["token"]}
            response = await self.client.post(PATH, json=REGISTRATION | {"device_install_id": device["token_id"]},
                                              headers=headers)
            self.assertEqual(response.status, 403)
        self.assertEqual(self._active(), [])

        # Once the delegated budget grant is removed, rotating under 0.133.0 re-binds the presence-only slot to member
        # so alarm push registration and removal succeed for that self-bound device.
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="member", target_owner="manager").delete()
        member_session = auth.make_session("member", now=web._now(), secret=SECRET,
                                           generation=0, purpose=auth.SESSION_PURPOSE_NATIVE)
        rotate_resp = await self.client.post(
            device_token.EXCHANGE_PATH,
            json={"device_name": "Synthetic phone", "prior_token": delegated["token"], "presence_opt_in": True},
            headers={
                "X-Hestia-Contract-Version": api_contract.PRESENCE_ONLY_EXCHANGE_VERSION_LABEL,
                "Authorization": "Bearer " + member_session,
            },
        )
        self.assertEqual(rotate_resp.status, 200, await rotate_resp.text())
        rebound = await rotate_resp.json()
        self.assertEqual((rebound["token_id"], rebound["owner"], rebound["issued_permissions"]),
                         (delegated["token_id"], "member", [alarm.PERMISSION_REPORT]))
        rebound_headers = {**VERSION, "Authorization": "Bearer " + rebound["token"]}
        own_install = {"device_install_id": rebound["token_id"]}
        accepted = await self.client.post(PATH, json=REGISTRATION | own_install, headers=rebound_headers)
        self.assertEqual(accepted.status, 200, await accepted.text())
        [push_row] = self._active()
        self.assertEqual((push_row.username, push_row.device_install_id), ("member", rebound["token_id"]))
        removed = await self.client.delete(PATH, json=own_install, headers=rebound_headers)
        self.assertEqual(removed.status, 200, await removed.text())
        self.assertEqual(self._active(), [])
