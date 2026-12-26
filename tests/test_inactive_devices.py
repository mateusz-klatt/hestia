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

from hestia import alarm, api_contract, db, proxy, server, store_sql, web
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

    def test_payload_for_inactive_does_not_mutate_registry_and_tracks_pending(self):
        registry = Registry("unused.json", {"5": {"name": "Lamp", "room": "Hall"}})
        for key in (5, KLIMA_KEY, 9):
            payload = json.loads(registry.payload_for_inactive(key).decode("utf-8"))
            self.assertTrue(payload["nodes"][str(key)]["inactive"])
            self.assertEqual(registry.nodes, {"5": {"name": "Lamp", "room": "Hall"}})
        registry.set_pending_inactive(5, True)
        self.assertFalse(is_inactive(registry, 5))
        self.assertTrue(is_inactive(registry, 5, include_pending=True))
        registry.set_pending_inactive(5, False)
        self.assertFalse(is_inactive(registry, 5, include_pending=True))


def _runtime(registry):
    return proxy.ProxyRuntime(registry=registry)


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
        for answers in ([RuntimeError("synthetic")], [False, RuntimeError("synthetic")]):
            with self.subTest(answers=len(answers)), self.assertLogs("hestia.proxy", "ERROR"):
                self.rt.alarm_engine = SimpleNamespace(uses_sensor=mock.Mock(side_effect=answers))
                self.assertEqual(await self.mark(5), {"ok": False, "error": "alarm_unavailable"})
                self.assertFalse(is_inactive(self.rt.registry, 5))
        # The alarm has no say in the air conditioning, or in what becomes active.
        self.assertEqual(await self.mark(KLIMA_KEY), {"ok": True})
        self.assertEqual(await self.mark(KLIMA_KEY, False), {"ok": True})

    async def test_a_sensor_added_to_the_alarm_meanwhile_stays_active(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=mock.Mock(side_effect=[False, True]))
        with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
            await self.mark(7)
        self.assertFalse(is_inactive(self.rt.registry, 7))

    async def test_overlapping_requests_run_one_after_another(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=lambda node: node == 7)
        answers = await asyncio.gather(self.mark(7), self.mark(7), self.mark(5), self.mark(5), return_exceptions=True)
        self.assertEqual([str(answer) for answer in answers[:2]], ["alarm_sensor_in_use"] * 2)
        self.assertEqual(answers[2:], [{"ok": True}] * 2)
        self.assertEqual(self.events, [{"type": "discovery_changed"}])
        self.assertEqual(set(proxy._merged_discovery(_runtime(Registry.load(self.tmp / "r.json")))), {"7"})

    async def test_a_cancelled_mark_changes_nothing_before_writing(self):
        entered, gate = asyncio.Event(), asyncio.Event()
        calls = 0

        async def alarm_check(_rt, _target):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await gate.wait()
            return None

        with mock.patch.object(proxy, "_alarm_objection", alarm_check):
            task = asyncio.create_task(self.mark(5))
            await entered.wait()
            self.assertFalse(is_inactive(self.rt.registry, 5))
            self.assertTrue(is_inactive(self.rt.registry, 5, include_pending=True))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(is_inactive(self.rt.registry, 5))
        self.assertFalse(is_inactive(self.rt.registry, 5, include_pending=True))
        self.assertFalse((self.tmp / "r.json").exists())
        self.assertFalse(self.rt.registry.dirty)

    async def test_a_concurrent_persist_never_flushes_an_uncommitted_inactive_flag(self):
        entered, gate = asyncio.Event(), asyncio.Event()
        calls = 0

        async def alarm_check(_rt, _target):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await gate.wait()
                return proxy.ALARM_SENSOR_IN_USE
            return None

        with mock.patch.object(proxy, "_alarm_objection", alarm_check):
            mark_task = asyncio.create_task(self.mark(7))
            await entered.wait()
            persist_task = asyncio.create_task(proxy._persist(self.rt))
            await asyncio.sleep(0)
            self.assertFalse(persist_task.done())
            gate.set()
            with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
                await mark_task
            await persist_task
        self.assertFalse(is_inactive(self.rt.registry, 7))
        self.assertFalse(is_inactive(Registry.load(self.tmp / "r.json"), 7))

    async def test_a_cancelled_mark_stays_consistent_with_disk(self):
        import threading

        for fail_write in (False, True):
            with self.subTest(fail_write=fail_write):
                self.setUp()
                self.rt.cover_confirm = {5: {}, 7: {}}
                started, release = threading.Event(), threading.Event()
                real_write = self.rt.registry.write_payload

                def blocking_write(payload):
                    started.set()
                    release.wait(timeout=5)
                    if fail_write:
                        raise OSError("disk")
                    real_write(payload)

                with mock.patch.object(self.rt.registry, "write_payload", blocking_write):
                    task = asyncio.create_task(self.mark(5))
                    await asyncio.to_thread(started.wait, 5)
                    task.cancel()
                    await asyncio.sleep(0)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                if fail_write:
                    self.assertFalse(is_inactive(self.rt.registry, 5))
                    self.assertFalse((self.tmp / "r.json").exists())
                    self.assertIn(5, self.rt.cover_confirm)
                    self.assertEqual(self.events, [])
                else:
                    self.assertTrue(is_inactive(self.rt.registry, 5))
                    self.assertTrue(is_inactive(Registry.load(self.tmp / "r.json"), 5))
                    self.assertNotIn(5, self.rt.cover_confirm)
                    self.assertEqual(self.events, [{"type": "discovery_changed"}])

    async def test_pending_mark_does_not_taint_fresh_alarm_defaults_and_blocks_put_settings(self):
        self.addCleanup(db.reset_engine_cache)
        _engine, sessions = db.init_db(self.tmp / "alarm.db")
        self.rt.registry = Registry(self.tmp / "alarm_r.json", {"5": {"type": "light", "name": "Lamp"}, "8": {"name": "New"}})
        engine = alarm.AlarmEngine(sessions=sessions, registry=self.rt.registry)
        self.addCleanup(lambda: asyncio.run(engine.shutdown()))
        self.rt.alarm_engine = engine
        # Node 8 becomes a typed motion sensor while mark(8) waits for save_lock; fresh alarm defaults
        # must still see node 8 as active (not provisionally hidden) and refuse the mark.
        async with self.rt.save_lock:
            task = asyncio.create_task(self.mark(8))
            await asyncio.sleep(0.05)
            self.rt.registry.nodes["8"]["type"] = "motion"
        with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
            await task
        self.assertFalse(is_inactive(self.rt.registry, 8))
        self.assertEqual(engine.get_settings()["enabled_sensors"], [{"node": 8, "kind": "motion"}])
        # Explicit settings validation must still reject a node whose inactive mark is in flight.
        import threading
        started, release = threading.Event(), threading.Event()
        self.rt.registry.nodes["9"] = {"type": "door", "name": "Back Door"}
        def blocking_fail(_payload):
            started.set()
            release.wait(timeout=5)
            raise OSError("disk")
        with mock.patch.object(self.rt.registry, "write_payload", blocking_fail):
            mark_task = asyncio.create_task(self.mark(9))
            await asyncio.to_thread(started.wait, 5)
            with self.assertRaisesRegex(ValueError, "alarm_sensor_inactive"):
                await asyncio.to_thread(
                    engine.put_settings,
                    {"enabled_sensors": [{"node": 8, "kind": "motion"}, {"node": 9, "kind": "door"}]},
                    "admin",
                )
            release.set()
            res = await mark_task
        self.assertIn("registry save failed", res["error"])
        self.assertFalse(is_inactive(self.rt.registry, 9))
        self.assertFalse(is_inactive(self.rt.registry, 9, include_pending=True))

    async def test_concurrent_type_edit_and_settings_read_during_write_cannot_watch_hidden_sensor(self):
        import threading
        self.addCleanup(db.reset_engine_cache)
        _engine, sessions = db.init_db(self.tmp / "alarm_write_race.db")
        self.rt.registry = Registry(self.tmp / "alarm_wr.json", {"5": {"type": "light"}, "8": {"name": "New"}})
        engine = alarm.AlarmEngine(sessions=sessions, registry=self.rt.registry)
        self.addCleanup(lambda: asyncio.run(engine.shutdown()))
        self.rt.alarm_engine = engine
        started, release = threading.Event(), threading.Event()
        real_write = self.rt.registry.write_payload

        def blocking_write(payload):
            started.set()
            release.wait(timeout=5)
            real_write(payload)

        with mock.patch.object(self.rt.registry, "write_payload", blocking_write):
            mark_task = asyncio.create_task(self.mark(8))
            await asyncio.to_thread(started.wait, 5)
            # Node 8 is typed as a door sensor while its inactive write is already in flight.
            self.rt.registry.set_user(8, dtype="door")
            # Implicit default seeding must NOT persist node 8 while its inactive mark is pending.
            await asyncio.to_thread(engine.get_settings)
            # Explicit put_settings on an unseeded alarm must STILL reject pending node 8.
            with self.assertRaisesRegex(ValueError, "alarm_sensor_inactive"):
                await asyncio.to_thread(
                    engine.put_settings, {"enabled_sensors": [{"node": 8, "kind": "door"}]}, "admin",
                )
            release.set()
            self.assertEqual(await mark_task, {"ok": True})
        self.assertTrue(is_inactive(self.rt.registry, 8))
        self.assertEqual(engine.get_settings()["enabled_sensors"], [])

    async def test_legacy_saved_automation_with_control_char_ir_reloads_and_fires_valid_sibling(self):
        import datetime
        self.addCleanup(db.reset_engine_cache)
        self.rt.ir_queue = asyncio.Queue()
        legacy_rule = {
            "id": "legacy-mixed",
            "enabled": True,
            "modes": ["proxy", "standalone"],
            "trigger": {"type": "time", "at": "07:00"},
            "conditions": [],
            "actions": [
                {"op": "ir", "file": "/ext/infrared/klima.ir\x00.txt", "button": "off"},
                {"op": "switch", "node": 7, "on": True},
            ],
        }
        # Strict validation rejects control characters on new writes.
        with self.assertRaisesRegex(ValueError, "control characters"):
            Rule.from_dict(legacy_rule)
        # JSON loader preserves the legacy rule and round-trips through save().
        json_path = self.tmp / "legacy_rules.json"
        json_path.write_text(json.dumps({"schema": 1, "rules": [legacy_rule]}), encoding="utf-8")
        json_store = AutomationStore.load(json_path)
        self.assertIn("legacy-mixed", json_store.rules)
        json_store.save()
        self.assertIn("legacy-mixed", AutomationStore.load(json_path).rules)
        # SQLite loader and SQLite-to-JSON rollback export both preserve the legacy rule.
        legacy_db = self.tmp / "legacy_auto.db"
        sql_engine, sessions = db.init_db(legacy_db)
        with sessions.begin() as session:
            session.add(db.Node(key="7", entry_json=json.dumps({"type": "light", "name": "Hall"})))
            session.add(db.Automation(id="legacy-mixed", position=0, rule_json=json.dumps(legacy_rule)))
        db_store = store_sql.load_automations(sql_engine, json_path, writer=store_sql.automations_db_writer(sql_engine))
        self.assertIn("legacy-mixed", db_store.rules)
        export_reg, export_auto = self.tmp / "export_reg.json", self.tmp / "export_auto.json"
        self.assertTrue(store_sql.export_to_json(
            registry_path=export_reg, automations_path=export_auto, path=legacy_db))
        self.assertIn("legacy-mixed", AutomationStore.load(export_auto).rules)
        self.assertIn("7", Registry.load(export_reg).nodes)
        # An actually corrupt rule fails export BEFORE writing registry.json.
        corrupt_db = self.tmp / "corrupt_auto.db"
        _ceng, csessions = db.init_db(corrupt_db)
        with csessions.begin() as session:
            session.add(db.Node(key="7", entry_json=json.dumps({"type": "light"})))
            session.add(db.Automation(id="broken", position=0, rule_json=json.dumps({"id": "broken"})))
        corrupt_reg, corrupt_auto = self.tmp / "corrupt_reg.json", self.tmp / "corrupt_auto.json"
        with self.assertRaises(ValueError):
            store_sql.export_to_json(registry_path=corrupt_reg, automations_path=corrupt_auto, path=corrupt_db)
        self.assertFalse(corrupt_reg.exists())
        self.assertFalse(corrupt_auto.exists())
        # Dispatching skips only the invalid IR action (audited as skipped: invalid) while firing the valid sibling.
        auto_engine = AutomationEngine(db_store)
        with self.assertLogs("hestia.automations", "WARNING"), \
                mock.patch.object(proxy, "_audit") as audit:
            frames = auto_engine.on_time(self.rt, datetime.datetime(2026, 6, 1, 7, 0))
        self.assertTrue(self.rt.ir_queue.empty())
        self.assertEqual(len(frames), 1)
        results = [(call.args[2], call.kwargs["result"]) for call in audit.call_args_list]
        self.assertEqual(results, [("ir", "skipped: invalid"), ("switch", "fired")])

    async def test_removed_klima_file_reactivate_and_deactivate_race_is_rejected(self):
        await self.mark(KLIMA_KEY)
        with mock.patch.object(proxy, "KLIMA", {}):
            # Hold inactive_lock while both requests start so both queue behind the lock before either runs.
            async with self.rt.inactive_lock:
                first_task = asyncio.create_task(self.mark(KLIMA_KEY, False))
                second_task = asyncio.create_task(self.mark(KLIMA_KEY, True))
                await asyncio.sleep(0)
            first, second = await asyncio.gather(first_task, second_task, return_exceptions=True)
        self.assertEqual(first, {"ok": True})
        self.assertIsInstance(second, ValueError)
        self.assertEqual(str(second), "unknown device")
        self.assertFalse(is_inactive(self.rt.registry, KLIMA_KEY))

    async def test_a_device_stays_active_when_only_the_save_failed(self):
        await self.mark(5)
        self.events.clear()
        with mock.patch.object(self.rt.registry, "write_payload", side_effect=OSError("disk")):
            self.assertFalse((await self.mark(5, False))["ok"])
        self.assertFalse(is_inactive(self.rt.registry, 5))
        self.assertTrue(self.rt.registry.dirty)
        self.assertEqual(self.events, [{"type": "discovery_changed"}])
        # Trying again stores it.
        self.assertEqual(await self.mark(5, False), {"ok": True})
        self.assertFalse(is_inactive(Registry.load(self.tmp / "r.json"), 5))

    async def test_a_blind_is_not_sent_its_command_again(self):
        self.rt.cover_confirm = {5: {}, 7: {}}
        await self.mark(5)
        self.assertEqual(self.rt.cover_confirm, {7: {}})

    async def test_a_failed_save_changes_nothing(self):
        self.rt.registry.dirty = True
        with mock.patch.object(self.rt.registry, "write_payload", side_effect=OSError("disk")):
            response = await self.mark(5)
        self.assertIn("registry save failed", response["error"])
        self.assertFalse(is_inactive(self.rt.registry, 5))
        self.assertFalse(is_inactive(self.rt.registry, 5, include_pending=True))
        self.assertTrue(self.rt.registry.dirty)
        self.assertEqual(self.events, [])

    async def test_control_is_refused_without_sending_anything(self):
        self.rt.ir_queue = asyncio.Queue()
        await self.mark(5)
        await self.mark(KLIMA_KEY)
        for op in ({"op": "switch", "node": 5, "on": True}, {"op": "switch", "node": "0x05", "on": True},
                   {"op": "lights", "channels": [[5, 99], [7, 99]]}, {"op": "lights", "channels": [[5, 99]]},
                   {"op": "ir", "file": KLIMA["file"], "button": "off"},
                   {"op": "ir", "file": "/ext/infrared/Klima.ir", "button": "off"},
                   {"op": "ir", "file": "/ext/infrared/./klima.ir", "button": "off"},
                   {"op": "ir", "file": "//ext//infrared/x/../klima.ir", "button": "off"},
                   {"op": "ir", "file": "/ext/infrared\\klima.ir", "button": "off"},
                   {"op": "ir", "file": "/any/infrared/klima.ir", "button": "off"},
                   {"op": "ir", "file": "/ext/infrared/klima.ir.", "button": "off"},
                   {"op": "ir", "file": "/ext/infrared/klima.ir ", "button": "off"},
                   {"op": "ir", "file": "/any/infrared. /x/../KLIMA.IR. ", "button": "off"},
                   {"op": "ir", "file": "/../ext/infrared/klima.ir", "button": "off"}):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, "device_inactive"):
                await proxy.process_control_op(self.rt, op)
        for bad_ir in ({"op": "ir", "file": "/ext/infrared/klima.ir\x00.txt", "button": "off"},
                       {"op": "ir", "file": "/ext/infrared/tv.ir\n", "button": "off"},
                       {"op": "ir", "file": "/ext/infrared/tv.ir", "button": "off\x00"},
                       {"op": "ir", "file": "/ext/infrared/tv.ir", "button": "off\x7f"}):
            with self.subTest(bad_ir=bad_ir):
                res = await proxy.process_control_op(self.rt, bad_ir)
                self.assertFalse(res["ok"])
                self.assertIn("control characters", res["error"])
        with self.assertRaisesRegex(ValueError, "control characters"):
            Rule.from_dict({
                "id": "bad-ir",
                "trigger": {"type": "time", "at": "07:00"},
                "actions": [{"op": "ir", "file": "/ext/infrared/klima.ir\x00.txt", "button": "off"}],
            })
        engine = AutomationEngine(AutomationStore(self.tmp / "rules.json"))
        with self.assertLogs("hestia.automations", "WARNING"):
            engine._dispatch_ir(self.rt, SimpleNamespace(id="legacy"),
                                {"op": "ir", "file": "/ext/infrared/klima.ir\x00.txt", "button": "off"})
        self.assertTrue(self.rt.ir_queue.empty())
        self.assertEqual(proxy._canonical_ir_path("/any"), "/ext")
        self.assertEqual(proxy._canonical_ir_path("../klima.ir"), "../klima.ir")
        self.assertEqual(proxy._canonical_ir_path("/ext/infrared/klima.ir\x00.txt"), "/ext/infrared/klima.ir")
        self.assertEqual(proxy._canonical_ir_path("\x00"), ".")
        self.assertNotEqual(
            proxy._canonical_ir_path("/ext/infrared/Straße.ir"),
            proxy._canonical_ir_path("/ext/infrared/STRASSE.ir"),
        )
        self.assertIsNone(proxy._canonical_ir_path(""))
        # Unrelated FAT 8.3 short names must not be falsely matched; only explicitly configured aliases match.
        custom_klima = "/ext/infrared/living_room_ac.ir"
        self.assertFalse(proxy._is_klima_ir_file("/ext/infrared/TVREMO~1.IR", custom_klima))
        aliases = proxy._parse_ir_aliases("/ext/infrared/LIVING~1.IR, ,/any/infrared/LI1A2B~5.IR")
        self.assertEqual(aliases, ("/ext/infrared/LIVING~1.IR", "/any/infrared/LI1A2B~5.IR"))
        with mock.patch.object(proxy, "KLIMA_IR_ALIASES", aliases):
            self.assertTrue(proxy._is_klima_ir_file("/ext/infrared/living~1.ir.", custom_klima))
            self.assertTrue(proxy._is_klima_ir_file("/ext/infrared/LI1A2B~5.IR", custom_klima))
            self.assertFalse(proxy._is_klima_ir_file("/ext/infrared/TVREMO~1.IR", custom_klima))
        self.assertFalse(proxy._is_klima_ir_file("/ext/infrared/klima.ir", ""))
        # Other devices and remotes work as before.
        for op in ({"op": "switch", "node": 7}, {"op": "switch", "node": "x"},
                   {"op": "switch", "node": float("inf")}, {"op": "raw"},
                   {"op": "lights", "channels": [[7, 99]]}, {"op": "lights", "channels": [[]]}, {"op": "lights"},
                   {"op": "ir", "file": "/ext/infrared/tv.ir"}, {"op": "ir", "file": ""}, {"op": "ir"}):
            with self.subTest(op=op):
                self.assertIs(proxy.active_part(self.rt, op), op)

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
        proxy._record_klima_state(self.rt, "/any/infrared. /KLIMA.IR. ", "on_cool_22")
        self.assertEqual(self.rt.state.klima, {"power": True, "mode": "cool", "temp": 22})
        self.assertEqual(self.events, [])
        await self.mark(KLIMA_KEY, False)
        self.events.clear()
        proxy._record_klima_state(self.rt, "/ext/infrared\\./klima.ir.", "off")
        self.assertEqual([event["type"] for event in self.events], ["klima"])

    async def test_inactive_node_identity_update_does_not_publish_discovery_changed(self):
        from hestia.protocol import Frame, build_frame, iter_frames, tlv

        await self.mark(7)
        self.events.clear()
        raw = build_frame(0x1E, 0x09, tlv(0x0047, b"\x07") + tlv(0x0046, b"\x80\x03\x55"))
        frame = Frame(next(iter_frames(raw)))
        self.assertFalse(proxy._feed_discovery(self.rt, frame))
        self.assertEqual(self.rt.registry.nodes["7"]["battery"], 85)
        self.assertEqual(self.events, [])

    async def test_scenes_skip_an_inactive_light(self):
        self.assertEqual([op["node"] for op in web._scene_ops(self.rt, "lights_off")], [5])
        await self.mark(5)
        self.assertEqual(web._scene_ops(self.rt, "lights_off"), [])

    async def test_a_rule_for_several_lights_leaves_out_the_inactive_one(self):
        await self.mark(5)
        action = {"op": "lights", "channels": [[5, 99], [7, 99]]}
        self.assertEqual(proxy.active_part(self.rt, action), {"op": "lights", "channels": [[7, 99]]})
        self.assertEqual(action["channels"], [[5, 99], [7, 99]])
        self.assertIsNone(proxy.active_part(self.rt, {"op": "lights", "channels": [[5, 99]]}))

    async def test_a_rule_skips_only_its_inactive_targets(self):
        self.rt.registry.nodes["9"] = {"type": "light"}
        self.rt.ir_queue = asyncio.Queue()
        engine = AutomationEngine(AutomationStore("unused.json"))
        engine.set_rule(Rule.from_dict({
            "id": "evening", "trigger": {"type": "time", "at": "07:30"},
            "actions": [{"op": "switch", "node": 5, "on": True}, {"op": "switch", "node": 9, "on": True},
                        {"op": "ir", "file": KLIMA["file"], "button": "off"},
                        {"op": "lights", "channels": [[5, 99], [9, 99]]}],
        }))
        rule = engine.store.rules["evening"]
        self.assertEqual(len(engine._fire(self.rt, rule)), 3)
        self.assertEqual(self.rt.ir_queue.qsize(), 1)
        await self.mark(5)
        await self.mark(KLIMA_KEY)
        with mock.patch.object(proxy, "_audit") as audit:
            self.assertEqual(len(engine._fire(self.rt, rule)), 2)
        self.assertEqual(self.rt.ir_queue.qsize(), 1)
        self.assertEqual([call.kwargs["result"] for call in audit.call_args_list],
                         ["skipped: inactive", "fired", "skipped: inactive", "fired: inactive left out"])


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
        self.addCleanup(lambda: asyncio.run(self.engine.shutdown()))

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


class MarkingWithTheAlarmTests(AlarmSensorTests):
    """The op together with the real alarm engine, whose sensor list is not stored yet."""

    def mark(self, node):
        return asyncio.run(proxy.process_control_op(
            self.rt, {"op": "inactive_set", "target": node, "inactive": True}))

    def setUp(self):
        super().setUp()
        self.rt = proxy.ProxyRuntime(registry=self.registry)
        self.rt.alarm_engine = self.engine
        self.registry.write_payload = mock.Mock()

    def test_a_default_sensor_is_refused_and_stays_in_the_alarm(self):
        with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
            self.mark(18)
        self.assertEqual([row["node"] for row in self.engine.get_settings()["enabled_sensors"]], [16, 18])

    def test_a_sensor_taken_out_of_the_alarm_can_be_marked(self):
        self.engine.put_settings({"enabled_sensors": [{"node": 16, "kind": "motion"}]}, "owner")
        self.assertEqual(self.mark(18), {"ok": True})
        with self.assertRaisesRegex(ValueError, "alarm_sensor_inactive"):
            self.engine.put_settings({"enabled_sensors": [{"node": 18, "kind": "door"}]}, "owner")


class InactiveEndpointTests(_WebTestBase):
    def setUp(self):
        super().setUp()
        self.rt.registry.nodes["5"] = {"type": "light", "name": "Lamp"}
        self.rt.alarm_engine = None
        for module in (proxy, web):
            klima = mock.patch.object(module, "KLIMA", KLIMA)
            klima.start()
            self.addCleanup(klima.stop)

    def read(self, path, headers=None):
        status, _, body = _get(self.web.address, path, headers=headers)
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
        with mock.patch.object(proxy, "KLIMA_IR_ALIASES", ("/ext/infrared/LIVING~1.IR",)):
            # Unversioned and legacy contract requests omit klima.aliases even when configured.
            unversioned = self.read(PATH)
            legacy = self.read(PATH, headers={"X-Hestia-Contract-Version": api_contract.ALARM_CREDENTIAL_VERSION_LABEL})
            opted_in = self.read(
                PATH, headers={"X-Hestia-Contract-Version": api_contract.INACTIVE_KLIMA_ALIASES_VERSION_LABEL}
            )
            bad_status, _, bad_body = _get(self.web.address, PATH, headers={"X-Hestia-Contract-Version": "0.999.0"})
        for payload in (unversioned, legacy, opted_in):
            api_contract.InactiveDevices.model_validate(payload)
        self.assertEqual(unversioned["klima"], {"available": True, "inactive": True, "file": KLIMA["file"]})
        self.assertEqual(legacy["klima"], {"available": True, "inactive": True, "file": KLIMA["file"]})
        self.assertEqual(
            opted_in["klima"],
            {"available": True, "inactive": True, "file": KLIMA["file"], "aliases": ["/ext/infrared/LIVING~1.IR"]},
        )
        self.assertEqual((bad_status, json.loads(bad_body)), (400, {"ok": False, "error": "contract_version_invalid"}))
        status, _, body = _post(self.web.address, "/api/control", {"op": "switch", "node": 5, "on": True})
        self.assertEqual((status, json.loads(body)["error"]), (400, "device_inactive"))
        for target in (5, KLIMA_KEY):
            _post(self.web.address, PATH, {"target": target, "inactive": False})
        discovery = self.read("/api/discovery")
        self.assertEqual((set(discovery["devices"]), discovery["klima"]), ({"5"}, KLIMA))
        self.assertEqual(discovery["klima_state"], self.rt.state.klima)

    def test_configured_buttons_of_the_air_conditioning_go_with_it(self):
        buttons = [{"label": "Cool", "file": "/ext/infrared/Klima.ir", "button": "on_cool_22"},
                   {"label": "TV", "file": "/ext/infrared/tv.ir", "button": "Power"}]
        with mock.patch.object(web, "IR_BUTTONS", buttons):
            self.assertEqual(self.read("/api/discovery")["ir_buttons"], buttons)
            _post(self.web.address, PATH, {"target": KLIMA_KEY, "inactive": True})
            self.assertEqual(self.read("/api/discovery")["ir_buttons"], buttons[1:])

    def test_a_light_marked_during_a_scene_does_not_stop_it(self):
        self.rt.registry.nodes["6"] = {"type": "light"}
        sent = []

        async def control(rt, op):
            sent.append(op["node"])
            rt.registry.set_inactive(6, True)
            return {"ok": True}

        with mock.patch.object(web, "process_control_op", control):
            status, _, body = _post(self.web.address, "/api/scene", {"op": "lights_off"})
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "sent": 1, "total": 2}))
        self.assertEqual(sent, [5])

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
                self.assertEqual(web._mark_error(body, "inactive") is None, accepted)
        self.assertEqual(_post(self.web.address, PATH, {"target": "tv", "inactive": True})[0], 400)
        self.assertEqual(_post(self.web.address, PATH, b"{}", headers={"Content-Type": "text/plain"})[0], 415)

    def test_ir_endpoint_returns_400_on_control_characters(self):
        for payload in (
            {"file": "/ext/infrared/klima.ir\x00.txt", "button": "off"},
            {"file": "/ext/infrared/tv.ir", "button": "off\n"},
        ):
            with self.subTest(payload=payload):
                status, _, body = _post(self.web.address, "/api/ir", payload)
                self.assertEqual(status, 400)
                self.assertIn(b"control characters", body)
