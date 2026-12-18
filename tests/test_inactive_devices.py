"""Devices and the air conditioning that an admin marked as inactive (#539)."""
import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hestia import alarm, api_contract, db, proxy, server, web
from hestia.automations import AutomationEngine, AutomationStore, Rule
from hestia.registry import KLIMA_KEY, Registry, is_inactive
from tests.test_web import _WebTestBase, _get, _post

KLIMA = {"file": "/ext/infrared/klima.ir", "modes": {}, "power_on": {"cool": [22]}, "presets": ["off"]}
PATH = "/api/inactive-devices"


class RegistryFlagTests(unittest.TestCase):
    def test_the_flag_keeps_every_other_field(self):
        registry = Registry("unused.json", {"5": {"name": "Lamp", "room": "Hall"}})
        registry.set_inactive(5, True)
        self.assertTrue(registry.dirty)
        self.assertTrue(is_inactive(registry, 5))
        registry.set_inactive(5, False)
        self.assertEqual(registry.nodes, {"5": {"name": "Lamp", "room": "Hall"}})

    def test_the_air_conditioning_leaves_no_entry_behind(self):
        registry = Registry("unused.json")
        registry.set_inactive(KLIMA_KEY, False)
        registry.set_inactive(KLIMA_KEY, True)
        self.assertEqual(registry.nodes, {KLIMA_KEY: {"inactive": True}})
        registry.set_inactive(KLIMA_KEY, False)
        self.assertEqual(registry.nodes, {})


class _RuntimeTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        nodes = {"5": {"type": "light", "name": "Lamp"}, "7": {"type": "door", "name": "Door"}}
        self.rt = proxy.ProxyRuntime(registry=Registry(self.tmp / "r.json", nodes))
        self.events = []
        self.rt.event_bus.publish = self.events.append
        klima = mock.patch.object(proxy, "KLIMA", KLIMA)
        klima.start()
        self.addCleanup(klima.stop)

    async def mark(self, target, inactive=True):
        return await proxy.process_control_op(
            self.rt, {"op": "inactive_set", "target": target, "inactive": inactive})


class InactiveOpTests(_RuntimeTestBase):
    async def test_a_marked_device_moves_out_of_discovery_and_back(self):
        self.assertEqual(await self.mark(5), {"ok": True})
        self.assertEqual(set(proxy._merged_discovery(self.rt)), {"7"})
        hidden = proxy._merged_discovery(self.rt, inactive=True)
        self.assertEqual({node: info["name"] for node, info in hidden.items()}, {"5": "Lamp"})
        self.assertEqual(self.events, [{"type": "discovery_changed"}])
        self.assertTrue(is_inactive(Registry.load(self.tmp / "r.json"), 5))
        await self.mark(5, False)
        self.assertEqual(set(proxy._merged_discovery(self.rt)), {"5", "7"})

    async def test_the_reserved_entry_is_no_device(self):
        await self.mark(KLIMA_KEY)
        with self.assertNoLogs("hestia.proxy", "WARNING"):
            self.assertEqual(set(proxy._merged_discovery(self.rt)), {"5", "7"})
            self.assertEqual(proxy._merged_discovery(self.rt, inactive=True), {})

    async def test_bad_targets_are_refused(self):
        for target, inactive in (("x", True), (True, True), (None, True), (5, "yes"), (99, True)):
            with self.subTest(target=target, inactive=inactive), self.assertRaises(ValueError):
                await self.mark(target, inactive)
        with mock.patch.object(proxy, "KLIMA", {}), self.assertRaisesRegex(ValueError, "unknown device"):
            await self.mark(KLIMA_KEY)
        self.assertEqual(self.events, [])

    async def test_a_removed_klima_file_can_still_be_made_active(self):
        await self.mark(KLIMA_KEY)
        with mock.patch.object(proxy, "KLIMA", {}):
            self.assertEqual(await self.mark(KLIMA_KEY, False), {"ok": True})

    async def test_a_sensor_of_the_alarm_stays_active(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=lambda node: node == 7)
        with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
            await self.mark(7)
        self.assertFalse(is_inactive(self.rt.registry, 7))
        self.assertEqual(await self.mark(5), {"ok": True})

    async def test_nothing_changes_when_the_alarm_cannot_be_asked(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=mock.Mock(side_effect=RuntimeError("synthetic")))
        with self.assertRaises(RuntimeError):
            await self.mark(5)
        self.assertFalse(is_inactive(self.rt.registry, 5))

    async def test_a_failed_save_changes_nothing(self):
        with mock.patch.object(self.rt.registry, "write_payload", side_effect=OSError("disk")):
            response = await self.mark(5)
        self.assertIn("registry save failed", response["error"])
        self.assertFalse(is_inactive(self.rt.registry, 5))
        self.assertEqual(self.events, [])

    async def test_control_is_refused_without_sending_anything(self):
        self.rt.ir_queue = asyncio.Queue()
        await self.mark(5)
        await self.mark(KLIMA_KEY)
        for op in ({"op": "switch", "node": 5, "on": True}, {"op": "switch", "node": "0x05", "on": True},
                   {"op": "ir", "file": KLIMA["file"], "button": "off"}):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, "device_inactive"):
                await proxy.process_control_op(self.rt, op)
        self.assertTrue(self.rt.ir_queue.empty())
        # Other devices and remotes work as before.
        self.assertFalse(proxy.action_target_inactive(self.rt, {"op": "switch", "node": 7}))
        self.assertFalse(proxy.action_target_inactive(self.rt, {"op": "switch", "node": "x"}))
        self.assertFalse(proxy.action_target_inactive(self.rt, {"op": "ir", "file": "/ext/infrared/tv.ir"}))

    async def test_live_events_are_held_back_but_reach_the_alarm(self):
        await self.mark(7)
        self.events.clear()
        for publish in (proxy._publish_proxy_events, server._publish_observed_events):
            module = proxy if publish is proxy._publish_proxy_events else server
            with (self.subTest(publish=publish.__name__),
                  mock.patch.object(module, "_feed_discovery", return_value=False),
                  mock.patch.object(module, "dispatch_alarm_state") as dispatch):
                publish(self.rt, None, b"\x07", {"door": "open"}, None)
                dispatch.assert_called_once_with(self.rt, b"\x07", {"door": "open"})
                self.assertEqual(self.events, [])
                publish(self.rt, None, b"\x05", {"switch": True}, None)
                self.assertEqual([event["type"] for event in self.events], ["state", "activity"])
                self.events.clear()

    async def test_the_air_conditioning_state_is_kept_but_not_published(self):
        await self.mark(KLIMA_KEY)
        self.events.clear()
        proxy._record_klima_state(self.rt, KLIMA["file"], "on_cool_22")
        self.assertEqual(self.rt.state.klima, {"power": True, "mode": "cool", "temp": 22})
        self.assertEqual(self.events, [])
        await self.mark(KLIMA_KEY, False)
        self.events.clear()
        proxy._record_klima_state(self.rt, KLIMA["file"], "off")
        self.assertEqual([event["type"] for event in self.events], ["klima"])

    async def test_scenes_skip_an_inactive_light(self):
        self.assertEqual([op["node"] for op in web._scene_ops(self.rt, "lights_off")], [5])
        await self.mark(5)
        self.assertEqual(web._scene_ops(self.rt, "lights_off"), [])

    async def test_a_rule_skips_only_its_inactive_targets(self):
        self.rt.registry.nodes["9"] = {"type": "light"}
        self.rt.ir_queue = asyncio.Queue()
        engine = AutomationEngine(AutomationStore("unused.json"))
        engine.set_rule(Rule.from_dict({
            "id": "evening", "trigger": {"type": "time", "at": "07:30"},
            "actions": [{"op": "switch", "node": 5, "on": True}, {"op": "switch", "node": 9, "on": True},
                        {"op": "ir", "file": KLIMA["file"], "button": "off"}],
        }))
        rule = engine.store.rules["evening"]
        self.assertEqual(len(engine._fire(self.rt, rule)), 2)
        self.assertEqual(self.rt.ir_queue.qsize(), 1)
        await self.mark(5)
        await self.mark(KLIMA_KEY)
        with mock.patch.object(proxy, "_audit") as audit:
            self.assertEqual(len(engine._fire(self.rt, rule)), 1)
        self.assertEqual(self.rt.ir_queue.qsize(), 1)
        self.assertEqual([call.kwargs["result"] for call in audit.call_args_list],
                         ["skipped: inactive", "fired", "skipped: inactive"])


class AlarmSensorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(db.reset_engine_cache)
        path = Path(directory.name) / "alarm.db"
        environment = mock.patch.dict(os.environ, {"HESTIA_DB": str(path)})
        environment.start()
        self.addCleanup(environment.stop)
        _, sessions = db.init_db(path)
        self.registry = Registry("unused.json", {
            "16": {"type": "motion"}, "18": {"type": "door"}, "20": {"type": "door", "inactive": True}})
        self.engine = alarm.AlarmEngine(sessions=sessions, registry=self.registry)

    def test_the_default_sensors_leave_out_inactive_ones(self):
        self.assertEqual([row["node"] for row in self.engine.get_settings()["enabled_sensors"]], [16, 18])

    def test_uses_sensor_follows_the_settings(self):
        self.assertTrue(self.engine.uses_sensor(18))
        self.assertFalse(self.engine.uses_sensor(20))
        self.engine.put_settings({"enabled_sensors": [{"node": 16, "kind": "motion"}]}, "owner")
        self.assertFalse(self.engine.uses_sensor(18))

    def test_an_inactive_sensor_cannot_be_added(self):
        current = self.engine.get_settings()["enabled_sensors"]
        with self.assertRaisesRegex(ValueError, "alarm_sensor_inactive"):
            self.engine.put_settings({"enabled_sensors": [*current, {"node": 20, "kind": "door"}]}, "owner")
        self.assertEqual(self.engine.get_settings()["enabled_sensors"], current)
        # One that is already in use never blocks another change of the settings.
        self.registry.nodes["18"]["inactive"] = True
        self.assertEqual(self.engine.put_settings({"enabled_sensors": current}, "owner")["enabled_sensors"], current)


class InactiveEndpointTests(_WebTestBase):
    def setUp(self):
        super().setUp()
        self.rt.registry.nodes["5"] = {"type": "light", "name": "Lamp"}
        self.rt.alarm_engine = None
        for module in (proxy, web):
            klima = mock.patch.object(module, "KLIMA", KLIMA)
            klima.start()
            self.addCleanup(klima.stop)

    def read(self, path):
        status, _, body = _get(self.web.address, path)
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_round_trip(self):
        self.rt.state.klima = {"power": True, "mode": "cool", "temp": 22}
        for target in (5, KLIMA_KEY):
            status, _, body = _post(self.web.address, PATH, {"target": target, "inactive": True})
            self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        discovery = self.read("/api/discovery")
        api_contract.Discovery.model_validate(discovery)
        self.assertEqual((discovery["devices"], discovery["summary"]["total"]), ({}, 0))
        self.assertEqual((discovery["klima"], discovery["klima_state"]), ({}, None))
        hidden = self.read(PATH)
        api_contract.InactiveDevices.model_validate(hidden)
        self.assertEqual(hidden["devices"]["5"]["name"], "Lamp")
        self.assertEqual(hidden["klima"], {"available": True, "inactive": True, "file": KLIMA["file"]})
        status, _, body = _post(self.web.address, "/api/control", {"op": "switch", "node": 5, "on": True})
        self.assertEqual((status, json.loads(body)["error"]), (400, "device_inactive"))
        for target in (5, KLIMA_KEY):
            _post(self.web.address, PATH, {"target": target, "inactive": False})
        discovery = self.read("/api/discovery")
        self.assertEqual((set(discovery["devices"]), discovery["klima"]), ({"5"}, KLIMA))
        self.assertEqual(discovery["klima_state"], self.rt.state.klima)

    def test_a_sensor_in_use_is_refused_with_its_code(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=lambda _node: True)
        status, _, body = _post(self.web.address, PATH, {"target": 5, "inactive": True})
        self.assertEqual((status, json.loads(body)["error"]), (400, "alarm_sensor_in_use"))
        self.rt.alarm_engine = None

    def test_the_validator_agrees_with_the_contract(self):
        for body in ({"target": 5, "inactive": True}, {"target": "klima", "inactive": False},
                     {"target": "tv", "inactive": True}, {"target": 300, "inactive": True},
                     {"target": True, "inactive": True}, {"target": 5, "inactive": 1}, {"target": 5},
                     {"inactive": True}, {"target": 5, "inactive": True, "extra": 1}, [1]):
            with self.subTest(body=body):
                try:
                    api_contract.InactiveRequest.model_validate(body)
                    accepted = True
                except ValueError:
                    accepted = False
                self.assertEqual(web._inactive_error(body) is None, accepted)
        self.assertEqual(_post(self.web.address, PATH, {"target": "tv", "inactive": True})[0], 400)
        self.assertEqual(_post(self.web.address, PATH, b"{}", headers={"Content-Type": "text/plain"})[0], 415)
