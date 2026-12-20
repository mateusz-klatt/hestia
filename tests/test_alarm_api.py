"""HTTP, permissions, rate limits, coordinates, SSE gating, and device-token presence."""
from __future__ import annotations

from contextlib import contextmanager
import asyncio
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
from sqlalchemy import delete, text
from sqlalchemy.exc import OperationalError

from hestia import alarm, alarm_api, api_contract, auth, authz, db, proxy, store_sql, web
from hestia.budget import device_token
from tests.app_startup import quiet_startup
from tests.test_alarm import _live_token

SECRET = b"alarm-api-test-secret"


class _Req:
    def __init__(self, data=None):
        self._data = data or {}

    def get(self, key, default=None):
        return self._data.get(key, default)


class HelperTests(unittest.TestCase):
    def test_actor_device_id_and_sse_filters(self):
        def require(req, permission):
            req.method, req.path = {
                alarm.PERMISSION_VIEW: ("GET", alarm.PATH_STATUS),
                alarm.PERMISSION_REPORT: ("POST", alarm.PATH_PRESENCE),
                alarm.PERMISSION_CONTROL: ("PUT", alarm.PATH_MODE),
            }[permission]
            return alarm_api._require_permission(req)

        self.assertEqual(alarm_api._actor(_Req()), "anonymous")
        self.assertEqual(alarm_api._actor(_Req({web._USER_KEY: "admin"})), "admin")
        self.assertEqual(alarm_api._actor(_Req({
            device_token.ACTOR_REQUEST_KEY: "phone", web._USER_KEY: "admin",
        })), "phone")
        with self.assertRaises(ValueError):
            alarm_api._device_id(_Req(), "admin")
        self.assertEqual(alarm_api._device_id(_Req({device_token.REQUEST_KEY: "tid-1"}), "admin"), "tid-1")
        with mock.patch.object(web, "_AUTH_ENABLED", True):
            self.assertEqual(require(_Req(), "presence.report").status, 401)
            self.assertEqual(require(_Req(), "alarm.view").status, 401)
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual(require(
                _Req({web._USER_KEY: "admin"}), "alarm.view",
            ).status, 401)
        event = {"type": "alarm", "id": "a", "kind": "door", "node": 18, "ts": 1.0, "state": "fired"}
        self.assertIsNone(web._filter_sse_event(event, include_crib_extras=True, include_crib_battery=True))
        self.assertIsNone(web._filter_sse_event(
            event, include_crib_extras=True, include_crib_battery=True, include_alarm=True, allow_alarm=False,
        ))
        self.assertEqual(web._filter_sse_event(
            event, include_crib_extras=True, include_crib_battery=True, include_alarm=True, allow_alarm=True,
        ), event)
        self.assertEqual(web._filter_sse_event(
            {"type": "activity", "node": 1, "ts": 1.0},
            include_crib_extras=False, include_crib_battery=False,
        )["type"], "activity")
        self.assertEqual(web._sse_payload(None, include_crib_extras=False, include_crib_battery=False), b":keepalive\n\n")
        self.assertIsNone(web._sse_payload(
            event, include_crib_extras=False, include_crib_battery=False, include_alarm=True, allow_alarm=False,
        ))
        self.assertEqual(web._sse_permissions(_Req()), (True, False))
        token_req = _Req({
            device_token.REQUEST_KEY: "tid",
            device_token.ACTOR_REQUEST_KEY: "admin",
            device_token.PERMISSIONS_REQUEST_KEY: frozenset({alarm.PERMISSION_REPORT}),
        })
        unscoped = _Req({
            device_token.REQUEST_KEY: "tid",
            device_token.ACTOR_REQUEST_KEY: "admin",
        })
        session_req = _Req({web._USER_KEY: "admin"})

        @contextmanager
        def snapshot():
            yield object()

        with mock.patch.object(web, "_AUTH_ENABLED", True), \
             mock.patch.object(store_sql, "authorization_snapshot", snapshot):
            with mock.patch.object(authz, "require_supported_policy_phase", return_value=authz.POLICY_PHASE_COMPAT):
                with mock.patch.object(authz, "authorize", return_value=True):
                    self.assertIsNone(require(token_req, "presence.report"))
                    self.assertIsNone(require(session_req, "alarm.view"))
                    self.assertEqual(require(unscoped, "presence.report").status, 403)
                with mock.patch.object(authz, "authorize", return_value=False):
                    denied = require(token_req, "presence.report")
                    self.assertEqual(denied.status, 403)
                    self.assertEqual(require(session_req, "alarm.control").status, 403)
                self.assertEqual(require(token_req, "alarm.view").status, 403)
                with mock.patch.object(authz, "authorize", side_effect=lambda _s, _a, pid, **_k: pid != "system.manage_users"):
                    self.assertIsNone(require(session_req, "alarm.view"))
            with mock.patch.object(authz, "require_supported_policy_phase",
                                   side_effect=authz.PolicyPhaseUnsupported("x")):
                self.assertEqual(require(token_req, "presence.report").status, 503)
            with mock.patch.object(authz, "require_supported_policy_phase",
                                   side_effect=store_sql.SessionPhaseUnsupported("x")):
                self.assertEqual(require(session_req, "alarm.view").status, 503)
            with mock.patch.object(authz, "require_supported_policy_phase", return_value=authz.POLICY_PHASE_LEGACY):
                with mock.patch.object(authz, "project_legacy_role", return_value="admin"):
                    self.assertIsNone(require(session_req, "alarm.view"))
                with mock.patch.object(authz, "project_legacy_role", return_value="viewer"):
                    self.assertEqual(require(session_req, "alarm.view").status, 403)
        for role, expected in (("admin", (True, True)), ("viewer", (True, False)), (None, (False, False))):
            state = SimpleNamespace(role=role, policy_phase=authz.POLICY_PHASE_LEGACY)
            with mock.patch.object(store_sql, "load_auth_state", return_value=state):
                self.assertEqual(web._sse_permissions(session_req), expected)
        with mock.patch.object(store_sql, "load_auth_state", side_effect=authz.PolicyPhaseUnsupported("x")):
            self.assertEqual(web._sse_permissions(session_req), (False, False))
        self.assertNotIn(("PUT", alarm.PATH_MODE), web._CORE_BROWSER_ROUTES)
        self.assertIn(("PUT", alarm.PATH_MODE), web._NATIVE_OR_BROWSER_MUTATION_ROUTES)
        self.assertIn(("PUT", alarm.PATH_SETTINGS), web._CORE_BROWSER_MUTATION_ROUTES)
        self.assertNotIn(("POST", alarm.PATH_ACK), web._CORE_BROWSER_ROUTES)
        self.assertIn(("POST", alarm.PATH_ACK), web._NATIVE_OR_BROWSER_MUTATION_ROUTES)

    def test_attach_engine_creates_and_backfills(self):
        with mock.patch.object(alarm.AlarmEngine, "recover") as recover:
            created = alarm_api.attach_engine(SimpleNamespace())
            self.assertIsInstance(created, alarm.AlarmEngine)
            recover.assert_called()
            recover.reset_mock()
            with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
                alarm_api.attach_engine(SimpleNamespace())
            recover.assert_called()
            again = alarm_api.attach_engine(SimpleNamespace(alarm_engine=created))
            self.assertIs(again, created)
            existing = alarm.AlarmEngine()
            existing.event_bus = None
            existing.registry = None
            existing._audit = None
            existing._recovered = False
            bus = proxy.EventBus()
            registry = SimpleNamespace(nodes={})
            with mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}):
                filled = alarm_api.attach_engine(SimpleNamespace(
                    alarm_engine=existing, event_bus=bus, registry=registry, audit_engine=object(),
                ))
            self.assertIs(filled.event_bus, bus)
            self.assertIs(filled.registry, registry)
            self.assertIsNotNone(filled._audit)
            filled._audit("admin", "alarm_presence")
        silent = alarm_api._rt_audit(SimpleNamespace())
        self.assertIsNone(silent("admin", "alarm_presence"))

    def test_decide_rejects_unscoped_modern_presence(self):
        store = mock.Mock()
        store.identify.return_value = {
            "status": "ok", "owner": "admin", "actor": "admin", "token_id": "tid",
            "permissions": frozenset({"budget.view"}),
        }
        with mock.patch.object(device_token, "open_store", return_value=store):
            decision = device_token.decide(
                "POST", alarm.PATH_PRESENCE,
                {"Authorization": "Bearer hdt1." + "A" * 43}, {}, SECRET, 0,
            )
        self.assertEqual(decision["action"], "response")
        self.assertEqual(decision["status"], 403)


class AlarmApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        self.addCleanup(alarm.reset_limits)
        self.addCleanup(device_token.reset_limits)
        self.path = Path(directory.name) / "alarm-api.db"
        self.rule_key = Path(directory.name) / "rule.key"
        self.rule_key.write_bytes(os.urandom(32))
        self.rule_key.chmod(0o600)
        patches = [
            mock.patch.dict(os.environ, {
                "HESTIA_DB": str(self.path),
                "HESTIA_PERSIST": "sqlite",
                "HESTIA_SESSION_SECRET": SECRET.decode(),
                device_token.FLAG: "1",
                "HESTIA_BUDGET_HTTP_ENABLED": "1",
                device_token._RULE_KEY_FILE: str(self.rule_key),
            }),
            mock.patch.object(web, "_AUTH_ENABLED", True),
            mock.patch.object(web, "_SESSION_SECRET", SECRET),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.engine_db, self.sessions = db.init_db(self.path)
        store_sql.cutover_users(self.engine_db, {"admin": "unused"})
        with self.sessions.begin() as session:
            session.add(db.User(username="operator", password_hash="unused", role="operator", disabled=False))
            session.add(db.User(username="viewer", password_hash="unused", role="viewer", disabled=False))
        self.rt = SimpleNamespace(
            event_bus=proxy.EventBus(),
            registry=SimpleNamespace(nodes={"18": {"type": "door"}, "16": {"type": "motion"}}, mode="proxy"),
            audit_engine=None,
        )
        self.client = TestClient(TestServer(web.make_app(self.rt)))
        with quiet_startup():
            await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

        async def _shutdown_alarm():
            engine = getattr(self.rt, "alarm_engine", None)
            if engine is not None:
                await engine.shutdown()
        self.addAsyncCleanup(_shutdown_alarm)

    def headers(self, user):
        with self.sessions() as session:
            v2 = {}
            if store_sql.auth_session_phase(session) == store_sql.SESSION_PHASE_V2:
                v2 = {"generation": int(session.get(db.User, user).credential_generation),
                      "purpose": auth.SESSION_PURPOSE_NATIVE}
        return {"Authorization": "Bearer " + auth.make_session(user, now=web._now(), secret=SECRET, **v2)}

    def _device(self):
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        issued = store.issue_code("admin")
        return store.redeem(issued["code"], "Vesta")

    def _hdt1(self, actor="admin"):
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        return store.exchange(actor, "Vesta", generation=0, presence_opt_in=True)

    def _auth_device(self, device):
        return {"Authorization": "Bearer " + device["token"]}

    async def test_presence_status_mode_settings_events_and_ack(self):
        session_presence = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self.headers("admin"),
        )
        self.assertEqual(session_presence.status, 401)
        receipt = self._device()
        blocked = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(receipt),
        )
        self.assertEqual(blocked.status, 403)
        self.assertEqual((await self.client.get("/api/alarm/status", headers=self.headers("viewer"))).status, 403)
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("operator"),
        )).status, 403)
        mode = await self.client.put(
            "/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("admin"),
        )
        self.assertEqual(mode.status, 200)
        api_contract.AlarmModeResult.model_validate(await mode.json())
        settings = await self.client.get("/api/alarm/settings", headers=self.headers("admin"))
        self.assertEqual(settings.status, 200)
        api_contract.AlarmSettings.model_validate(await settings.json())
        saved = await self.client.put("/api/alarm/settings", json={
            "entry_delay_s": 0,
            "quiet_hours": {"start": "23:00", "end": "06:00"},
            "presence_stale_s": 3600,
            "enabled_sensors": [{"node": 18, "kind": "door"}],
        }, headers=self.headers("admin"))
        self.assertEqual(saved.status, 200, await saved.text())
        api_contract.AlarmSettingsResult.model_validate(await saved.json())
        event_id = self.rt.alarm_engine.consider_trigger(18, "door")
        self.assertIsNotNone(event_id)
        self.assertEqual((await self.client.get("/api/alarm/events?limit=1", headers=self.headers("viewer"))).status, 403)
        listed = await self.client.get("/api/alarm/events?limit=1", headers=self.headers("admin"))
        self.assertEqual(listed.status, 200)
        page = api_contract.AlarmEventsPage.model_validate(await listed.json())
        self.assertEqual(page.events[0].id, event_id)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={"id": event_id}, headers=self.headers("operator"),
        )).status, 403)
        acked = await self.client.post(
            "/api/alarm/events/ack", json={"id": event_id}, headers=self.headers("admin"),
        )
        self.assertEqual(acked.status, 200, await acked.text())
        api_contract.AlarmAckResult.model_validate(await acked.json())
        missing = await self.client.post(
            "/api/alarm/events/ack", json={"id": "missing"}, headers=self.headers("admin"),
        )
        self.assertEqual(missing.status, 404)
        device = self._hdt1()
        presence = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(device),
        )
        self.assertEqual(presence.status, 200, await presence.text())
        body = await presence.json()
        api_contract.AlarmPresenceResult.model_validate(body)
        self.assertEqual(body["device_id"], device["token_id"])
        self.assertEqual(body["state"], "away")
        status = await self.client.get("/api/alarm/status", headers=self.headers("admin"))
        self.assertEqual(status.status, 200)
        snapshot = api_contract.AlarmStatus.model_validate(await status.json())
        self.assertEqual(snapshot.household, "empty")
        self.assertTrue(snapshot.effective_armed)

    async def test_role_floors_and_invalid_bodies(self):
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("viewer"),
        )).status, 403)
        self.assertEqual((await self.client.get("/api/alarm/settings", headers=self.headers("viewer"))).status, 403)
        self.assertEqual((await self.client.get("/api/alarm/settings", headers=self.headers("operator"))).status, 403)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={"id": "x"}, headers=self.headers("viewer"),
        )).status, 403)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?limit=nope", headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?limit=0", headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?cursor=nocolon", headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "panic"}, headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.put(
            "/api/alarm/settings", json={"entry_delay_s": -1}, headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={}, headers=self.headers("admin"),
        )).status, 400)
        device = self._hdt1()
        coords = await self.client.post(
            "/api/alarm/presence", json={"state": "home", "lat": 52.2}, headers=self._auth_device(device),
        )
        self.assertEqual(coords.status, 400)
        self.assertEqual((await coords.json())["error"], "alarm_coordinates_forbidden")
        listed = await self.client.post("/api/alarm/presence", json=["home"], headers=self._auth_device(device))
        self.assertEqual(listed.status, 400)
        bad = await self.client.post("/api/alarm/presence", json={"state": "orbit"}, headers=self._auth_device(device))
        self.assertEqual(bad.status, 400)
        media = await self.client.post(
            "/api/alarm/presence", data=b'{"state":"home"}',
            headers={**self._auth_device(device), "Content-Type": "text/plain"},
        )
        self.assertEqual(media.status, 415)

    async def test_rate_limits_and_pending_ack_conflict(self):
        with mock.patch.object(alarm, "take_quota", return_value=12):
            mode = await self.client.put(
                "/api/alarm/mode", json={"mode": "auto"}, headers=self.headers("admin"),
            )
            self.assertEqual(mode.status, 429)
            self.assertEqual(mode.headers["Retry-After"], "12")
            settings = await self.client.put(
                "/api/alarm/settings", json={"entry_delay_s": 1}, headers=self.headers("admin"),
            )
            self.assertEqual(settings.status, 429)
            ack = await self.client.post(
                "/api/alarm/events/ack", json={"id": "x"}, headers=self.headers("admin"),
            )
            self.assertEqual(ack.status, 429)
        await self.client.put("/api/alarm/settings", json={
            "entry_delay_s": 30,
            "enabled_sensors": [{"node": 18, "kind": "door"}],
        }, headers=self.headers("admin"))
        await self.client.put("/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("admin"))
        event_id = self.rt.alarm_engine.consider_trigger(18, "door")
        pending = await self.client.post(
            "/api/alarm/events/ack", json={"id": event_id}, headers=self.headers("admin"),
        )
        self.assertEqual(pending.status, 409)
        await self.client.put("/api/alarm/mode", json={"mode": "disarmed"}, headers=self.headers("admin"))
        device = self._hdt1()
        with mock.patch.object(alarm, "take_quota", return_value=12):
            limited = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )
            self.assertEqual(limited.status, 429)
            self.assertEqual(limited.headers["Retry-After"], "12")

    async def test_ack_all_requires_permission_version_and_strict_body(self):
        body = {"through": "synthetic"}
        version = {"X-Hestia-Contract-Version": "0.103.0"}
        refused = await self.client.post(alarm.PATH_ACK_ALL, json=body, headers=version)
        self.assertEqual(refused.status, 401)
        refused = await self.client.post(
            alarm.PATH_ACK_ALL, json=body, headers={**self.headers("operator"), **version},
        )
        self.assertEqual(refused.status, 403)
        for requested_version in ({}, {"X-Hestia-Contract-Version": "0.102.0"},
                                  {"X-Hestia-Contract-Version": "invalid"}):
            refused = await self.client.post(
                alarm.PATH_ACK_ALL, json=body, headers={**self.headers("admin"), **requested_version},
            )
            self.assertEqual((refused.status, (await refused.json())["error"]), (400, "contract_version_invalid"))
        headers = {**self.headers("admin"), **version}
        for invalid in ({}, {"through": 7}, {"through": None}, {"through": ""},
                        {"through": "x" * 65}, {**body, "id": "extra"}):
            with self.subTest(body=invalid):
                refused = await self.client.post(alarm.PATH_ACK_ALL, json=invalid, headers=headers)
                self.assertEqual((refused.status, (await refused.json())["error"]), (400, "alarm_invalid_request"))
        missing = await self.client.post(alarm.PATH_ACK_ALL, json=body, headers=headers)
        self.assertEqual((missing.status, (await missing.json())["error"]), (404, "alarm_event_missing"))

    async def test_ack_all_has_its_own_five_per_minute_quota_per_person(self):
        store_sql.add_user("manager", "unused", "admin", path=self.path)
        with self.sessions.begin() as session:
            session.add(db.AlarmEventRow(
                id="synthetic", node=18, kind="door", occurred_at=web._now(), state="fired",
            ))
        version = {"X-Hestia-Contract-Version": "0.103.0"}
        headers = {**self.headers("admin"), **version}
        for count in (1, 0, 0, 0, 0):
            response = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "synthetic"}, headers=headers)
            self.assertEqual(response.status, 200, await response.text())
            result = api_contract.AlarmAckAllResult.model_validate(await response.json())
            self.assertEqual(result.acknowledged, count)
        limited = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "synthetic"}, headers=headers)
        self.assertEqual((limited.status, (await limited.json())["error"]), (429, "alarm_rate_limited"))
        self.assertGreater(int(limited.headers["Retry-After"]), 0)
        self.assertEqual((await self.client.post(
            alarm.PATH_ACK_ALL, json={"through": "synthetic"}, headers={**self.headers("manager"), **version},
        )).status, 200)
        self.assertEqual((await self.client.post(
            alarm.PATH_ACK, json={"id": "synthetic"}, headers=headers,
        )).status, 200)

    async def test_ack_all_refuses_nonfires_and_leaves_later_fires_unacknowledged(self):
        engine = self.rt.alarm_engine
        now = web._now()
        with mock.patch.object(engine, "_clock", return_value=now - 100):
            engine.set_mode(alarm.MODE_ARMED, "admin")
        with self.sessions.begin() as session:
            for event_id, occurred_at, state, fire_at in (
                ("older", now - 60, "pending", now - 30),
                ("boundary", now - 20, "fired", now - 10),
                ("newer", now - 15, "pending", now - 5),
                ("cancelled", now - 40, "cancelled", now - 30),
                ("undated", now - 80, "fired", None),
                ("another-undated", now - 90, "fired", None),
            ):
                session.add(db.AlarmEventRow(id=event_id, node=18, kind="door", occurred_at=occurred_at,
                                             state=state, fire_at=fire_at))

        base = self.headers("admin")
        headers = {**base, "X-Hestia-Contract-Version": "0.103.0"}
        legacy = await self.client.get(alarm.PATH_EVENTS, headers={**base, "X-Hestia-Contract-Version": "0.102.0"})
        self.assertTrue(all("fire_at" not in event for event in (await legacy.json())["events"]))
        listed = await self.client.get(alarm.PATH_EVENTS, headers=headers)
        page = api_contract.AlarmEventsPage.model_validate(await listed.json())
        self.assertEqual({event.id: event.fire_at for event in page.events}, {
            "older": None, "boundary": now - 10, "newer": None, "cancelled": None,
            "undated": None, "another-undated": None,
        })

        for event_id in ("newer", "cancelled"):
            refused = await self.client.post(alarm.PATH_ACK_ALL, json={"through": event_id}, headers=headers)
            self.assertEqual((refused.status, (await refused.json())["error"]), (409, "alarm_event_not_fired"))
        for event_id in ("newer", "older"):
            engine._complete(event_id, alarm.EVENT_FIRED)
        for event_id in ("boundary", "undated"):
            response = await self.client.post(alarm.PATH_ACK_ALL, json={"through": event_id}, headers=headers)
            self.assertEqual((response.status, await response.json()), (200, {"ok": True, "acknowledged": 1}))
        listed = await self.client.get(alarm.PATH_EVENTS, headers=headers)
        events = {event["id"]: event for event in (await listed.json())["events"]}
        for event_id in ("older", "newer"):
            self.assertEqual(events[event_id]["state"], "fired")
            self.assertGreaterEqual(events[event_id]["fire_at"], now)
            self.assertIsNone(events[event_id]["acked_at"])
        self.assertIsNone(events["another-undated"]["acked_at"])

    async def test_device_token_presence_and_catalog_denials(self):
        receipt = self._device()
        rejected = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(receipt),
        )
        self.assertEqual(rejected.status, 403)
        device = self._hdt1()
        reported = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(device),
        )
        self.assertEqual(reported.status, 200, await reported.text())
        body = await reported.json()
        self.assertEqual(body["device_id"], device["token_id"])
        status = await self.client.get("/api/alarm/status", headers=self._auth_device(device))
        self.assertEqual(status.status, 403)
        self.assertEqual((await status.json())["error"], "budget_forbidden")
        denied = await self.client.put(
            "/api/alarm/mode", json={"mode": "disarmed"}, headers=self._auth_device(device),
        )
        self.assertEqual(denied.status, 403)
        self.assertEqual((await self.client.get(
            "/api/alarm/settings", headers=self._auth_device(device),
        )).status, 403)
        self.assertEqual((await self.client.put(
            "/api/alarm/settings", json={"entry_delay_s": 1}, headers=self._auth_device(device),
        )).status, 403)
        self.assertEqual((await self.client.get(
            "/api/alarm/events", headers=self._auth_device(device),
        )).status, 403)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={"id": "x"}, headers=self._auth_device(device),
        )).status, 403)
        with mock.patch.object(authz, "authorize", return_value=False):
            self.assertEqual((await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )).status, 403)
        with mock.patch.object(authz, "require_supported_policy_phase",
                               side_effect=authz.PolicyPhaseUnsupported("bridge")):
            unavailable = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )
            self.assertEqual(unavailable.status, 503)
            self.assertEqual((await unavailable.json())["error"], "authorization_bridge_incompatible")
        with mock.patch.object(authz, "require_supported_policy_phase",
                               side_effect=store_sql.SessionPhaseUnsupported("bridge")):
            unavailable = await self.client.get("/api/alarm/status", headers=self.headers("admin"))
            self.assertEqual(unavailable.status, 503)

    async def test_alarm_returns_service_unavailable_after_json_recovery_failure(self):
        engine = self.rt.alarm_engine
        with (
            mock.patch.dict(os.environ, {"HESTIA_PERSIST": "json"}),
            mock.patch.object(auth, "load_users", return_value={"admin": "synthetic"}),
            mock.patch.object(engine, "_recovered", False),
            mock.patch.object(engine, "recover", side_effect=OSError("test database failure")),
            self.assertLogs("hestia.alarm_api", level="WARNING"),
        ):
            response = await self.client.get(alarm.PATH_STATUS, headers=self.headers("admin"))
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"ok": False, "error": "alarm_unavailable"})
        response = await self.client.get(alarm.PATH_STATUS, headers=self.headers("admin"))
        self.assertEqual(response.status, 200)

    async def test_status_reads_while_the_database_is_busy(self):
        self.rt.alarm_engine.status()
        _, sessions = db.init_db()
        with sessions.begin() as seeded:
            seeded.add_all([
                db.AlarmEventRow(id="busy-expired", node=1, kind="door",
                                 occurred_at=time.time() - alarm.EVENT_RETENTION_S - 60, state="fired"),
                db.AlarmEventRow(id="busy-live", node=1, kind="door",
                                 occurred_at=time.time() - 10, state="fired"),
            ])
        with sessions() as writer:
            writer.execute(text("BEGIN IMMEDIATE"))
            started = time.monotonic()
            status = await self.client.get(alarm.PATH_STATUS, headers=self.headers("admin"))
            events = await self.client.get(alarm.PATH_EVENTS, headers=self.headers("admin"))
            self.assertLess(time.monotonic() - started, 2.5)  # a writer would wait 5 s
            writer.rollback()
        self.assertEqual(status.status, 200)
        self.assertEqual(events.status, 200)
        ids = [row["id"] for row in (await events.json())["events"]]
        self.assertIn("busy-live", ids)
        self.assertNotIn("busy-expired", ids)

        # Non-contention OperationalError during opportunistic prune still fails closed with 503.
        io_err = OperationalError("DELETE", {}, sqlite3.OperationalError("disk I/O error"))
        with mock.patch.object(self.rt.alarm_engine, "_prune_events", side_effect=io_err):
            failed = await self.client.get(alarm.PATH_EVENTS, headers=self.headers("admin"))
        self.assertEqual((failed.status, (await failed.json())["error"]), (503, "alarm_unavailable"))

    async def test_a_failing_database_is_answered_with_503(self):
        failure = OperationalError("BEGIN", {}, Exception("locked"))
        for path, method in ((alarm.PATH_STATUS, "status_projection"), (alarm.PATH_SETTINGS, "get_settings"),
                             (alarm.PATH_EVENTS, "list_events")):
            with self.subTest(path), mock.patch.object(self.rt.alarm_engine, method, side_effect=failure):
                response = await self.client.get(path, headers=self.headers("admin"))
                self.assertEqual((response.status, (await response.json())["error"]), (503, "alarm_unavailable"))
        with mock.patch.object(self.rt.alarm_engine, "ack_events_through", side_effect=failure):
            response = await self.client.post(
                alarm.PATH_ACK_ALL, json={"through": "synthetic"},
                headers={**self.headers("admin"), "X-Hestia-Contract-Version": "0.103.0"},
            )
        self.assertEqual((response.status, (await response.json())["error"]), (503, "alarm_unavailable"))

    async def test_session_auth_database_failure_preserves_cookie_for_retry(self):
        store_sql.provision_budget_owner("admin", path=self.path)
        token = auth.make_session("admin", now=web._now(), secret=SECRET)
        headers = {"Cookie": f"hestia_session={token}"}
        failure = OperationalError("SELECT", {"credential": token}, Exception("database locked"))
        for path, code in (
            (alarm.PATH_STATUS, "alarm_unavailable"),
            ("/api/budget/status", "budget_unavailable"),
            ("/api/whoami", "auth_unavailable"),
        ):
            with self.subTest(path=path):
                with (
                    mock.patch.object(store_sql, "load_auth_state", side_effect=failure),
                    self.assertLogs("hestia.web", level="WARNING") as logs,
                ):
                    response = await self.client.get(path, headers=headers)
                self.assertEqual(response.status, 503)
                self.assertEqual(await response.json(), {"ok": False, "error": code})
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual(logs.output, ["WARNING:hestia.web:authentication database unavailable: OperationalError"])
                self.assertEqual((await self.client.get(path, headers=headers)).status, 200)
                self.assertEqual((await self.client.get(
                    path, headers={"Cookie": "hestia_session=invalid"},
                )).status, 401)

    async def test_phone_auth_database_failure_preserves_token_for_retry(self):
        store_sql.provision_budget_owner("admin", path=self.path)
        device = self._hdt1()
        headers = self._auth_device(device)
        wrong_headers = {"Authorization": "Bearer hdt1." + "A" * 43}
        failure = OperationalError("BEGIN IMMEDIATE", {"credential": device["token"]}, Exception("database locked"))
        for method, path, body, code in (
            ("POST", alarm.PATH_PRESENCE, {"state": "home"}, "alarm_unavailable"),
            ("GET", "/api/budget/status", None, "budget_unavailable"),
        ):
            with self.subTest(path=path):
                with self.sessions.begin() as session:
                    session.get(db.BudgetReceiptDeviceToken, device["token_id"]).last_used_at = None
                with (
                    mock.patch.object(device_token.DeviceTokenStore, "_transaction", side_effect=failure),
                    self.assertLogs("hestia.web", level="WARNING") as logs,
                ):
                    response = await self.client.request(method, path, headers=headers, json=body)
                self.assertEqual(response.status, 503)
                self.assertEqual(await response.json(), {"ok": False, "error": code})
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual(logs.output, ["WARNING:hestia.web:authentication database unavailable: OperationalError"])
                retried = await self.client.request(method, path, headers=headers, json=body)
                self.assertEqual(retried.status, 200)
                if path == alarm.PATH_PRESENCE:
                    self.assertEqual((await retried.json())["state"], "home")
                invalid = await self.client.request(method, path, headers=wrong_headers, json=body)
                self.assertEqual(invalid.status, 401)
                self.assertEqual((await invalid.json())["error"], "device_token_invalid")

        with mock.patch.object(device_token.DeviceTokenStore, "identify", side_effect=failure) as identify:
            denied = await self.client.get("/api/whoami", headers=headers)
        self.assertEqual(denied.status, 403)
        identify.assert_not_called()

    async def test_no_login_hides_alarm_routes(self):
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            self.assertEqual((await self.client.get("/api/alarm/status")).status, 401)
            self.assertEqual((await self.client.post(
                "/api/alarm/presence", json={"state": "away"},
            )).status, 401)
            self.assertEqual((await self.client.put(
                "/api/alarm/mode", json={"mode": "armed"},
            )).status, 401)
            self.assertEqual((await self.client.get("/api/alarm/settings")).status, 401)
            self.assertEqual((await self.client.put(
                "/api/alarm/settings", json={"entry_delay_s": 1},
            )).status, 401)
            self.assertEqual((await self.client.get("/api/alarm/events")).status, 401)
            self.assertEqual((await self.client.post(
                "/api/alarm/members/leave-out", json={"username": "operator", "left_out": True},
            )).status, 401)
            self.assertEqual((await self.client.post(
                "/api/alarm/events/ack", json={"id": "x"},
            )).status, 401)
            refused = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "x"})
            self.assertEqual((refused.status, (await refused.json())["error"]), (401, "auth_unauthenticated"))

    async def test_audit_feed_hides_alarm_rows_without_alarm_view(self):
        self.rt.audit_engine = object()
        rows = [
            {"id": 3, "action": "user_grants", "actor": "admin"},
            {"id": 2, "action": "alarm_triggered", "actor": "system"},
            {"id": 1, "action": "login", "actor": "admin"},
        ]
        with mock.patch.object(store_sql, "recent_audit", return_value=rows), \
                mock.patch.object(store_sql, "recent_tool_calls", return_value=[]):
            hidden = await self.client.get("/api/audit", headers=self.headers("viewer"))
            self.assertEqual(hidden.status, 200)
            actions = {event["action"] for event in (await hidden.json())["events"]}
            self.assertEqual(actions, {"login"})
            shown = await self.client.get("/api/audit", headers=self.headers("admin"))
            self.assertEqual(shown.status, 200)
            actions = {event["action"] for event in (await shown.json())["events"]}
            self.assertEqual(actions, {"user_grants", "alarm_triggered", "login"})
        with mock.patch.object(web, "_AUTH_ENABLED", False), mock.patch.object(
            store_sql, "recent_audit", return_value=rows,
        ):
            anonymous = await self.client.get("/api/audit")
            self.assertEqual(anonymous.status, 200)
            actions = {event["action"] for event in (await anonymous.json())["events"]}
            self.assertNotIn("alarm_triggered", actions)

    async def test_audit_feed_catalog_compat_gates_alarm_rows(self):
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.add(db.PermissionGrant(username="viewer", permission_id=alarm.PERMISSION_VIEW))
        self.rt.audit_engine = object()
        rows = [{"id": 2, "action": "alarm_triggered"}, {"id": 1, "action": "login"}]
        with mock.patch.object(store_sql, "recent_audit", return_value=rows), \
                mock.patch.object(store_sql, "recent_tool_calls", return_value=[]):
            hidden = await self.client.get("/api/audit", headers=self.headers("viewer"))
            self.assertEqual(hidden.status, 200)
            self.assertEqual({event["action"] for event in (await hidden.json())["events"]}, {"login"})
            shown = await self.client.get("/api/audit", headers=self.headers("admin"))
            self.assertEqual(shown.status, 200)
            self.assertEqual(
                {event["action"] for event in (await shown.json())["events"]},
                {"alarm_triggered", "login"},
            )

    async def test_a_replaced_phone_is_told_so_from_0_99(self):
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        mixed = self._hdt1()
        presence_only = store.exchange("admin", "Phone", generation=0, presence_opt_in=True)
        with self.sessions.begin() as session:  # what a budget revoke may leave
            session.get(db.BudgetReceiptDeviceToken, presence_only["token_id"]).issued_permissions = '["presence.report"]'

        for device in (mixed, presence_only):  # as 0052 left phones replaced under 0.99.0
            self._replaced(device)

        async def report(device, *versions):
            headers = self._auth_device(device) | {"X-Hestia-Contract-Version": version for version in versions}
            response = await self.client.post("/api/alarm/presence", json={"state": "away"}, headers=headers)
            return response.status, (await response.json())["error"]

        for versions, code in (((), "budget_forbidden"), (("0.98.0",), "budget_forbidden"),
                               (("latest",), "budget_forbidden"), (("0.999.0",), "budget_forbidden"),
                               (("0.99.0",), "alarm_presence_replaced"), (("0.100.0",), "alarm_presence_replaced")):
            with self.subTest(versions=versions):
                self.assertEqual(await report(mixed, *versions), (403, code))
                revoked = (403, code) if code == "alarm_presence_replaced" else (401, "device_token_revoked")
                self.assertEqual(await report(presence_only, *versions), revoked)
        both = CIMultiDict(self._auth_device(mixed))  # two versions read as none
        both.add("X-Hestia-Contract-Version", "0.99.0")
        both.add("X-Hestia-Contract-Version", "0.99.0")
        response = await self.client.post("/api/alarm/presence", json={"state": "away"}, headers=both)
        self.assertEqual((response.status, (await response.json())["error"]), (403, "budget_forbidden"))
        # Any other refusal keeps its own code.
        receipt = self._device()
        self.assertEqual(await report(receipt, "0.99.0"), (403, "budget_forbidden"))

    def _replaced(self, device):
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
            remaining = sorted(set(json.loads(row.issued_permissions)) - {alarm.PERMISSION_REPORT})
            row.issued_permissions = json.dumps(remaining)
            row.presence_replaced_at = web._now()
            row.revoked_at = None if remaining else web._now()
            alarm.unenroll_device(session, row.id)

    async def test_a_second_phone_of_the_same_person_reports_too(self):
        first, second = self._hdt1(), self._hdt1()
        for device, state in ((first, "home"), (second, "away")):
            response = await self.client.post("/api/alarm/presence", json={"state": state},
                                              headers=self._auth_device(device))
            self.assertEqual(response.status, 200, await response.text())
        members = self.rt.alarm_engine.status()["members"]
        self.assertEqual(members, [{"username": "admin", "presence": "away"}])  # any phone away makes them away

    async def test_revoking_device_unenrolls_from_quorum(self):
        device = self._hdt1()
        self.assertIn("admin", [row["username"] for row in self.rt.alarm_engine.status()["members"]])
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        store.revoke("admin", device["token_id"])
        self.assertEqual(self.rt.alarm_engine.status()["members"], [])

    async def test_presence_rejects_token_rotated_after_ingress(self):
        device = self._hdt1()
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        engine = self.rt.alarm_engine
        report = engine.report_presence
        rotated = {}

        def rotate_then_report(*args):
            rotated.update(store.exchange("admin", "Vesta", device["token"], generation=0, presence_opt_in=True))
            return report(*args)

        with mock.patch.object(engine, "report_presence", side_effect=rotate_then_report):
            denied = await self.client.post(
                "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(device),
            )
        self.assertEqual(denied.status, 403)
        self.assertEqual((await denied.json())["error"], "alarm_device_forbidden")
        self.assertEqual(rotated["token_id"], device["token_id"])
        with self.sessions() as session:
            row = session.get(db.AlarmPresence, device["token_id"])
            self.assertEqual((row.state, row.reported_at), (None, None))

        accepted = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(rotated),
        )
        self.assertEqual(accepted.status, 200)

    async def test_a_phone_replaced_after_ingress_is_told_so_from_0_99(self):
        engine = self.rt.alarm_engine
        report = engine.report_presence
        for version, code in ((None, "alarm_device_forbidden"), ("0.99.0", "alarm_presence_replaced")):
            with self.subTest(version=version):
                device = self._hdt1()

                def replace_then_report(*args, device=device):
                    self._replaced(device)
                    return report(*args)

                headers = self._auth_device(device) | ({"X-Hestia-Contract-Version": version} if version else {})
                with mock.patch.object(engine, "report_presence", side_effect=replace_then_report):
                    denied = await self.client.post("/api/alarm/presence", json={"state": "away"}, headers=headers)
                self.assertEqual((denied.status, (await denied.json())["error"]), (403, code))

    async def test_presence_rechecks_issued_scope_after_ingress(self):
        device = self._hdt1()
        engine = self.rt.alarm_engine
        report = engine.report_presence

        def narrow_then_report(*args):
            with self.sessions.begin() as session:
                token = session.get(db.BudgetReceiptDeviceToken, device["token_id"])
                permissions = set(json.loads(token.issued_permissions)) - {alarm.PERMISSION_REPORT}
                # Leave the enrollment in place to exercise the scope check independently.
                token.issued_permissions = json.dumps(sorted(permissions))
            return report(*args)

        with mock.patch.object(engine, "report_presence", side_effect=narrow_then_report):
            denied = await self.client.post(
                "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(device),
            )
        self.assertEqual(denied.status, 403)
        self.assertEqual((await denied.json())["error"], "alarm_device_forbidden")
        with self.sessions() as session:
            row = session.get(db.AlarmPresence, device["token_id"])
            self.assertEqual((row.state, row.reported_at), (None, None))

    async def test_account_revocation_unenrolls_devices(self):
        device = self._hdt1()
        self.assertIn("admin", [row["username"] for row in self.rt.alarm_engine.status()["members"]])
        current = store_sql.get_user_grants("admin", actor="admin", path=self.path)
        stripped = [row for row in current["direct"] if row["permission_id"] != alarm.PERMISSION_REPORT]
        store_sql.replace_user_grants("admin", stripped, actor="admin", path=self.path)
        with self.sessions.begin() as session:
            self.assertIsNone(session.get(db.AlarmPresence, device["token_id"]))
            alarm.enroll_device(session, "admin", device["token_id"])
        store_sql.set_user_password("admin", auth.hash_password("reset-admin-pw"), path=self.path)
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, device["token_id"]))
        _live_token(self.sessions, "op-phone", "operator", web._now())
        with self.sessions.begin() as session:
            alarm.enroll_device(session, "operator", "op-phone")
        self.assertIn("operator", [row["username"] for row in self.rt.alarm_engine.status()["members"]])
        self.assertEqual(store_sql.set_user_disabled("operator", True, path=self.path), "ok")
        self.assertNotIn("operator", [row["username"] for row in self.rt.alarm_engine.status()["members"]])

    async def test_identify_unenrolls_when_presence_grant_dropped(self):
        device = self._hdt1()
        self.assertIn("admin", [row["username"] for row in self.rt.alarm_engine.status()["members"]])
        with self.sessions.begin() as session:
            session.execute(delete(db.PermissionGrant).where(
                db.PermissionGrant.username == "admin",
                db.PermissionGrant.permission_id == alarm.PERMISSION_REPORT,
            ))
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        found = store.identify(device["token"], slide=False)
        self.assertEqual(found["status"], "ok")
        self.assertNotIn(alarm.PERMISSION_REPORT, found["permissions"])
        with self.sessions() as session:
            self.assertIsNone(session.get(db.AlarmPresence, device["token_id"]))

    async def test_catalog_member_can_read_and_control_the_alarm_without_managing_accounts(self):
        store_sql.activate_catalog_compat(path=self.path)
        with self.sessions.begin() as session:
            session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
            session.add(db.PermissionGrant(
                username="operator", permission_id=alarm.PERMISSION_VIEW, target_owner=None,
            ))
            session.add(db.PermissionGrant(
                username="operator", permission_id=alarm.PERMISSION_CONTROL, target_owner=None,
            ))
        status = await self.client.get("/api/alarm/status", headers=self.headers("operator"))
        self.assertEqual(status.status, 200)
        mode = await self.client.put(
            "/api/alarm/mode", json={"mode": "auto"}, headers=self.headers("operator"),
        )
        self.assertEqual(mode.status, 200)
        users = await self.client.get("/api/users", headers=self.headers("operator"))
        self.assertEqual(users.status, 403)

    async def test_stop_web_shuts_down_engine(self):
        engine = self.rt.alarm_engine
        with mock.patch.object(engine, "shutdown", wraps=engine.shutdown) as shut:
            handle = SimpleNamespace(
                runner=SimpleNamespace(app={web._RT_KEY: self.rt}, cleanup=mock.AsyncMock()),
            )
            await web.stop_web(handle)
            shut.assert_awaited()
            handle.runner.cleanup.assert_awaited()
        empty = SimpleNamespace(
            runner=SimpleNamespace(app={web._RT_KEY: SimpleNamespace()}, cleanup=mock.AsyncMock()),
        )
        await web.stop_web(empty)
        empty.runner.cleanup.assert_awaited()

    async def test_cookie_alarm_mutations_require_origin(self):
        store_sql.set_user_password("admin", auth.hash_password("adminpw12345"), path=self.path)
        login = await self.client.post("/api/login", json={"user": "admin", "password": "adminpw12345"})
        self.assertEqual(login.status, 200, await login.text())
        cookie = login.cookies["hestia_session"].value
        self.client.session.cookie_jar.clear()
        cookie_header = {"Cookie": f"hestia_session={cookie}"}
        no_org = await self.client.put(
            "/api/alarm/mode", json={"mode": "auto"}, headers=cookie_header,
        )
        self.assertEqual(no_org.status, 403)
        self.assertEqual((await no_org.json())["error"], "origin_required")
        self.assertEqual((await self.client.put(
            "/api/alarm/settings", json={"entry_delay_s": 1}, headers=cookie_header,
        )).status, 403)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={"id": "x"}, headers=cookie_header,
        )).status, 403)
        ack_all_headers = {**cookie_header, "X-Hestia-Contract-Version": "0.103.0"}
        refused = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "x"}, headers=ack_all_headers)
        self.assertEqual((refused.status, (await refused.json())["error"]), (403, "origin_required"))
        origin = f"http://{self.client.host}:{self.client.port}"
        allowed = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "x"},
                                         headers={**ack_all_headers, "Origin": origin})
        self.assertEqual((allowed.status, (await allowed.json())["error"]), (404, "alarm_event_missing"))
        allowed = await self.client.put(
            "/api/alarm/mode", json={"mode": "auto"},
            headers={**cookie_header, "Origin": origin},
        )
        self.assertEqual(allowed.status, 200, await allowed.text())
        store_sql.activate_sessions_v2(path=self.path)
        login = await self.client.post("/api/login", json={"user": "admin", "password": "adminpw12345"})
        self.assertEqual(login.status, 200, await login.text())
        cookie = login.cookies["hestia_session"].value
        self.client.session.cookie_jar.clear()
        cookie_header = {"Cookie": f"hestia_session={cookie}"}
        refused = await self.client.post(alarm.PATH_ACK_ALL, json={"through": "x"},
                                         headers={**cookie_header, "X-Hestia-Contract-Version": "0.103.0"})
        self.assertEqual((refused.status, (await refused.json())["error"]), (403, "origin_required"))
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "auto"}, headers=cookie_header,
        )).status, 403)

    async def test_native_sessions_control_the_alarm_once_sessions_are_v2(self):
        for user in ("admin", "operator"):
            store_sql.set_user_password(user, auth.hash_password("samplepw12345"), path=self.path)
        store_sql.activate_catalog_compat(path=self.path)
        store_sql.activate_sessions_v2(path=self.path)

        async def login(user, **extra):
            response = await self.client.post("/api/login", json={"user": user, "password": "samplepw12345", **extra})
            self.assertEqual(response.status, 200, await response.text())
            self.client.session.cookie_jar.clear()
            return response

        async def native(user):
            return {"Authorization": "Bearer " + (await (await login(user, bearer=True)).json())["token"]}

        async def control(headers):
            answers = []
            for method, path, body in (
                ("PUT", alarm.PATH_MODE, {"mode": "disarmed"}),
                ("POST", alarm.PATH_ACK, {"id": "missing"}),
            ):
                response = await self.client.request(method, path, json=body, headers=headers)
                raw = await response.read()
                answers.append((response.status, json.loads(raw).get("error") if raw else ""))
            return answers

        admin = await native("admin")
        armed = await self.client.put(alarm.PATH_MODE, json={"mode": "armed"}, headers=admin)
        self.assertEqual(armed.status, 200, await armed.text())
        self.assertEqual(self.rt.alarm_engine.status()["mode"], "armed")
        # No Origin: only a browser sends one.
        self.assertEqual(await control(admin), [(200, None), (404, "alarm_event_missing")])

        self.assertEqual(await control(await native("operator")), [(403, ""), (403, "")])
        self.assertEqual(await control(self._auth_device(self._hdt1())),
                         [(403, "budget_forbidden"), (403, "budget_forbidden")])

        settings = await self.client.put(alarm.PATH_SETTINGS, json={"entry_delay_s": 1}, headers=admin)
        self.assertEqual((settings.status, (await settings.json())["error"]), (403, "browser_session_required"))

        origin = {"Origin": f"http://{self.client.host}:{self.client.port}"}
        cookie = {"Cookie": "hestia_session=" + (await login("admin")).cookies["hestia_session"].value}
        refused = [(403, "origin_required")] * 2
        self.assertEqual(await control(cookie), refused)
        self.assertEqual(await control({**cookie, "Origin": "https://evil.example.test"}), refused)
        self.assertEqual(await control({**cookie, **origin}), [(200, None), (404, "alarm_event_missing")])
        stale = {"Cookie": "hestia_session=" + auth.make_session("admin", now=web._now(), secret=SECRET)}
        self.assertEqual(await control({**stale, **origin}), [(401, "browser_session_upgrade_required")] * 2)
        # Sent as a bearer, neither browser value gets past the rules its cookie has.
        for value in (stale["Cookie"], cookie["Cookie"]):
            replayed = {"Authorization": "Bearer " + value.removeprefix("hestia_session=")}
            for extra in ({}, origin, cookie):
                self.assertEqual(await control({**replayed, **extra}), [(401, "")] * 2)
            unenroll = await self.client.post(alarm.PATH_DEVICES_UNENROLL, json={"device_id": "x"}, headers=replayed)
            self.assertEqual((unenroll.status, await unenroll.read()), (401, b""))

        # A presence-only credential, as a member without budget access holds, is no way in either.
        presence_only = self._hdt1()
        with self.sessions.begin() as session:
            row = session.get(db.BudgetReceiptDeviceToken, presence_only["token_id"])
            row.issued_permissions = json.dumps([alarm.PERMISSION_REPORT])
        self.assertEqual(await control(self._auth_device(presence_only)), [(403, "budget_forbidden")] * 2)

        # Losing the right, a disabled account and a signed-out session each stop at the next request.
        self.assertEqual(store_sql.set_user_role("operator", "admin", path=self.path), "ok")
        manager = await native("operator")
        self.assertEqual(await control(manager), [(200, None), (404, "alarm_event_missing")])
        self.assertEqual(store_sql.set_user_role("operator", "operator", path=self.path), "ok")
        self.assertEqual(await control(manager), [(403, ""), (403, "")])
        self.assertEqual(store_sql.set_user_role("operator", "admin", path=self.path), "ok")
        manager = await native("operator")
        self.assertEqual(store_sql.set_user_disabled("operator", True, path=self.path), "ok")
        self.assertEqual(await control(manager), [(401, "")] * 2)
        self.assertEqual((await self.client.post("/api/logout", headers=admin)).status, 200)
        self.assertEqual(await control(admin), [(401, "")] * 2)

    async def _wait_sse_sub(self):
        for _ in range(100):
            if self.rt.event_bus._subs:
                return
            await asyncio.sleep(0.01)
        self.fail("sse did not subscribe")

    async def _read_sse_json(self, response):
        while True:
            body = await asyncio.wait_for(response.content.readuntil(b"\n\n"), 2.0)
            if body.startswith(b":"):
                continue
            self.assertTrue(body.startswith(b"data: "), body)
            return json.loads(body.removeprefix(b"data: ").strip())

    async def _drain_sse(self, response):
        await response.release()
        for _ in range(100):
            if not self.rt.event_bus._subs:
                return
            await asyncio.sleep(0.01)

    async def test_sse_alarm_is_manager_only_and_hidden_when_auth_off(self):
        alarm_event = {"type": "alarm", "id": "a1", "kind": "door", "node": 18, "ts": 1.0, "state": "fired"}
        activity = {"type": "activity", "node": 2, "ts": 1.0}
        version = {"X-Hestia-Contract-Version": "0.90.0"}

        async def collect(headers, expected_n):
            response = await self.client.get("/api/events", headers={**version, **headers})
            self.assertEqual(response.status, 200)
            await self._wait_sse_sub()
            self.rt.event_bus.publish(alarm_event)
            self.rt.event_bus.publish(activity)
            payloads = [await self._read_sse_json(response) for _ in range(expected_n)]
            await self._drain_sse(response)
            return payloads

        admin = await collect(self.headers("admin"), 2)
        self.assertEqual(admin, [alarm_event, activity])
        viewer = await collect(self.headers("viewer"), 1)
        self.assertEqual(viewer, [activity])
        with mock.patch.object(web, "_AUTH_ENABLED", False):
            anonymous = await collect({}, 1)
            self.assertEqual(anonymous, [activity])

    async def test_sse_drops_alarm_after_role_change(self):
        alarm_event = {"type": "alarm", "id": "a1", "kind": "door", "node": 18, "ts": 1.0, "state": "fired"}
        later = {"type": "alarm", "id": "a2", "kind": "door", "node": 18, "ts": 2.0, "state": "fired"}
        activity = {"type": "activity", "node": 2, "ts": 1.0}
        with mock.patch.multiple(web, SSE_IDLE_TIMEOUT=0.05, SSE_MAX_LIFETIME=5):
            response = await self.client.get(
                "/api/events",
                headers={**self.headers("admin"), "X-Hestia-Contract-Version": "0.90.0"},
            )
            self.assertEqual(response.status, 200)
            await self._wait_sse_sub()
            self.rt.event_bus.publish(alarm_event)
            self.assertEqual(await self._read_sse_json(response), alarm_event)
            with self.sessions.begin() as session:
                session.get(db.User, "admin").role = "viewer"
            await asyncio.sleep(0.12)
            self.rt.event_bus.publish(later)
            self.rt.event_bus.publish(activity)
            self.assertEqual(await self._read_sse_json(response), activity)
            await self._drain_sse(response)

    async def test_sse_drops_alarm_after_policy_phase_switch(self):
        alarm_event = {"type": "alarm", "id": "a1", "kind": "door", "node": 18, "ts": 1.0, "state": "fired"}
        later = {"type": "alarm", "id": "a2", "kind": "door", "node": 18, "ts": 2.0, "state": "fired"}
        activity = {"type": "activity", "node": 2, "ts": 1.0}
        with mock.patch.multiple(web, SSE_IDLE_TIMEOUT=0.05, SSE_MAX_LIFETIME=5):
            response = await self.client.get(
                "/api/events",
                headers={**self.headers("admin"), "X-Hestia-Contract-Version": "0.90.0"},
            )
            self.assertEqual(response.status, 200)
            await self._wait_sse_sub()
            self.rt.event_bus.publish(alarm_event)
            self.assertEqual(await self._read_sse_json(response), alarm_event)
            store_sql.activate_catalog_compat(path=self.path)
            with self.sessions.begin() as session:
                session.get(db.AppMeta, authz.POLICY_PHASE_KEY).value = authz.POLICY_PHASE_CUSTOM
                session.execute(delete(db.PermissionGrant).where(
                    db.PermissionGrant.username == "admin",
                    db.PermissionGrant.permission_id.in_((alarm.PERMISSION_VIEW, alarm.PERMISSION_CONTROL)),
                ))
            await asyncio.sleep(0.12)
            self.rt.event_bus.publish(later)
            self.rt.event_bus.publish(activity)
            self.assertEqual(await self._read_sse_json(response), activity)
            await self._drain_sse(response)

    async def test_presence_engine_errors_and_settings_put_invalid(self):
        with mock.patch.object(alarm.AlarmEngine, "put_settings", side_effect=ValueError("alarm_settings_invalid")):
            failed = await self.client.put(
                "/api/alarm/settings", json={"entry_delay_s": 1}, headers=self.headers("admin"),
            )
            self.assertEqual(failed.status, 400)
        with mock.patch.object(alarm.AlarmEngine, "set_mode", side_effect=ValueError("alarm_mode_invalid")):
            failed = await self.client.put(
                "/api/alarm/mode", json={"mode": "auto"}, headers=self.headers("admin"),
            )
            self.assertEqual(failed.status, 400)
        device = self._hdt1()
        with mock.patch.object(alarm.AlarmEngine, "report_presence", side_effect=ValueError("alarm_device_forbidden")):
            forbidden = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )
            self.assertEqual(forbidden.status, 403)
        with mock.patch.object(alarm.AlarmEngine, "report_presence", side_effect=ValueError("alarm_user_invalid")):
            bad = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )
            self.assertEqual(bad.status, 400)

    async def test_busy_presence_retries_and_applies_once_with_the_reporters_audit(self):
        device = self._hdt1()
        headers = self._auth_device(device)
        initial = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers=headers)
        self.assertEqual(initial.status, 200)
        engine = self.rt.alarm_engine
        report = engine.report_presence
        busy = asyncio.Event()

        def signal_contention(*args):
            try:
                return report(*args)
            except OperationalError:
                busy.set()
                raise

        with (
            self.sessions() as writer,
            mock.patch.object(engine, "report_presence", side_effect=signal_contention) as attempts,
            mock.patch.object(engine, "_settle", wraps=engine._settle) as settle,
            mock.patch.object(engine, "_audit") as audit,
        ):
            writer.execute(text("BEGIN IMMEDIATE"))
            started = time.monotonic()
            async with asyncio.TaskGroup() as group:
                pending = group.create_task(self.client.post(
                    alarm.PATH_PRESENCE, json={"state": "away"}, headers=headers,
                ))
                await asyncio.wait_for(busy.wait(), 2.5)
                self.assertLess(time.monotonic() - started, 2.5)  # SQLite normally waits 5 s.
                writer.rollback()
                response = await asyncio.wait_for(pending, 5)

        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual((payload["state"], payload["effective_armed"]), ("away", True))
        self.assertEqual(attempts.call_count, 2)
        settle.assert_called_once()
        audit.assert_called_once_with("admin", "alarm_effective", target=None, detail="armed", result=None)
        with self.sessions() as session:
            row = session.get(db.AlarmPresence, device["token_id"])
            self.assertEqual((row.state, row.reported_at), ("away", payload["reported_at"]))
            self.assertEqual(session.scalar(text("PRAGMA busy_timeout")), 5000)

    async def test_presence_returns_the_same_503_when_sqlite_stays_busy(self):
        device = self._hdt1()
        headers = self._auth_device(device)
        initial = await self.client.post(alarm.PATH_PRESENCE, json={"state": "home"}, headers=headers)
        self.assertEqual(initial.status, 200)
        engine = self.rt.alarm_engine
        with (
            self.sessions() as writer,
            mock.patch.object(engine, "report_presence", wraps=engine.report_presence) as report,
            self.assertLogs("hestia.alarm_api", level="WARNING") as logs,
        ):
            writer.execute(text("BEGIN IMMEDIATE"))
            response = await asyncio.wait_for(self.client.post(
                alarm.PATH_PRESENCE, json={"state": "away"}, headers=headers,
            ), 7)

        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"ok": False, "error": "alarm_unavailable"})
        self.assertNotIn("Retry-After", response.headers)
        self.assertEqual(report.call_count, 1 + alarm._PRESENCE_WRITE_RETRIES)
        self.assertLessEqual((report.call_count - 1) * alarm._PRESENCE_WRITE_RETRY_S, 3)
        self.assertEqual(len(logs.records), 1)
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmPresence, device["token_id"]).state, "home")

    async def test_presence_passes_non_contention_operational_error_through(self):
        device = self._hdt1()
        failure = OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("disk I/O error"))
        with (
            mock.patch.object(self.rt.alarm_engine, "report_presence", side_effect=failure) as report,
            self.assertLogs("hestia.alarm_api", level="WARNING") as logs,
        ):
            response = await self.client.post(
                alarm.PATH_PRESENCE, json={"state": "away"}, headers=self._auth_device(device),
            )
        report.assert_called_once()
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"ok": False, "error": "alarm_unavailable"})
        self.assertIs(logs.records[0].exc_info[1], failure)

    async def test_presence_waiter_cancellation_preserves_report_order(self):
        device_id = self._hdt1()["token_id"]
        engine = self.rt.alarm_engine
        engine.report_presence(device_id, "admin", "home")
        retrying = asyncio.Event()
        resume_retry = asyncio.Event()
        sleep = asyncio.sleep

        async def hold_retry(delay):
            self.assertEqual(delay, 0.25)
            retrying.set()
            await resume_retry.wait()

        with (
            self.sessions() as writer,
            mock.patch.object(alarm.asyncio, "sleep", new=hold_retry),
            mock.patch.object(engine, "report_presence", wraps=engine.report_presence) as report,
        ):
            writer.execute(text("BEGIN IMMEDIATE"))
            async with asyncio.TaskGroup() as group:
                first = group.create_task(engine.report_presence_async(device_id, "admin", "away"))
                await asyncio.wait_for(retrying.wait(), 5)

                cancelled = group.create_task(engine.report_presence_async(device_id, "admin", "away"))
                await sleep(0)
                lock, users = engine._presence_locks[device_id]
                self.assertEqual(users, 2)
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                self.assertEqual(engine._presence_locks[device_id], (lock, 1))
                self.assertTrue(lock.locked())

                writer.rollback()
                later = group.create_task(engine.report_presence_async(device_id, "admin", "home"))
                await sleep(0)
                self.assertEqual(engine._presence_locks[device_id], (lock, 2))
                report.assert_called_once_with(device_id, "admin", "away")
                resume_retry.set()
                await asyncio.wait_for(asyncio.gather(first, later), 5)

        self.assertEqual([call.args[-1] for call in report.call_args_list], ["away", "away", "home"])
        self.assertTrue(first.result()["effective_armed"])
        self.assertFalse(later.result()["effective_armed"])
        self.assertEqual(engine._presence_locks, {})
        with self.sessions() as session:
            self.assertEqual(session.get(db.AlarmPresence, device_id).state, "home")

    async def test_presence_stops_retrying_during_shutdown(self):
        device = self._hdt1()
        engine = self.rt.alarm_engine
        busy = asyncio.Event()
        failure = OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))

        def signal_contention(*args):
            busy.set()
            raise failure

        with mock.patch.object(engine, "report_presence", side_effect=signal_contention) as report:
            pending = asyncio.create_task(engine.report_presence_async(device["token_id"], "admin", "away"))
            await asyncio.wait_for(busy.wait(), 5)
            await engine.shutdown()
            with self.assertRaises(OperationalError) as raised:
                await asyncio.wait_for(pending, 5)
            self.assertIs(raised.exception, failure)
            with self.assertRaisesRegex(OSError, "alarm engine is stopping"):
                await engine.report_presence_async(device["token_id"], "admin", "home")
        report.assert_called_once()
        self.assertEqual(engine._presence_locks, {})


if __name__ == "__main__":
    unittest.main()
