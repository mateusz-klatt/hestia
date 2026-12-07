"""HTTP, permissions, rate limits, coordinates, SSE gating, and device-token presence."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from hestia import alarm, alarm_api, api_contract, auth, authz, db, proxy, store_sql, web
from hestia.budget import device_token

SECRET = b"alarm-api-test-secret"


class _Req:
    def __init__(self, data=None):
        self._data = data or {}

    def get(self, key, default=None):
        return self._data.get(key, default)


class HelperTests(unittest.TestCase):
    def test_actor_device_id_and_sse_filters(self):
        self.assertEqual(alarm_api._actor(_Req()), "anonymous")
        self.assertEqual(alarm_api._actor(_Req({web._USER_KEY: "admin"})), "admin")
        self.assertEqual(alarm_api._actor(_Req({
            device_token.ACTOR_REQUEST_KEY: "phone", web._USER_KEY: "admin",
        })), "phone")
        self.assertEqual(alarm_api._device_id(_Req(), "admin"), "session:admin")
        self.assertEqual(alarm_api._device_id(_Req({device_token.REQUEST_KEY: "tid-1"}), "admin"), "tid-1")
        self.assertIsNone(alarm_api._require_permission(_Req(), "presence.report"))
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
        self.assertTrue(web._sse_allow_alarm(_Req()))
        with mock.patch.object(web, "_catalog_request_allowed", return_value=False):
            self.assertFalse(web._sse_allow_alarm(_Req({web._USER_KEY: "viewer"})))
        with mock.patch.object(web, "_catalog_request_allowed", return_value=True):
            self.assertTrue(web._sse_allow_alarm(_Req({web._USER_KEY: "viewer"})))
        with mock.patch.object(web, "_catalog_request_allowed", side_effect=authz.PolicyPhaseUnsupported("x")):
            self.assertFalse(web._sse_allow_alarm(_Req({web._USER_KEY: "viewer"})))
        token_req = _Req({
            device_token.REQUEST_KEY: "tid",
            device_token.ACTOR_REQUEST_KEY: "admin",
        })

        @contextmanager
        def snapshot():
            yield object()

        with mock.patch.object(store_sql, "authorization_snapshot", snapshot):
            with mock.patch.object(authz, "require_supported_policy_phase", return_value=authz.POLICY_PHASE_COMPAT):
                with mock.patch.object(authz, "authorize", return_value=True):
                    self.assertIsNone(alarm_api._require_permission(token_req, "alarm.view"))
                with mock.patch.object(authz, "authorize", return_value=False):
                    denied = alarm_api._require_permission(token_req, "alarm.control")
                    self.assertEqual(denied.status, 403)
            with mock.patch.object(authz, "require_supported_policy_phase",
                                   side_effect=authz.PolicyPhaseUnsupported("x")):
                self.assertEqual(alarm_api._require_permission(token_req, "alarm.view").status, 503)
            with mock.patch.object(authz, "require_supported_policy_phase",
                                   side_effect=store_sql.SessionPhaseUnsupported("x")):
                self.assertEqual(alarm_api._require_permission(token_req, "alarm.view").status, 503)
        legacy = web.ValidatedSessionContext(
            username="viewer", role="viewer", carrier="bearer", version=1, purpose=None,
            generation=0, expiry=0, session_phase="legacy", policy_phase=authz.POLICY_PHASE_LEGACY,
            raw_token="x",
        )
        self.assertTrue(web._sse_allow_alarm(_Req({
            web._USER_KEY: "viewer", web._SESSION_CONTEXT_KEY: legacy,
        })))
        denied = web.ValidatedSessionContext(
            username="gone", role=None, carrier="bearer", version=1, purpose=None,
            generation=0, expiry=0, session_phase="legacy", policy_phase=authz.POLICY_PHASE_LEGACY,
            raw_token="x",
        )
        self.assertFalse(web._sse_allow_alarm(_Req({
            web._USER_KEY: "gone", web._SESSION_CONTEXT_KEY: denied,
        })))

    def test_attach_engine_creates_and_backfills(self):
        created = alarm_api.attach_engine(SimpleNamespace())
        self.assertIsInstance(created, alarm.AlarmEngine)
        again = alarm_api.attach_engine(SimpleNamespace(alarm_engine=created))
        self.assertIs(again, created)
        existing = alarm.AlarmEngine()
        existing.event_bus = None
        existing.registry = None
        existing._audit = None
        bus = proxy.EventBus()
        registry = SimpleNamespace(nodes={})
        filled = alarm_api.attach_engine(SimpleNamespace(
            alarm_engine=existing, event_bus=bus, registry=registry, audit_engine=object(),
        ))
        self.assertIs(filled.event_bus, bus)
        self.assertIs(filled.registry, registry)
        self.assertIsNotNone(filled._audit)
        filled._audit("admin", "alarm_presence")
        silent = alarm_api._rt_audit(SimpleNamespace())
        self.assertIsNone(silent("admin", "alarm_presence"))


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
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def headers(self, user):
        return {"Authorization": "Bearer " + auth.make_session(user, now=web._now(), secret=SECRET)}

    def _device(self):
        store = device_token.DeviceTokenStore(self.sessions, clock=web._now, session_secret=SECRET)
        issued = store.issue_code("admin")
        return store.redeem(issued["code"], "Vesta")

    def _auth_device(self, device):
        return {"Authorization": "Bearer " + device["token"]}

    async def test_presence_status_mode_settings_events_and_ack(self):
        presence = await self.client.post("/api/alarm/presence", json={"state": "away"}, headers=self.headers("admin"))
        self.assertEqual(presence.status, 200, await presence.text())
        body = await presence.json()
        api_contract.AlarmPresenceResult.model_validate(body)
        self.assertEqual(body["device_id"], "session:admin")
        self.assertEqual(body["state"], "away")
        status = await self.client.get("/api/alarm/status", headers=self.headers("viewer"))
        self.assertEqual(status.status, 200)
        snapshot = api_contract.AlarmStatus.model_validate(await status.json())
        self.assertEqual(snapshot.household, "empty")
        self.assertTrue(snapshot.effective_armed)
        mode = await self.client.put(
            "/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("operator"),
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
        listed = await self.client.get("/api/alarm/events?limit=1", headers=self.headers("viewer"))
        self.assertEqual(listed.status, 200)
        page = api_contract.AlarmEventsPage.model_validate(await listed.json())
        self.assertEqual(page.events[0].id, event_id)
        acked = await self.client.post(
            "/api/alarm/events/ack", json={"id": event_id}, headers=self.headers("operator"),
        )
        self.assertEqual(acked.status, 200, await acked.text())
        api_contract.AlarmAckResult.model_validate(await acked.json())
        missing = await self.client.post(
            "/api/alarm/events/ack", json={"id": "missing"}, headers=self.headers("operator"),
        )
        self.assertEqual(missing.status, 404)

    async def test_role_floors_and_invalid_bodies(self):
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("viewer"),
        )).status, 403)
        self.assertEqual((await self.client.get("/api/alarm/settings", headers=self.headers("viewer"))).status, 403)
        self.assertEqual((await self.client.get("/api/alarm/settings", headers=self.headers("operator"))).status, 403)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={"id": "x"}, headers=self.headers("viewer"),
        )).status, 403)
        coords = await self.client.post(
            "/api/alarm/presence", json={"state": "home", "lat": 52.2}, headers=self.headers("admin"),
        )
        self.assertEqual(coords.status, 400)
        self.assertEqual((await coords.json())["error"], "alarm_coordinates_forbidden")
        listed = await self.client.post("/api/alarm/presence", json=["home"], headers=self.headers("admin"))
        self.assertEqual(listed.status, 400)
        bad = await self.client.post("/api/alarm/presence", json={"state": "orbit"}, headers=self.headers("admin"))
        self.assertEqual(bad.status, 400)
        media = await self.client.post(
            "/api/alarm/presence", data=b'{"state":"home"}',
            headers={**self.headers("admin"), "Content-Type": "text/plain"},
        )
        self.assertEqual(media.status, 415)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?limit=nope", headers=self.headers("viewer"),
        )).status, 400)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?limit=0", headers=self.headers("viewer"),
        )).status, 400)
        self.assertEqual((await self.client.get(
            "/api/alarm/events?cursor=nocolon", headers=self.headers("viewer"),
        )).status, 400)
        self.assertEqual((await self.client.put(
            "/api/alarm/mode", json={"mode": "panic"}, headers=self.headers("operator"),
        )).status, 400)
        self.assertEqual((await self.client.put(
            "/api/alarm/settings", json={"entry_delay_s": -1}, headers=self.headers("admin"),
        )).status, 400)
        self.assertEqual((await self.client.post(
            "/api/alarm/events/ack", json={}, headers=self.headers("operator"),
        )).status, 400)

    async def test_rate_limits_and_pending_ack_conflict(self):
        with mock.patch.object(alarm, "take_quota", return_value=12):
            limited = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self.headers("admin"),
            )
            self.assertEqual(limited.status, 429)
            self.assertEqual(limited.headers["Retry-After"], "12")
            mode = await self.client.put(
                "/api/alarm/mode", json={"mode": "auto"}, headers=self.headers("operator"),
            )
            self.assertEqual(mode.status, 429)
        await self.client.put("/api/alarm/settings", json={
            "entry_delay_s": 30,
            "enabled_sensors": [{"node": 18, "kind": "door"}],
        }, headers=self.headers("admin"))
        await self.client.put("/api/alarm/mode", json={"mode": "armed"}, headers=self.headers("operator"))
        event_id = self.rt.alarm_engine.consider_trigger(18, "door")
        pending = await self.client.post(
            "/api/alarm/events/ack", json={"id": event_id}, headers=self.headers("operator"),
        )
        self.assertEqual(pending.status, 409)
        await self.client.put("/api/alarm/mode", json={"mode": "disarmed"}, headers=self.headers("operator"))

    async def test_device_token_presence_and_catalog_denials(self):
        device = self._device()
        reported = await self.client.post(
            "/api/alarm/presence", json={"state": "away"}, headers=self._auth_device(device),
        )
        self.assertEqual(reported.status, 200, await reported.text())
        body = await reported.json()
        self.assertEqual(body["device_id"], device["token_id"])
        status = await self.client.get("/api/alarm/status", headers=self._auth_device(device))
        self.assertEqual(status.status, 200)
        with mock.patch.object(authz, "project_legacy_role", return_value="viewer"):
            denied = await self.client.put(
                "/api/alarm/mode", json={"mode": "disarmed"}, headers=self._auth_device(device),
            )
            self.assertEqual(denied.status, 403)
            self.assertEqual((await denied.json())["error"], "auth_forbidden")
            self.assertEqual((await self.client.get(
                "/api/alarm/settings", headers=self._auth_device(device),
            )).status, 403)
            self.assertEqual((await self.client.put(
                "/api/alarm/settings", json={"entry_delay_s": 1}, headers=self._auth_device(device),
            )).status, 403)
        with mock.patch.object(authz, "project_legacy_role", return_value=None):
            self.assertEqual((await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self._auth_device(device),
            )).status, 403)
            self.assertEqual((await self.client.get(
                "/api/alarm/status", headers=self._auth_device(device),
            )).status, 403)
            self.assertEqual((await self.client.get(
                "/api/alarm/events", headers=self._auth_device(device),
            )).status, 403)
            self.assertEqual((await self.client.post(
                "/api/alarm/events/ack", json={"id": "x"}, headers=self._auth_device(device),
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
            unavailable = await self.client.get("/api/alarm/status", headers=self._auth_device(device))
            self.assertEqual(unavailable.status, 503)

    async def test_presence_engine_errors_and_settings_put_invalid(self):
        with mock.patch.object(alarm.AlarmEngine, "report_presence", side_effect=ValueError("alarm_device_forbidden")):
            forbidden = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self.headers("admin"),
            )
            self.assertEqual(forbidden.status, 403)
        with mock.patch.object(alarm.AlarmEngine, "report_presence", side_effect=ValueError("alarm_user_invalid")):
            bad = await self.client.post(
                "/api/alarm/presence", json={"state": "home"}, headers=self.headers("admin"),
            )
            self.assertEqual(bad.status, 400)
        with mock.patch.object(alarm.AlarmEngine, "put_settings", side_effect=ValueError("alarm_settings_invalid")):
            failed = await self.client.put(
                "/api/alarm/settings", json={"entry_delay_s": 1}, headers=self.headers("admin"),
            )
            self.assertEqual(failed.status, 400)
        with mock.patch.object(alarm.AlarmEngine, "set_mode", side_effect=ValueError("alarm_mode_invalid")):
            failed = await self.client.put(
                "/api/alarm/mode", json={"mode": "auto"}, headers=self.headers("operator"),
            )
            self.assertEqual(failed.status, 400)


if __name__ == "__main__":
    unittest.main()
