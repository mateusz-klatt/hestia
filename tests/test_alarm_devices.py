"""Manager presence-device list, unenroll, and the configurable silent-device threshold."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from sqlalchemy import event, text

from hestia import alarm, alarm_api, api_contract, auth, authz, db, store_sql, web
from hestia.alarm import AlarmEngine
from hestia.budget import device_token
from tests.test_alarm import _Clock, _live_token, _Registry, stopped_afterwards
from tests import test_alarm_api

DAY = 86400


class DeviceEngineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.path = Path(directory.name) / "alarm-devices.db"
        os.environ["HESTIA_DB"] = str(self.path)
        self.addCleanup(lambda: os.environ.pop("HESTIA_DB", None))
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"owner": "h", "spouse": "h"})
        self.clock = _Clock()
        self.audit = []
        self.engine = AlarmEngine(
            sessions=self.sessions, clock=self.clock,
            audit=lambda actor, action, **kw: self.audit.append((actor, action, kw)),
            registry=_Registry({"18": {"type": "door"}}),
            zone=ZoneInfo("Europe/Warsaw"),
        )
        stopped_afterwards(self, self.engine)

    def _enroll(self, device_id, username="owner", **fields):
        _live_token(self.sessions, device_id, username, self.clock(), **fields)
        self.engine.enroll(device_id, username)

    def _push(self, username, install, platform, *, seen, revoked=None, token=None):
        provider, env = ("apns", "sandbox") if platform == "ios" else ("fcm", None)
        with self.sessions.begin() as session:
            session.add(db.PushToken(
                username=username, platform=platform, provider=provider,
                token=token or (install.encode().hex() + "0" * 64)[:64], env=env,
                device_install_id=install, last_seen_at=seen, revoked_at=revoked,
            ))

    def _devices(self):
        return {row["device_id"]: row for row in self.engine.list_devices()["devices"]}

    def test_threshold_defaults_to_seven_days_and_is_bounded(self):
        self.assertEqual(alarm.DEFAULT_SILENT_DEVICE_S, 7 * DAY)
        self.assertEqual(self.engine.get_settings()["silent_device_threshold_s"], 7 * DAY)
        self.assertEqual(self.engine.list_devices(), {"devices": [], "silent_device_threshold_s": 7 * DAY})
        for value in (DAY, 90 * DAY, 3 * DAY):
            with self.subTest(value=value):
                saved = self.engine.put_settings({"silent_device_threshold_s": value}, "owner")
                self.assertEqual(saved["silent_device_threshold_s"], value)
                self.assertEqual(self.engine.get_settings()["silent_device_threshold_s"], value)
        for value in (DAY - 1, 90 * DAY + 1, 0, True, "86400", 86400.0, None):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                self.engine.put_settings({"silent_device_threshold_s": value}, "owner")
            self.assertEqual(str(caught.exception), "alarm_settings_invalid")
        self.assertEqual(self.engine.get_settings()["silent_device_threshold_s"], 3 * DAY)

    def test_silence_follows_the_configured_threshold_at_its_edges(self):
        # A short stale window: lost-phone's old away report reads unknown until the device is silent.
        self.engine.put_settings({"silent_device_threshold_s": 2 * DAY, "presence_stale_s": 60}, "owner")
        self._enroll("spouse-phone", "spouse")
        self._enroll("lost-phone")
        self.engine.report_presence("lost-phone", "owner", "away")
        reported = self.clock()
        self.clock.advance(2 * DAY - 1)
        for offset, silent, reason in ((-1, False, "location_unknown"), (0, True, "member_not_counted"),
                                       (1, True, "member_not_counted")):
            with self.subTest(seconds_from_cutoff=offset):
                self.engine.report_presence("spouse-phone", "spouse", "away")
                devices = self._devices()
                self.assertEqual(devices["lost-phone"]["silent"], silent)
                self.assertEqual(devices["lost-phone"]["last_seen_at"], reported)
                self.assertFalse(devices["spouse-phone"]["silent"])
                self.assertEqual(self.engine.status_projection()["auto_idle_reason"], reason)
                status = self.engine.status()
                self.assertEqual((status["household"], status["auto_idle_reason"]), ("unknown", reason))
                self.clock.advance(1)
        # Raising the threshold brings the device back into the quorum without a report.
        self.engine.put_settings({"silent_device_threshold_s": 3 * DAY}, "owner")
        self.assertFalse(self._devices()["lost-phone"]["silent"])
        self.assertEqual(self.engine.status_projection()["household"], "unknown")
        self.assertEqual(self.engine.status()["household"], "unknown")

    def test_a_never_reporting_device_is_silent_from_enrollment(self):
        self.engine.put_settings({"silent_device_threshold_s": DAY}, "owner")
        self._enroll("quiet-phone")
        enrolled = self.clock()
        self.clock.advance(DAY - 1)
        row = self._devices()["quiet-phone"]
        self.assertEqual((row["last_seen_at"], row["state"], row["enrolled_at"], row["silent"]),
                         (None, None, enrolled, False))
        self.clock.advance(1)
        self.assertTrue(self._devices()["quiet-phone"]["silent"])

    def test_list_reports_owner_name_platform_and_skips_dropped_enrollments(self):
        store_sql.add_user("guest", "synthetic", "viewer", path=self.path)
        self._enroll("owner-iphone", device_name="Synthetic iPhone")
        self._enroll("spouse-pixel", "spouse", device_name="Synthetic Pixel")
        self._enroll("owner-tablet")
        self._enroll("revoked-phone")
        with self.sessions.begin() as session:
            session.add(db.AlarmPresence(device_id="guest-phone", username="guest"))
        _live_token(self.sessions, "guest-phone", "guest", self.clock())
        self._push("owner", "owner-iphone", "android", seen=1.0)
        self._push("owner", "owner-iphone", "ios", seen=2.0)
        self._push("spouse", "spouse-pixel", "android", seen=3.0)
        self._push("owner", "owner-tablet", "ios", seen=4.0, revoked=5.0)
        self._push("spouse", "owner-tablet", "android", seen=6.0)
        self.engine.report_presence("spouse-pixel", "spouse", "home")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, "revoked-phone").revoked_at = self.clock()
        page = self.engine.list_devices()
        self.assertEqual(page["silent_device_threshold_s"], 7 * DAY)
        self.assertEqual([row["device_id"] for row in page["devices"]],
                         ["owner-iphone", "owner-tablet", "spouse-pixel"])
        by_id = {row["device_id"]: row for row in page["devices"]}
        self.assertEqual(by_id["owner-iphone"], {
            "device_id": "owner-iphone", "username": "owner", "device_name": "Synthetic iPhone",
            "platform": "ios", "state": None, "last_seen_at": None, "enrolled_at": self.clock(),
            "silent": False, "credential_ends_at": self.clock() + 10 ** 7, "credential_ending": False,
        })
        self.assertIsNone(by_id["owner-tablet"]["platform"])
        self.assertEqual((by_id["spouse-pixel"]["platform"], by_id["spouse-pixel"]["state"],
                          by_id["spouse-pixel"]["last_seen_at"]), ("android", "home", self.clock()))
        # Listing is read-only: the revoked enrollment is skipped, not deleted.
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AlarmPresence, "revoked-phone"))

    def test_remove_device_narrows_scope_revokes_presence_only_and_keeps_legacy_tokens(self):
        budget_scope = json.dumps(sorted({"budget.receipts.view", alarm.PERMISSION_REPORT}))
        self._enroll("mixed-phone", issued_permissions=budget_scope)
        self._enroll("presence-phone", "spouse", issued_permissions=json.dumps([alarm.PERMISSION_REPORT]))
        self._enroll("legacy-phone")
        for device_id, username in (("mixed-phone", "owner"), ("presence-phone", "spouse"),
                                    ("legacy-phone", "owner")):
            with self.subTest(device=device_id):
                result = self.engine.remove_device(device_id, "manager")
                self.assertEqual((result["device_id"], result["username"]), (device_id, username))
        self.assertCountEqual(
            [(row["actor"], row["action"], row["target"], row["detail"])
             for row in store_sql.recent_audit(self.engine_db)],
            [("manager", "alarm_device_unenrolled", "mixed-phone", "owner"),
             ("manager", "alarm_device_unenrolled", "presence-phone", "spouse"),
             ("manager", "alarm_device_unenrolled", "legacy-phone", "owner"),
             ("system", "alarm_member_uncounted", "spouse", None),
             ("system", "alarm_member_uncounted", "owner", None),
             ("system", "alarm_auto_idle", None, "no_device")],
        )
        with self.sessions() as session:
            for device_id in ("mixed-phone", "presence-phone", "legacy-phone"):
                self.assertIsNone(session.get(db.AlarmPresence, device_id))
            mixed = session.get(db.BudgetReceiptDeviceToken, "mixed-phone")
            self.assertEqual((json.loads(mixed.issued_permissions), mixed.revoked_at),
                             (["budget.receipts.view"], None))
            self.assertEqual(session.get(db.BudgetReceiptDeviceToken, "presence-phone").revoked_at, self.clock())
            legacy = session.get(db.BudgetReceiptDeviceToken, "legacy-phone")
            self.assertEqual((legacy.issued_permissions, legacy.revoked_at), (None, None))
        with self.assertRaises(ValueError):
            self.engine.report_presence("mixed-phone", "owner", "home")
        self.assertEqual(self.engine.list_devices()["devices"], [])

    def test_remove_device_refuses_unknown_and_already_dropped_enrollments(self):
        with self.assertRaises(KeyError):
            self.engine.remove_device("missing-phone", "manager")
        self._enroll("revoked-phone")
        with self.sessions.begin() as session:
            session.get(db.BudgetReceiptDeviceToken, "revoked-phone").revoked_at = self.clock()
        with self.assertRaises(KeyError):
            self.engine.remove_device("revoked-phone", "manager")
        self.assertEqual(store_sql.recent_audit(self.engine_db), [])

    def test_manager_can_remove_expired_enrollment_before_replacement_is_reconciled(self):
        self._enroll("old-phone", expires_at=self.clock() + 1,
                     issued_permissions=json.dumps([alarm.PERMISSION_REPORT]))
        self.clock.advance(1)
        self._enroll("new-phone")
        self.assertIn("old-phone", self._devices())
        self.engine.remove_device("old-phone", "manager")
        self.assertEqual(list(self._devices()), ["new-phone"])
        audit, = store_sql.recent_audit(self.engine_db)
        self.assertEqual((audit["target"], audit["result"]), ("old-phone", "removed"))

    def test_audit_failure_rolls_back_unenrollment_and_revocation(self):
        self._enroll("presence-phone", issued_permissions=json.dumps([alarm.PERMISSION_REPORT]))
        with mock.patch.object(store_sql, "append_audit_in_session", side_effect=RuntimeError("test audit failure")):
            with self.assertRaisesRegex(RuntimeError, "test audit failure"):
                self.engine.remove_device("presence-phone", "manager")
        self.assertIn("presence-phone", self._devices())
        with self.sessions() as session:
            self.assertIsNone(session.get(db.BudgetReceiptDeviceToken, "presence-phone").revoked_at)

    def test_remove_device_reevaluates_arming_and_cancels_pending(self):
        self._enroll("owner-phone")
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "away")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self.clock.advance(alarm.DEFAULT_SILENT_DEVICE_S)
        self.engine.report_presence("owner-phone", "owner", "away")
        self.assertTrue(self.engine.status()["effective_armed"])
        event_id = "synthetic-pending"
        with self.sessions.begin() as session:
            session.add(alarm.AlarmEventRow(id=event_id, node=18, kind="door", occurred_at=self.clock(),
                                         state="pending", fire_at=self.clock() + 30))
        # The silent spouse phone keeps the household unknown once the only reporting phone is removed.
        result = self.engine.remove_device("owner-phone", "manager")
        self.assertFalse(result["effective_armed"])
        status = self.engine.status()
        self.assertEqual((status["household"], status["effective_armed"]), ("unknown", False))
        with self.sessions() as session:
            self.assertEqual(session.get(alarm.AlarmEventRow, event_id).state, "cancelled")
        actions = [action for _a, action, _k in self.audit]
        self.assertIn("alarm_cancelled", actions)
        self.assertEqual(actions[-1], "alarm_effective")

    def test_removing_a_home_device_arms_auto_only_once_the_member_is_left_out(self):
        self._enroll("owner-phone")
        self._enroll("spouse-phone", "spouse")
        self.engine.report_presence("owner-phone", "owner", "home")
        self.engine.report_presence("spouse-phone", "spouse", "away")
        self.assertFalse(self.engine.status()["effective_armed"])
        self.assertFalse(self.engine.remove_device("owner-phone", "manager")["effective_armed"])
        self.assertTrue(self.engine.leave_member_out("owner", True, "manager")["effective_armed"])

    def test_removing_the_last_device_never_auto_arms(self):
        for state in ("home", "away"):
            with self.subTest(state=state):
                self._enroll("owner-phone")
                self.engine.report_presence("owner-phone", "owner", state)
                self.assertEqual(self.engine.status()["effective_armed"], state == "away")
                self.assertFalse(self.engine.remove_device("owner-phone", "manager")["effective_armed"])
                status = self.engine.status()
                self.assertEqual((status["household"], status["members"], status["effective_armed"]),
                                 ("unknown", [], False))
                self.engine.set_mode("armed", "manager")
                self.assertTrue(self.engine.status()["effective_armed"])
                self.engine.set_mode("auto", "manager")

    def test_paths_match_the_contract(self):
        from hestia import api_contract
        self.assertEqual(alarm.PATH_DEVICES, api_contract.ALARM_DEVICES_PATH)
        self.assertEqual(alarm.PATH_DEVICES_UNENROLL, api_contract.ALARM_DEVICES_UNENROLL_PATH)
        self.assertEqual((alarm.MIN_SILENT_DEVICE_S, alarm.MAX_SILENT_DEVICE_S), (DAY, 90 * DAY))


NEW = {"X-Hestia-Contract-Version": api_contract.ALARM_DEVICES_VERSION_LABEL}
OLD = {"X-Hestia-Contract-Version": api_contract.MCP_CONNECTOR_VERSION_LABEL}
# Serialization of the pre-0.94.0 settings from the synthetic registry in asyncSetUp.
_OLD_SETTINGS = (
    b'{"entry_delay_s": 30, "quiet_hours": {"start": "23:00", "end": "06:00"}, '
    b'"presence_stale_s": 86400, "enabled_sensors": [{"node": 16, "kind": "motion"}, {"node": 18, "kind": "door"}]}'
)


class DeviceApiTests(unittest.IsolatedAsyncioTestCase):
    # Reuse the alarm API fixture without importing the TestCase (unittest would run it twice).
    asyncSetUp = test_alarm_api.AlarmApiTests.asyncSetUp
    headers = test_alarm_api.AlarmApiTests.headers
    _hdt1 = test_alarm_api.AlarmApiTests._hdt1
    _auth_device = test_alarm_api.AlarmApiTests._auth_device

    async def test_alarm_route_permission_matrix(self):
        registration = {"provider": "fcm", "token": "synthetic-alarm-token",
                        "device_install_id": "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"}
        view, control, manager = alarm.PERMISSION_VIEW, alarm.PERMISSION_CONTROL, "system.manage_users"
        routes = (
            ("GET", alarm.PATH_STATUS, None, view, 200),
            ("GET", alarm.PATH_SETTINGS, None, view, 200),
            ("GET", alarm.PATH_EVENTS, None, view, 200),
            ("PUT", alarm.PATH_MODE, {"mode": "armed"}, control, 200),
            ("PUT", alarm.PATH_MODE, {"mode": "disarmed"}, control, 200),
            ("PUT", alarm.PATH_MODE, {"mode": "auto"}, control, 200),
            ("POST", alarm.PATH_ACK, {"id": "synthetic-fired"}, control, 200),
            ("POST", alarm.PATH_ACK_ALL, {"through": "synthetic-fired"}, control, 200),
            ("POST", api_contract.ALARM_PUSH_PATH, registration, view, 200),
            ("DELETE", api_contract.ALARM_PUSH_PATH, {"device_install_id": registration["device_install_id"]}, view, 200),
            ("PUT", alarm.PATH_SETTINGS, {"entry_delay_s": 1}, manager, 200),
            ("GET", alarm.PATH_DEVICES, None, view, 200),
            ("POST", alarm.PATH_DEVICES_UNENROLL, {"device_id": "missing"}, manager, 404),
            ("POST", alarm.PATH_MEMBERS_LEAVE_OUT, {"username": "missing", "left_out": True}, manager, 404),
        )
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(id="synthetic-fired", node=18, kind="door", occurred_at=web._now(),
                                         state=alarm.EVENT_FIRED))

        async def verify(user, allowed, presence_status, *, legacy_own_devices=False):
            headers = {"X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION, **self.headers(user)}
            for method, path, body, permission, success in routes:
                with self.subTest(user=user, allowed=allowed, method=method, path=path, body=body):
                    response = await self.client.request(method, path, headers=headers, json=body)
                    expected = success if (permission in allowed or (
                        legacy_own_devices and method == "GET" and path == alarm.PATH_DEVICES
                    )) else 403
                    self.assertEqual(response.status, expected, await response.text())
                    if legacy_own_devices and method == "GET" and path == alarm.PATH_DEVICES:
                        self.assertTrue(api_contract.AlarmOwnDevicesPage.model_validate(await response.json()).own_only)
            for method, body, expected in (("POST", {"state": "home"}, presence_status), ("DELETE", None, 401)):
                response = await self.client.request(method, alarm.PATH_PRESENCE, headers=headers, json=body)
                self.assertEqual(response.status, expected, await response.text())

        await verify("viewer", set(), 401)
        await verify("operator", set(), 401, legacy_own_devices=True)
        await verify("admin", {view, control, manager}, 401)

        store_sql.activate_catalog_compat(path=self.path)
        for direct, allowed in (
            ([], set()), ([view], {view}), ([control], {view, control}),
            ([manager], set()), ([manager, view], {view}), ([manager, control], {view, control, manager}),
        ):
            store_sql.replace_user_grants("viewer", [
                {"permission_id": pid, "target_owner": None} for pid in direct
            ], actor="admin", path=self.path)
            await verify("viewer", allowed, 403)

    async def test_write_recheck_uses_the_routes_permission(self):
        store_sql.activate_catalog_compat(path=self.path)
        view, control, manager = alarm.PERMISSION_VIEW, alarm.PERMISSION_CONTROL, "system.manage_users"

        def grant(*ids):
            store_sql.replace_user_grants("viewer", [
                {"permission_id": pid, "target_owner": None} for pid in ids
            ], actor="admin", path=self.path)

        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(id="synthetic-unacked", node=18, kind="door", occurred_at=web._now(),
                                         state=alarm.EVENT_FIRED))
        for method, path, body, before, after in (
            ("PUT", alarm.PATH_MODE, {"mode": "armed"}, (control,), (view,)),
            ("POST", alarm.PATH_ACK, {"id": "synthetic-unacked"}, (control,), (view,)),
            ("POST", alarm.PATH_ACK_ALL, {"through": "synthetic-unacked"}, (control,), (view,)),
            ("PUT", alarm.PATH_SETTINGS, {"entry_delay_s": 99}, (control, manager), (control,)),
            ("POST", alarm.PATH_MEMBERS_LEAVE_OUT, {"username": "admin", "left_out": True}, (control, manager),
             (control,)),
        ):
            with self.subTest(path=path):
                grant(*before)

                async def revoke():
                    grant(*after)

                headers = {**self.headers("viewer"), "X-Hestia-Contract-Version": api_contract.CONTRACT_VERSION}
                refused = await self._revoked_during_body(method, path, body, headers, revoke)
                self.assertEqual((refused.status, (await refused.json())["error"]), (403, "auth_forbidden"))
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmSettings, 1).entry_delay_s, alarm.DEFAULT_ENTRY_DELAY_S)
            self.assertEqual(session.get(db.AlarmMode, 1).mode, alarm.MODE_AUTO)
            self.assertIsNone(session.get(db.AlarmEventRow, "synthetic-unacked").acked_at)

    async def test_alarm_only_stream_filters_home_updates_and_closes_on_revocation(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.replace_user_grants("viewer", [
            {"permission_id": alarm.PERMISSION_VIEW, "target_owner": None},
        ], actor="admin", path=self.path)
        ioc = {"type": "activity", "node": 16, "ts": 1.0}
        fired = {"type": "alarm", "id": "synthetic-fired", "kind": "door", "node": 18, "ts": 2.0, "state": "fired"}
        headers = {**NEW, **self.headers("viewer")}
        with mock.patch.multiple(web, SSE_IDLE_TIMEOUT=0.1, SSE_MAX_LIFETIME=5):
            response = await self.client.get("/api/events", headers=headers)
            self.assertEqual(response.status, 200)
            try:
                keepalive = await asyncio.wait_for(response.content.readuntil(b"\n\n"), 2)
                self.assertEqual(keepalive, b":keepalive\n\n")
                self.rt.event_bus.publish(ioc)
                self.rt.event_bus.publish(fired)
                payload = await test_alarm_api.AlarmApiTests._read_sse_json(self, response)
                self.assertEqual(payload, fired)
                store_sql.replace_user_grants("viewer", [], actor="admin", path=self.path)
                self.rt.event_bus.publish({**fired, "id": "synthetic-after-revocation"})
                tail = await asyncio.wait_for(response.read(), 2)
                self.assertNotIn(b"data:", tail)
            finally:
                response.release()

    async def test_member_control_accepts_native_and_same_origin_browser_sessions(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        store_sql.replace_user_grants("viewer", [
            {"permission_id": alarm.PERMISSION_CONTROL, "target_owner": None},
        ], actor="admin", path=self.path)
        native = await self.client.put(alarm.PATH_MODE, headers=self.headers("viewer"), json={"mode": "armed"})
        self.assertEqual(native.status, 200, await native.text())
        browser = auth.make_session("viewer", now=web._now(), secret=test_alarm_api.SECRET, generation=0,
                                    purpose=auth.SESSION_PURPOSE_BROWSER)
        cookie = {"Cookie": f"{web._SESSION_COOKIE}={browser}"}
        refused = await self.client.put(alarm.PATH_MODE, headers=cookie, json={"mode": "disarmed"})
        self.assertEqual((refused.status, (await refused.json())["error"]), (403, "origin_required"))
        signed = {**cookie, "Origin": str(self.client.make_url("/")).rstrip("/")}
        accepted = await self.client.put(alarm.PATH_MODE, headers=signed, json={"mode": "disarmed"})
        self.assertEqual(accepted.status, 200, await accepted.text())
        settings = await self.client.put(alarm.PATH_SETTINGS, headers=signed, json={"entry_delay_s": 1})
        self.assertEqual(settings.status, 403)

    async def test_budget_device_revoke_still_needs_alarm_manager_to_remove_another_members_presence(self):
        store_sql.activate_catalog_compat(path=self.path)
        phone = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
        _live_token(self.sessions, phone, "admin", web._now(), actor="operator",
                    issued_permissions=json.dumps([alarm.PERMISSION_REPORT, "budget.receipts.view"]))
        self.rt.alarm_engine.enroll(phone, "operator")
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="admin", permission_id="system.manage_users").delete()

        self.assertEqual(store.revoke("admin", phone), {"ok": True, "presence_kept": True})
        with self.sessions.begin() as session:
            self.assertTrue(alarm.is_enrolled(session, phone))
            session.add(db.PermissionGrant(username="admin", permission_id="system.manage_users"))
        self.assertEqual(store.revoke("admin", phone), {"ok": True, "presence_kept": False})
        with self.sessions() as session:
            self.assertFalse(alarm.is_enrolled(session, phone))

    async def test_members_see_acknowledgement_times_without_hidden_account_names(self):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.replace_user_grants("viewer", [
            {"permission_id": alarm.PERMISSION_CONTROL, "target_owner": None},
        ], actor="admin", path=self.path)
        now = web._now()
        with self.sessions.begin() as session:
            for name, actor, seconds_ago in (
                ("synthetic-latest", "admin", 5),
                ("synthetic-visible", "admin", 10),
                ("synthetic-hidden", "former-member", 15),
            ):
                session.add(db.AlarmEventRow(id=name, node=18, kind="door", occurred_at=now - seconds_ago,
                                             state=alarm.EVENT_FIRED, acked_by=actor, acked_at=now - seconds_ago))

        async def events(user):
            response = await self.client.get(alarm.PATH_EVENTS, headers=self.headers(user))
            self.assertEqual(response.status, 200, await response.text())
            return {row["id"]: row for row in (await response.json())["events"]}

        member = await events("viewer")
        self.assertEqual(member["synthetic-visible"]["acked_by"], "admin")
        self.assertIsNone(member["synthetic-hidden"]["acked_by"])
        self.assertEqual(member["synthetic-hidden"]["acked_at"], now - 15)
        self.assertEqual((await events("admin"))["synthetic-hidden"]["acked_by"], "former-member")

        repeated = await self.client.post(alarm.PATH_ACK, headers=self.headers("viewer"),
                                          json={"id": "synthetic-hidden"})
        self.assertEqual(repeated.status, 200, await repeated.text())
        self.assertIsNone((await repeated.json())["event"]["acked_by"])

    def _h(self, user, extra=NEW):
        return {**self.headers(user), **extra}

    async def _list(self, user="admin", extra=NEW):
        return await self.client.get(alarm.PATH_DEVICES, headers=self._h(user, extra))

    async def _unenroll(self, device_id, user="admin", extra=NEW):
        return await self.client.post(alarm.PATH_DEVICES_UNENROLL, json={"device_id": device_id},
                                      headers=self._h(user, extra))

    async def test_manager_lists_and_unenrolls_with_audit(self):
        device = self._hdt1()
        listed = await self._list()
        self.assertEqual(listed.status, 200, await listed.text())
        self.assertEqual(listed.headers["Cache-Control"], "no-store")
        page = api_contract.AlarmDevicesPage.model_validate(await listed.json())
        self.assertEqual(page.silent_device_threshold_s, alarm.DEFAULT_SILENT_DEVICE_S)
        row, = page.devices
        self.assertEqual((row.device_id, row.username, row.device_name, row.platform, row.state, row.silent),
                         (device["token_id"], "admin", "Vesta", None, None, False))
        removed = await self._unenroll(device["token_id"])
        self.assertEqual(removed.status, 200, await removed.text())
        result = api_contract.AlarmDeviceUnenrollResult.model_validate(await removed.json())
        self.assertEqual((result.device_id, result.username), (device["token_id"], "admin"))
        self.assertEqual([(row["actor"], row["action"], row["target"], row["detail"])
                          for row in store_sql.recent_audit(self.engine_db)],
                         [("system", "alarm_member_uncounted", "admin", None),
                          ("system", "alarm_auto_idle", None, "no_device"),
                          ("admin", "alarm_device_unenrolled", device["token_id"], "admin")])
        self.assertEqual((await (await self._list()).json())["devices"], [])
        # The presence scope is withdrawn, so the device cannot report or silently rejoin.
        refused = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"},
                                         headers=self._auth_device(device))
        self.assertEqual(refused.status, 403)
        missing = await self._unenroll(device["token_id"])
        self.assertEqual((missing.status, (await missing.json())["error"]), (404, "alarm_device_missing"))

    async def test_non_managers_devices_and_delegates_are_refused(self):
        device = self._hdt1()
        for user in ("operator", "viewer"):
            with self.subTest(user=user):
                self.assertEqual((await self._list(user)).status, 403)
                self.assertEqual((await self._unenroll(device["token_id"], user)).status, 403)
        for request in (
            self.client.get(alarm.PATH_DEVICES, headers={**self._auth_device(device), **NEW}),
            self.client.post(alarm.PATH_DEVICES_UNENROLL, json={"device_id": device["token_id"]},
                             headers={**self._auth_device(device), **NEW}),
        ):
            self.assertEqual((await request).status, 403)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.BudgetHouseholdMember(member_username="operator", owner="admin", grant_id="3" * 64))
            for permission, target in (("budget.view", "admin"), (alarm.PERMISSION_VIEW, None),
                                       (alarm.PERMISSION_CONTROL, None)):
                session.add(db.PermissionGrant(username="operator", permission_id=permission,
                                               target_owner=target))
        self.assertEqual((await self._list("operator")).status, 403)
        self.assertEqual((await self._unenroll(device["token_id"], "operator")).status, 403)
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="operator", permission_id="system.manage_users"))
        self.assertEqual((await self._list("operator")).status, 200)
        self.assertEqual((await self._unenroll("missing-phone", "operator")).status, 404)
        with self.sessions.begin() as session:
            session.query(db.PermissionGrant).filter_by(username="operator", permission_id=alarm.PERMISSION_CONTROL).delete()
        self.assertEqual((await self._list("operator")).status, 403)
        self.assertEqual((await self._unenroll(device["token_id"], "operator")).status, 403)
        self.assertEqual((await self.client.get(alarm.PATH_DEVICES, headers=NEW)).status, 401)
        self.assertEqual((await self.client.post(alarm.PATH_DEVICES_UNENROLL, headers=NEW)).status, 401)
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual((await self.client.get(alarm.PATH_DEVICES, headers=NEW)).status, 401)
        self.assertEqual((await self._list()).status, 200)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(db.AlarmPresence, device["token_id"]))

    async def _unenroll_revoked_during_body(self, device_id, headers, revoke):
        return await self._revoked_during_body(
            "POST", alarm.PATH_DEVICES_UNENROLL, {"device_id": device_id}, headers, revoke,
        )

    async def _revoked_during_body(self, method, path, body_json, headers, revoke):
        """Send the request with its body held back until ``revoke`` ran, after the ingress permission check."""
        payload = json.dumps(body_json).encode()
        checked, release = asyncio.Event(), asyncio.Event()
        real = alarm_api._require_permission

        def require(*args):
            result = real(*args)
            checked.set()
            return result

        async def body():
            yield payload[:1]
            await release.wait()
            yield payload[1:]

        with mock.patch.object(alarm_api, "_require_permission", side_effect=require):
            request = asyncio.create_task(self.client.request(
                method, path, data=body(),
                headers={**NEW, **headers, "Content-Type": "application/json", "Content-Length": str(len(payload))},
            ))
            await asyncio.wait_for(checked.wait(), 10)
        await revoke()
        release.set()
        return await asyncio.wait_for(request, 10)

    async def test_unenroll_rechecks_session_and_permissions_before_mutating(self):
        store_sql.add_user("manager", auth.hash_password("managerpw12345"), "admin", path=self.path)
        device = self._hdt1()
        device_id = device["token_id"]
        with self.sessions() as session:
            scope = session.get(db.BudgetReceiptDeviceToken, device_id).issued_permissions

        async def login():
            response = await self.client.post("/api/login", json={
                "user": "manager", "password": "managerpw12345", "bearer": True,
            })
            self.assertEqual(response.status, 200, await response.text())
            self.client.session.cookie_jar.clear()
            return {"Authorization": "Bearer " + (await response.json())["token"]}

        def drop_grant(permission):
            async def revoke():
                with self.sessions.begin() as session:
                    session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
                    session.query(db.PermissionGrant).filter_by(username="manager", permission_id=permission).delete()
            return revoke

        async def disable():
            self.assertEqual(store_sql.set_user_disabled("manager", True, path=self.path), "ok")

        for name, status in (("logout", 401), (alarm.PERMISSION_CONTROL, 403), ("system.manage_users", 403),
                             ("disabled", 401)):
            with self.subTest(revoked=name):
                headers = await login()

                async def logout():
                    self.assertEqual((await self.client.post(
                        "/api/logout", headers={**headers, "Content-Type": "application/json"},
                    )).status, 200)

                revoke = {"logout": logout, "disabled": disable}.get(name) or drop_grant(name)
                refused = await self._unenroll_revoked_during_body(device_id, headers, revoke)
                self.assertEqual((refused.status, (await refused.json())["error"]),
                                 (status, "auth_unauthenticated" if status == 401 else "auth_forbidden"))
                with self.sessions() as session:
                    self.assertIsNotNone(session.get(db.AlarmPresence, device_id))
                    token = session.get(db.BudgetReceiptDeviceToken, device_id)
                    self.assertEqual((token.issued_permissions, token.revoked_at), (scope, None))
                self.assertEqual(store_sql.recent_audit(self.engine_db), [])
            with self.sessions.begin() as session:   # restore the manager for the next case
                if name in (alarm.PERMISSION_CONTROL, "system.manage_users"):
                    session.add(db.PermissionGrant(username="manager", permission_id=name))

    async def test_mode_and_ack_recheck_the_manager_before_writing(self):
        store_sql.add_user("manager", auth.hash_password("managerpw12345"), "admin", path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        engine = self.rt.alarm_engine or alarm_api.attach_engine(self.rt)
        engine.put_settings({"entry_delay_s": 0, "enabled_sensors": [{"node": 18, "kind": "door"}]}, "admin")
        engine.set_mode("armed", "admin")
        event_id = engine.consider_trigger(18, "door")
        await engine._pending[event_id]

        async def login(user):
            response = await self.client.post("/api/login", json={
                "user": user, "password": "managerpw12345", "bearer": True,
            })
            self.assertEqual(response.status, 200, await response.text())
            self.client.session.cookie_jar.clear()
            return {"Authorization": "Bearer " + (await response.json())["token"]}

        def stored():
            with self.sessions() as session:
                row = session.get(alarm.AlarmEventRow, event_id)
                return engine.status()["mode"], row.state, row.acked_by

        writes = (
            ("PUT", alarm.PATH_MODE, {"mode": "disarmed"}),
            ("POST", alarm.PATH_ACK, {"id": event_id}),
            ("POST", alarm.PATH_ACK_ALL, {"through": event_id}),
        )
        before = stored()
        self.assertEqual(before, ("armed", alarm.EVENT_FIRED, None))
        for method, path, body in writes:
            for case in ("logout", "demoted", "disabled"):
                with self.subTest(path=path, case=case):
                    headers = {**await login("manager"), "X-Hestia-Contract-Version": "0.103.0"}

                    async def revoke():
                        if case == "logout":
                            self.assertEqual((await self.client.post(
                                "/api/logout", headers={**headers, "Content-Type": "application/json"},
                            )).status, 200)
                        elif case == "demoted":
                            self.assertEqual(store_sql.set_user_role("manager", "viewer", path=self.path), "ok")
                        else:
                            self.assertEqual(store_sql.set_user_disabled("manager", True, path=self.path), "ok")

                    refused = await self._revoked_during_body(method, path, body, headers, revoke)
                    self.assertEqual((refused.status, (await refused.json())["error"]),
                                     (403, "auth_forbidden") if case == "demoted" else (401, "auth_unauthenticated"))
                    self.assertEqual(stored(), before)
                store_sql.set_user_role("manager", "admin", path=self.path)
                store_sql.set_user_disabled("manager", False, path=self.path)
        # With the access kept, the same requests go through, and ack waits for the lock off the event loop.
        threads = []
        real = engine.ack_event

        def ack_event(*args):
            threads.append(threading.get_ident())
            return real(*args)

        patch = mock.patch.object(engine, "ack_event", side_effect=ack_event)
        patch.start()
        self.addCleanup(patch.stop)
        real_bulk = engine.ack_events_through

        def ack_events_through(*args):
            threads.append(threading.get_ident())
            return real_bulk(*args)

        patch = mock.patch.object(engine, "ack_events_through", side_effect=ack_events_through)
        patch.start()
        self.addCleanup(patch.stop)
        headers = {**await login("manager"), "X-Hestia-Contract-Version": "0.103.0"}
        for method, path, body in reversed(writes):
            response = await self.client.request(method, path, json=body, headers=headers)
            self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(stored(), ("disarmed", alarm.EVENT_FIRED, "manager"))
        self.assertEqual(len(threads), 2)
        self.assertEqual(
            [(row["actor"], row["target"], row["detail"]) for row in store_sql.recent_audit(self.engine_db)
             if row["action"] == "alarm_acked"],
            [("manager", event_id, None), ("manager", event_id, "1")],
        )
        self.assertNotIn(threading.get_ident(), threads)

    async def test_unenroll_applies_current_expiry_and_session_phase(self):
        now = web._now
        later = mock.patch.object(web, "_now", lambda: now() + 400 * DAY)
        self.addCleanup(later.stop)

        at_lock = []

        async def expire_during_body():
            later.start()

        async def expire_at_lock():
            @event.listens_for(self.engine_db, "after_cursor_execute")
            def locked(_conn, _cursor, statement, *_args):
                if statement == "BEGIN IMMEDIATE" and web._now is now:
                    later.start()
            at_lock.append(locked)

        async def cut_over():
            store_sql.activate_catalog_compat(path=self.path)
            store_sql.activate_sessions_v2(path=self.path)

        async def bump():
            with self.sessions.begin() as session:
                session.get(db.User, "admin").credential_generation += 1

        async def roll_back_phase():
            with self.sessions.begin() as session:
                session.get(db.AppMeta, "auth_session_phase").value = store_sql.SESSION_PHASE_LEGACY

        store_sql.set_user_password("admin", auth.hash_password("adminpw12345"), path=self.path)
        _live_token(self.sessions, "legacy-phone", "admin", web._now())
        self.rt.alarm_engine.enroll("legacy-phone", "admin")
        with self.sessions() as session:
            scope = session.get(db.BudgetReceiptDeviceToken, "legacy-phone").issued_permissions
            audit = len(store_sql.recent_audit(self.engine_db))
            self.assertEqual(store_sql.auth_session_phase(session), store_sql.SESSION_PHASE_LEGACY)
        for name, change in (("expired waiting for the body", expire_during_body),
                             ("expired waiting for the lock", expire_at_lock),
                             ("legacy to v2", cut_over),
                             ("a generation bump", bump),
                             ("v2 to legacy", roll_back_phase)):
            with self.subTest(name):
                if change is roll_back_phase:
                    login = await self.client.post("/api/login", json={
                        "user": "admin", "password": "adminpw12345", "bearer": True,
                    })
                    self.client.session.cookie_jar.clear()
                    headers = {"Authorization": "Bearer " + (await login.json())["token"]}
                else:
                    headers = self.headers("admin")
                refused = await self._unenroll_revoked_during_body("legacy-phone", headers, change)
                for listener in at_lock:
                    event.remove(self.engine_db, "after_cursor_execute", listener)
                at_lock.clear()
                if web._now is not now:
                    later.stop()
                self.assertEqual((refused.status, (await refused.json())["error"]), (401, "auth_unauthenticated"))
                with self.sessions() as session:
                    self.assertIsNotNone(session.get(db.AlarmPresence, "legacy-phone"))
                    token = session.get(db.BudgetReceiptDeviceToken, "legacy-phone")
                    self.assertEqual((token.issued_permissions, token.revoked_at), (scope, None))
                self.assertEqual(len(store_sql.recent_audit(self.engine_db)), audit)

    async def test_device_routes_report_outages_as_json_503(self):
        device = self._hdt1()
        with mock.patch.object(self.rt.alarm_engine, "list_devices", side_effect=authz.PolicyPhaseUnsupported("x")):
            unsupported = await self._list()
        self.assertEqual((unsupported.status, (await unsupported.json())["error"]),
                         (503, "authorization_bridge_incompatible"))
        with self.sessions.begin() as session:
            session.execute(text("ALTER TABLE alarm_presence RENAME TO alarm_presence_moved"))
        for request in (self._list, lambda: self._unenroll(device["token_id"])):
            with self.assertLogs("hestia.alarm_api", "WARNING"):
                response = await request()
            self.assertEqual((response.status, await response.json()),
                             (503, {"ok": False, "error": "alarm_unavailable"}))

    async def test_device_routes_require_the_negotiated_contract(self):
        device = self._hdt1()
        for extra in ({}, OLD, {"X-Hestia-Contract-Version": "nope"}, {"X-Hestia-Contract-Version": "9.0.0"}):
            with self.subTest(header=extra):
                for response in (await self._list(extra=extra), await self._unenroll(device["token_id"], extra=extra)):
                    self.assertEqual((response.status, (await response.json())["error"]),
                                     (400, "contract_version_invalid"))
        for body in ({}, {"device_id": ""}, {"device_id": 7}, {"device_id": "x", "extra": 1}):
            with self.subTest(body=body):
                bad = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json=body, headers=self._h("admin"))
                self.assertEqual((bad.status, (await bad.json())["error"]), (400, "alarm_invalid_request"))
        with mock.patch.object(alarm, "take_quota", return_value=9):
            limited = await self._unenroll(device["token_id"])
        self.assertEqual((limited.status, limited.headers["Retry-After"]), (429, "9"))

    async def test_cookie_unenroll_requires_origin_but_native_bearer_does_not(self):
        store_sql.set_user_password("admin", auth.hash_password("adminpw12345"), path=self.path)
        origin = f"http://{self.client.host}:{self.client.port}"
        for phase in ("legacy", "v2"):
            with self.subTest(session_phase=phase):
                if phase == "legacy":
                    device = {"token_id": "legacy-phone"}
                    _live_token(self.sessions, "legacy-phone", "admin", web._now())
                    self.rt.alarm_engine.enroll("legacy-phone", "admin")
                else:
                    device = self._hdt1()
                with self.sessions() as session:
                    self.assertEqual(store_sql.auth_session_phase(session) == store_sql.SESSION_PHASE_V2,
                                     phase == "v2")
                login = await self.client.post("/api/login", json={"user": "admin", "password": "adminpw12345"})
                self.assertEqual(login.status, 200, await login.text())
                cookie = {"Cookie": f"hestia_session={login.cookies['hestia_session'].value}"}
                self.client.session.cookie_jar.clear()
                body = {"device_id": device["token_id"]}
                for headers in ({**cookie, **NEW}, {**cookie, **NEW, "Origin": "https://evil.example.test"}):
                    refused = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json=body, headers=headers)
                    self.assertEqual((refused.status, (await refused.json())["error"]), (403, "origin_required"))
                text_body = await self.client.post(
                    alarm.PATH_DEVICES_UNENROLL, data=json.dumps(body),
                    headers={**cookie, **NEW, "Origin": origin, "Content-Type": "text/plain"},
                )
                self.assertEqual(text_body.status, 415)
                listed = await self.client.get(alarm.PATH_DEVICES, headers={**cookie, **NEW})
                self.assertEqual(listed.status, 200, await listed.text())
                allowed = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json=body,
                                                 headers={**cookie, **NEW, "Origin": origin})
                self.assertEqual(allowed.status, 200, await allowed.text())
        native = await self.client.post("/api/login", json={"user": "admin", "password": "adminpw12345",
                                                            "bearer": True})
        bearer = {"Authorization": "Bearer " + (await native.json())["token"], **NEW}
        self.client.session.cookie_jar.clear()
        device = self._hdt1()
        allowed = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json={"device_id": device["token_id"]},
                                         headers=bearer)
        self.assertEqual(allowed.status, 200, await allowed.text())

    async def test_settings_threshold_is_negotiated_and_old_payloads_are_byte_identical(self):
        await self.client.put(alarm.PATH_SETTINGS, json={"silent_device_threshold_s": 2 * DAY},
                              headers=self._h("admin"))
        for extra in ({}, OLD, {"X-Hestia-Contract-Version": "0.92.0"}, {"X-Hestia-Contract-Version": "nope"}):
            with self.subTest(header=extra):
                old = await self.client.get(alarm.PATH_SETTINGS, headers=self._h("admin", extra))
                self.assertEqual((old.status, await old.read()), (200, _OLD_SETTINGS))
                api_contract.AlarmSettings.model_validate_json(_OLD_SETTINGS)
                saved = await self.client.put(alarm.PATH_SETTINGS, json={"entry_delay_s": 30},
                                              headers=self._h("admin", extra))
                self.assertEqual((saved.status, await saved.read()), (200, b'{"ok": true, ' + _OLD_SETTINGS[1:]))
                refused = await self.client.put(alarm.PATH_SETTINGS, json={"silent_device_threshold_s": 86400},
                                                headers=self._h("admin", extra))
                self.assertEqual((refused.status, await refused.json()),
                                 (400, {"ok": False, "error": "alarm_invalid_request"}))
        current = await self.client.get(alarm.PATH_SETTINGS, headers=self._h("admin"))
        self.assertEqual((await current.json())["silent_device_threshold_s"], 2 * DAY)
        for value in (DAY - 1, 90 * DAY + 1, True, "86400", 86400.0, 86400.5, None):
            with self.subTest(value=value):
                bad = await self.client.put(alarm.PATH_SETTINGS, json={"silent_device_threshold_s": value},
                                            headers=self._h("admin"))
                self.assertEqual((bad.status, (await bad.json())["error"]), (400, "alarm_invalid_request"))
        for value in (DAY, 90 * DAY):
            saved = await self.client.put(alarm.PATH_SETTINGS, json={"silent_device_threshold_s": value},
                                          headers=self._h("admin"))
            self.assertEqual(saved.status, 200, await saved.text())
            result = api_contract.AlarmSettingsResult.model_validate(await saved.json())
            self.assertEqual(result.silent_device_threshold_s, value)
        self.assertEqual((await (await self._list()).json())["silent_device_threshold_s"], 90 * DAY)

    async def test_members_see_only_their_own_devices_from_0_127_0(self):
        own_hdr = {"X-Hestia-Contract-Version": api_contract.ALARM_OWN_DEVICES_VERSION_LABEL}
        admin_phone = self._hdt1()
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.User(username="other", password_hash="unused", role="operator", disabled=False))
            session.flush()
            session.add(db.BudgetHouseholdMember(member_username="operator", owner="admin", grant_id="4" * 64))
            session.add(db.PermissionGrant(username="operator", permission_id="budget.view", target_owner="admin"))
            session.add(db.PermissionGrant(username="operator", permission_id=alarm.PERMISSION_VIEW))
            session.add(db.PermissionGrant(username="other", permission_id=alarm.PERMISSION_REPORT))
        op_store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=test_alarm_api.SECRET)
        op_phone = op_store.exchange(
            "operator", "Member Phone", generation=0, delegated=True, presence_opt_in=True,
        )
        # Another phone belonging to admin must not leak anywhere in operator's response.
        self.assertNotEqual(op_phone["token_id"], admin_phone["token_id"])
        # Capabilities advertise alarm_own_devices only from 0.128.0.
        old_cap = await (await self.client.get("/api/me/capabilities", headers=self._h("operator", NEW))).json()
        self.assertNotIn("alarm_own_devices", old_cap)
        for user, expected in (("operator", True), ("other", True), ("viewer", False)):
            cap = await (await self.client.get("/api/me/capabilities", headers=self._h(user, own_hdr))).json()
            self.assertIs(cap.get("alarm_own_devices"), expected, user)
        self.assertEqual((await self.client.get("/api/me/capabilities", headers=own_hdr)).status, 401)
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            unauth_cap = await (await self.client.get("/api/me/capabilities", headers=own_hdr)).json()
            self.assertIs(unauth_cap.get("alarm_own_devices"), False)
        # Operator (alarm.view) gets only their own phone with minimal fields.
        resp = await self._list("operator", own_hdr)
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        body = await resp.json()
        page = api_contract.AlarmOwnDevicesPage.model_validate(body)
        self.assertTrue(page.own_only)
        self.assertEqual(len(page.devices), 1)
        row, = page.devices
        self.assertEqual(row.device_name, "Member Phone")
        self.assertTrue(row.counted)
        self.assertNotIn(admin_phone["token_id"], json.dumps(body))
        self.assertNotIn("admin", json.dumps(body))
        self.assertNotIn("Vesta", json.dumps(body))
        # Member with only presence.report also gets 200 with only their own phones (empty here).
        other_resp = await self._list("other", own_hdr)
        self.assertEqual(other_resp.status, 200)
        self.assertEqual((await other_resp.json()), {"own_only": True, "devices": []})
        # Viewer with neither permission gets 403.
        self.assertEqual((await self._list("viewer", own_hdr)).status, 403)
        # Device tokens and older versions stay 403.
        self.assertEqual((await self.client.get(alarm.PATH_DEVICES, headers={
            **self._auth_device(op_phone), **own_hdr})).status, 403)
        self.assertEqual((await self._list("operator", NEW)).status, 403)
        # Sliding limit earlier than hard limit drives credential_ends_at and credential_ending.
        soon = web._now() + 5 * DAY
        with self.sessions.begin() as session:
            tok = session.get(db.BudgetReceiptDeviceToken, op_phone["token_id"])
            tok.expires_at = soon
            tok.hard_expires_at = soon + 100 * DAY
        body = await (await self._list("operator", own_hdr)).json()
        row, = api_contract.AlarmOwnDevicesPage.model_validate(body).devices
        self.assertEqual((row.credential_ends_at, row.credential_ending), (soon, True))
        # Manager still gets full AlarmDevicesPage at 0.128.0 with min(expires_at, hard_expires_at).
        mgr = api_contract.AlarmDevicesPage.model_validate(await (await self._list("admin", own_hdr)).json())
        self.assertEqual(len(mgr.devices), 2)
        op_mgr_row = next(d for d in mgr.devices if d.device_id == op_phone["token_id"])
        self.assertEqual((op_mgr_row.credential_ends_at, op_mgr_row.credential_ending), (soon, True))
        # Legacy policy phase mirrors presence.report: operators see only their own phones, viewers stay refused.
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_LEGACY
        self.assertIs((await (await self.client.get("/api/me/capabilities", headers=self._h("operator", own_hdr))).json())
                      .get("alarm_own_devices"), True)
        self.assertIs((await (await self.client.get("/api/me/capabilities", headers=self._h("viewer", own_hdr))).json())
                      .get("alarm_own_devices"), False)
        legacy_op = await self._list("operator", own_hdr)
        self.assertEqual(legacy_op.status, 200)
        self.assertTrue(api_contract.AlarmOwnDevicesPage.model_validate(await legacy_op.json()).own_only)
        self.assertEqual((await self._list("operator", NEW)).status, 403)
        self.assertEqual((await self._list("viewer", own_hdr)).status, 403)

    async def test_devices_route_refuses_unauthenticated_and_auth_off_at_0_127_0(self):
        own_hdr = {"X-Hestia-Contract-Version": api_contract.ALARM_OWN_DEVICES_VERSION_LABEL}
        self.assertEqual((await self.client.get(alarm.PATH_DEVICES, headers=own_hdr)).status, 401)
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual((await self.client.get(alarm.PATH_DEVICES, headers=own_hdr)).status, 401)

    async def test_devices_route_reports_incompatible_phase_as_503(self):
        own_hdr = {"X-Hestia-Contract-Version": api_contract.ALARM_OWN_DEVICES_VERSION_LABEL}
        with mock.patch.object(alarm, "manager_permitted", side_effect=authz.PolicyPhaseUnsupported("unsupported")):
            self.assertEqual((await self._list("admin", own_hdr)).status, 503)

    async def test_superseded_silent_enrollment_is_not_marked_credential_ending(self):
        own_hdr = {"X-Hestia-Contract-Version": api_contract.ALARM_OWN_DEVICES_VERSION_LABEL}
        self._hdt1()
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.BudgetHouseholdMember(member_username="operator", owner="admin", grant_id="4" * 64))
            session.add(db.PermissionGrant(username="operator", permission_id="budget.view", target_owner="admin"))
            session.add(db.PermissionGrant(username="operator", permission_id=alarm.PERMISSION_VIEW))
        moment = [web._now()]
        op_store = device_token.DeviceTokenStore(
            self.sessions, clock=lambda: moment[0], session_secret=test_alarm_api.SECRET,
        )
        older = op_store.exchange("operator", "Member Phone", generation=0, delegated=True, presence_opt_in=True)
        soon = moment[0] + 5 * DAY
        with self.sessions.begin() as session:
            tok = session.get(db.BudgetReceiptDeviceToken, older["token_id"])
            tok.expires_at = soon
            tok.hard_expires_at = soon + 100 * DAY
        moment[0] += 10
        newer = op_store.exchange("operator", "Member Phone", generation=0, delegated=True, presence_opt_in=True)
        self.assertNotEqual(older["token_id"], newer["token_id"])

        own_page = api_contract.AlarmOwnDevicesPage.model_validate(await (await self._list("operator", own_hdr)).json())
        self.assertEqual([row.credential_ending for row in own_page.devices], [False, False])
        mgr_page = api_contract.AlarmDevicesPage.model_validate(await (await self._list("admin", own_hdr)).json())
        by_id = {row.device_id: row.credential_ending for row in mgr_page.devices}
        self.assertEqual((by_id[older["token_id"]], by_id[newer["token_id"]]), (False, False))

        # If the older phone still reports after the newer pairing, both are real phones and the older one warns.
        with self.sessions.begin() as session:
            session.get(db.AlarmPresence, older["token_id"]).reported_at = moment[0] + 1
        own_after = api_contract.AlarmOwnDevicesPage.model_validate(await (await self._list("operator", own_hdr)).json())
        self.assertCountEqual([row.credential_ending for row in own_after.devices], [True, False])


if __name__ == "__main__":
    unittest.main()
