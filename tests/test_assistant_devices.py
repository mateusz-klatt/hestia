"""The devices that an admin allows assistants to control (#597). The mark alone controls nothing."""
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hestia import api_contract, proxy
from hestia.classifier import DeviceType
from hestia.registry import ASSISTANT_TYPES, KLIMA_KEY, Registry, assistant_allowed, channel_mode, is_multi_channel
from tests.test_web import _WebTestBase, _get, _post

PATH = "/api/assistant-devices"
KLIMA = {"file": "/ext/infrared/synthetic.ir", "modes": {}, "power_on": {"cool": [22]}, "presets": ["off"]}
NODES = {"5": {"type": "light", "name": "Synthetic lamp"}, "6": {"type": "plug"}, "7": {"type": "door"},
         "8": {"type": "unknown"}, "9": {"type": "blind", "inactive": True}}


def _runtime(folder):
    return proxy.ProxyRuntime(registry=Registry(folder / "r.json", {node: dict(entry) for node, entry in NODES.items()}))


class RegistryTests(unittest.TestCase):
    def test_the_mark_keeps_every_other_field(self):
        registry = Registry("unused.json", {"5": {"name": "Synthetic lamp"}})
        self.assertFalse(assistant_allowed(registry, 5))
        registry.set_assistant(5, True)
        self.assertTrue(registry.dirty)
        self.assertEqual(registry.nodes, {"5": {"name": "Synthetic lamp", "assistant": True}})
        registry.set_assistant(5, False)
        registry.set_assistant(6, False)
        self.assertEqual(registry.nodes, {"5": {"name": "Synthetic lamp"}})

    def test_only_a_stored_true_allows(self):
        for value in (1, "true", None, False):
            self.assertFalse(assistant_allowed(Registry("unused.json", {"5": {"assistant": value}}), 5))

    def test_a_type_that_cannot_be_allowed_takes_the_mark_away_for_good(self):
        for change in (lambda registry: registry.set_user(5, dtype="door"),
                       lambda registry: registry.observe(5, "door", "high")):
            registry = Registry("unused.json", {"5": {"type": "light", "assistant": True}})
            registry.observe(5, "blind", "high")
            self.assertTrue(assistant_allowed(registry, 5))
            change(registry)
            registry.set_user(5, dtype="light")
            self.assertFalse(assistant_allowed(registry, 5))

    def test_the_two_marks_of_the_air_conditioning_do_not_remove_each_other(self):
        registry = Registry("unused.json")
        registry.set_assistant(KLIMA_KEY, True)
        registry.set_inactive(KLIMA_KEY, True)
        registry.set_inactive(KLIMA_KEY, False)
        self.assertEqual(registry.nodes, {KLIMA_KEY: {"assistant": True}})
        registry.set_inactive(KLIMA_KEY, True)
        registry.set_assistant(KLIMA_KEY, False)
        self.assertEqual(registry.nodes, {KLIMA_KEY: {"inactive": True}})
        registry.set_inactive(KLIMA_KEY, False)
        self.assertEqual(registry.nodes, {})

    def test_a_new_type_is_refused_until_somebody_judges_it(self):
        self.assertEqual({kind.value for kind in DeviceType} - ASSISTANT_TYPES,
                         {"door", "motion", "smoke", "water", "unknown"})

    def test_multi_channel_latches_and_clears_without_touching_other_fields(self):
        registry = Registry("unused.json", {"5": {"name": "Synthetic lamp"}})
        self.assertFalse(is_multi_channel(registry, 5))
        self.assertFalse(is_multi_channel(registry, KLIMA_KEY))
        self.assertFalse(is_multi_channel(None, 5))
        with self.assertRaisesRegex(ValueError, "klima"):
            registry.set_multi_channel(KLIMA_KEY, True)
        self.assertFalse(registry.set_multi_channel(6, False))
        self.assertFalse(registry.dirty)
        self.assertTrue(registry.set_multi_channel(5, True))
        self.assertTrue(registry.dirty)
        self.assertTrue(is_multi_channel(registry, 5))
        registry.dirty = False
        self.assertFalse(registry.set_multi_channel(5, True))
        self.assertFalse(registry.dirty)
        self.assertNotIn("channels", registry.nodes["5"])
        for changed in (True, False):  # an administrator says so later, and then again
            self.assertIs(registry.set_multi_channel(5, True, both=True), changed)
            self.assertIs(registry.dirty, changed)
            self.assertEqual(registry.nodes["5"]["channels"], 2)
            registry.dirty = False
        self.assertFalse(registry.set_multi_channel(5, True))
        self.assertTrue(registry.set_multi_channel(5, False))
        self.assertTrue(registry.dirty)
        self.assertFalse(is_multi_channel(registry, 5))
        self.assertEqual(registry.nodes["5"], {"name": "Synthetic lamp"})
        registry.dirty = False
        self.assertFalse(registry.set_multi_channel(5, False))
        self.assertFalse(registry.dirty)
        # Per-endpoint user edits auto-latch multi_channel for ep >= 1, while ep == 0 does not.
        registry.set_user(5, name="Synthetic ep0", ep=0)
        self.assertFalse(is_multi_channel(registry, 5))
        registry.set_user(5, name="Synthetic gang", ep=1)
        self.assertTrue(is_multi_channel(registry, 5))

    def test_channel_mode_stores_one_two_unknown_and_real_gang_overrides_one(self):
        from hestia.registry import usable_nodes
        registry = Registry("unused.json", {"5": {"name": "Synthetic relay"}})
        self.assertEqual(channel_mode(registry, 5), "unknown")
        self.assertEqual(channel_mode(registry, KLIMA_KEY), "unknown")
        self.assertEqual(channel_mode(None, 5), "unknown")
        with self.assertRaisesRegex(ValueError, "klima"):
            registry.set_channel_mode(KLIMA_KEY, "one")
        with self.assertRaisesRegex(ValueError, "invalid channel mode"):
            registry.set_channel_mode(5, "three")
        self.assertTrue(registry.set_channel_mode(5, "one"))
        self.assertEqual(channel_mode(registry, 5), "one")
        self.assertEqual(registry.nodes["5"]["channels"], 1)
        self.assertNotIn("multi_channel", registry.nodes["5"])
        registry.dirty = False
        self.assertFalse(registry.set_channel_mode(5, "one"))
        self.assertFalse(registry.dirty)
        # Real multi-channel report overrides a mistaken "one" and drops channels=1.
        self.assertTrue(registry.set_multi_channel(5, True))
        self.assertEqual(channel_mode(registry, 5), "two")
        self.assertNotIn("channels", registry.nodes["5"])
        # Explicit set_channel_mode("two") sets channels=2; "unknown" clears both.
        self.assertTrue(registry.set_channel_mode(5, "two"))
        self.assertEqual(registry.nodes["5"]["channels"], 2)
        self.assertTrue(registry.set_channel_mode(5, "unknown"))
        self.assertEqual(channel_mode(registry, 5), "unknown")
        self.assertNotIn("channels", registry.nodes["5"])
        # Per-endpoint edit (ep >= 1) and corrupt endpoint_names also override "one".
        self.assertTrue(registry.set_channel_mode(5, "one"))
        registry.set_user(5, name="Synthetic gang", ep=1)
        self.assertEqual(channel_mode(registry, 5), "two")
        self.assertNotIn("channels", registry.nodes["5"])
        repaired = usable_nodes({"5": {"channels": 1, "endpoint_names": {"bad": "x"}}})
        self.assertTrue(repaired["5"]["multi_channel"])
        self.assertNotIn("channels", repaired["5"])
        # Clearing via set_multi_channel(False) clears channels=1 even without multi_channel.
        registry.set_channel_mode(5, "one")
        self.assertTrue(registry.set_multi_channel(5, False))
        self.assertEqual(channel_mode(registry, 5), "unknown")


class MarkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rt = _runtime(self.tmp)
        klima = mock.patch.object(proxy, "KLIMA", KLIMA)
        klima.start()
        self.addCleanup(klima.stop)

    async def mark(self, target, allowed=True):
        return await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": target, "allowed": allowed})

    def stored(self, target):
        return assistant_allowed(Registry.load(self.tmp / "r.json"), target)

    async def test_nothing_is_allowed_at_first(self):
        self.assertEqual(proxy.assistant_targets(self.rt), {5: False, 6: False, KLIMA_KEY: False})
        with mock.patch.object(proxy, "KLIMA", {}):
            self.assertEqual(proxy.assistant_targets(self.rt), {5: False, 6: False})

    async def test_a_device_is_allowed_and_not_any_more(self):
        for target in (5, KLIMA_KEY):
            for allowed in (True, True, False, False):
                self.assertEqual(await self.mark(target, allowed), {"ok": True})
                self.assertIs(proxy.assistant_targets(self.rt)[target], allowed)
                self.assertIs(self.stored(target), allowed)

    async def test_what_cannot_be_allowed(self):
        for target in (7, 8, 9, 99):  # a door, an unknown type, an inactive device, no device
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "assistant_target_not_allowed"):
                await self.mark(target)
        for target, allowed in (("x", True), (True, True), (None, True), (5, "yes"), (5, None)):
            with self.subTest(target=target, allowed=allowed), self.assertRaisesRegex(ValueError, "requires"):
                await self.mark(target, allowed)
        for bad_op in ({"op": "assistant_set", "target": 5},
                       {"op": "assistant_set", "target": KLIMA_KEY, "multi_channel": True},
                       {"op": "assistant_set", "target": 5, "multi_channel": "yes"},
                       {"op": "assistant_set", "target": 5, "multi_channel": True, "channel_mode": "two"},
                       {"op": "assistant_set", "target": KLIMA_KEY, "channel_mode": "one"},
                       {"op": "assistant_set", "target": 5, "channel_mode": "three"}):
            with self.subTest(bad_op=bad_op), self.assertRaisesRegex(ValueError, "requires|not both"):
                await proxy.process_control_op(self.rt, bad_op)
        self.assertEqual(self.rt.registry.nodes, NODES)

    async def test_multi_channel_mark_targets_validation_and_rollback(self):
        self.rt.registry.nodes["10"] = {"type": "light"}
        self.rt.state.levels[10] = 50  # dimmer without channels -> omitted from multi_channel targets
        self.assertEqual(proxy.assistant_multi_channel_targets(self.rt), {5: False, 6: False})
        for bad_target in (7, 8, 9, 10, 99):
            with self.subTest(target=bad_target), self.assertRaisesRegex(ValueError, "multi_channel_not_supported"):
                await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": bad_target, "multi_channel": True})
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 5, "multi_channel": True}), {"ok": True})
        self.assertEqual(proxy.assistant_multi_channel_targets(self.rt), {5: True, 6: False})
        self.assertTrue(is_multi_channel(Registry.load(self.tmp / "r.json"), 5))
        self.assertEqual(Registry.load(self.tmp / "r.json").nodes["5"]["channels"], 2)
        # Active channel labels or whole-home gang exclusions block clearing multi_channel.
        self.rt.registry.nodes["5"]["endpoint_names"] = {"1": "Synthetic left"}
        with self.assertRaisesRegex(ValueError, "multi_channel_configured"):
            await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": 5, "multi_channel": False})
        self.rt.registry.nodes["5"]["endpoint_names"] = {"1": ""}
        self.rt.registry.nodes["5"]["endpoint_exclude"] = {"2": True}
        with self.assertRaisesRegex(ValueError, "multi_channel_configured"):
            await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": 5, "multi_channel": False})
        # Empty/false leftovers and cached gang state are rolled back on save failure, and cleared once saved.
        self.rt.registry.nodes["5"]["endpoint_exclude"] = {"2": False}
        self.rt.state.gang[5] = {1: True}
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            failed = await proxy.process_control_op(self.rt, {"op": "assistant_set", "target": 5, "multi_channel": False})
            self.assertFalse(failed["ok"])
        self.assertTrue(is_multi_channel(self.rt.registry, 5))
        self.assertEqual(self.rt.registry.nodes["5"]["channels"], 2)
        self.assertEqual(self.rt.registry.nodes["5"]["endpoint_names"], {"1": ""})
        self.assertEqual(self.rt.registry.nodes["5"]["endpoint_exclude"], {"2": False})
        self.assertEqual(self.rt.state.gang[5], {1: True})
        # Also test clearing a non-existent node, then clearing cached gang state + publishing discovery_changed.
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 77, "multi_channel": False}), {"ok": True})
        sub = await self.rt.event_bus.try_subscribe()
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 5, "multi_channel": False}), {"ok": True})
        self.assertEqual(sub.queue.get_nowait(), {"type": "discovery_changed"})
        self.assertFalse(is_multi_channel(Registry.load(self.tmp / "r.json"), 5))
        self.assertNotIn("endpoint_names", self.rt.registry.nodes["5"])
        self.assertNotIn("endpoint_exclude", self.rt.registry.nodes["5"])
        self.assertNotIn(5, self.rt.state.gang)
        self.assertTrue(self.rt.state.dirty)
        # Clearing again when no gang state or dicts remain is idempotent and handles save failure when prior_multi=False.
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            failed2 = await proxy.process_control_op(
                self.rt, {"op": "assistant_set", "target": 6, "allowed": True, "multi_channel": False})
            self.assertFalse(failed2["ok"])
        self.assertFalse(assistant_allowed(self.rt.registry, 6))
        self.assertFalse(is_multi_channel(self.rt.registry, 6))
        # Already-stored allowed=True stays True if a subsequent multi_channel=True save fails.
        self.assertEqual(await self.mark(6, True), {"ok": True})
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            failed3 = await proxy.process_control_op(
                self.rt, {"op": "assistant_set", "target": 6, "allowed": True, "multi_channel": True})
            self.assertFalse(failed3["ok"])
        self.assertTrue(assistant_allowed(self.rt.registry, 6))
        self.assertTrue(is_multi_channel(self.rt.registry, 6))

    async def test_channel_mode_op_sets_and_rolls_back_one_two_unknown(self):
        # Roll back to prior_mode="one" and prior_mode="two" (both=False/True) on save failure.
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 5, "channel_mode": "one"}), {"ok": True})
        self.assertEqual(channel_mode(Registry.load(self.tmp / "r.json"), 5), "one")
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            failed = await proxy.process_control_op(
                self.rt, {"op": "assistant_set", "target": 5, "channel_mode": "unknown"})
            self.assertFalse(failed["ok"])
        self.assertEqual(channel_mode(self.rt.registry, 5), "one")
        # Real multi_channel=True without channels=2 rolls back with prior_both=False.
        self.rt.registry.set_multi_channel(5, True)
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            failed2 = await proxy.process_control_op(
                self.rt, {"op": "assistant_set", "target": 5, "channel_mode": "one"})
            self.assertFalse(failed2["ok"])
        self.assertEqual(channel_mode(self.rt.registry, 5), "two")
        self.assertNotIn("channels", self.rt.registry.nodes["5"])
        # channel_mode="two" sets channels=2 and stays fail-safe if save fails.
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 6, "channel_mode": "two"}), {"ok": True})
        self.assertEqual(self.rt.registry.nodes["6"]["channels"], 2)
        self.assertEqual(proxy.assistant_channel_mode_targets(self.rt), {5: "two", 6: "two"})
        # Setting "one" clears cached gang state once saved.
        self.rt.state.gang[6] = {1: True}
        self.assertEqual(await proxy.process_control_op(
            self.rt, {"op": "assistant_set", "target": 6, "channel_mode": "one"}), {"ok": True})
        self.assertNotIn(6, self.rt.state.gang)
        self.assertEqual(channel_mode(Registry.load(self.tmp / "r.json"), 6), "one")

    async def test_a_mark_does_not_count_once_the_device_has_another_type_or_is_inactive(self):
        await self.mark(5)
        await self.mark(KLIMA_KEY)
        self.rt.registry.set_inactive(5, True)
        self.rt.registry.set_inactive(KLIMA_KEY, True)
        self.assertEqual(proxy.assistant_targets(self.rt), {6: False})
        self.rt.registry.set_inactive(5, False)
        self.rt.registry.set_user(5, dtype="door")
        self.assertNotIn(5, proxy.assistant_targets(self.rt))
        self.assertEqual(await self.mark(5, False), {"ok": True})  # taking it away always works
        self.assertFalse(self.stored(5))

    async def test_a_device_of_the_alarm_is_refused(self):
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=lambda node: node == 5)
        with self.assertRaisesRegex(ValueError, "alarm_sensor_in_use"):
            await self.mark(5)
        self.assertEqual(await self.mark(6), {"ok": True})
        self.rt.alarm_engine = SimpleNamespace(uses_sensor=mock.Mock(side_effect=RuntimeError("synthetic")))
        with self.assertLogs("hestia.proxy", "ERROR"):
            self.assertEqual(await self.mark(5), {"ok": False, "error": "alarm_unavailable"})
        self.assertFalse(proxy.assistant_targets(self.rt)[5])
        self.assertEqual(await self.mark(6, False), {"ok": True})  # the alarm isn't asked for this

    async def test_a_failed_save_never_leaves_more_allowed(self):
        await self.mark(6)
        with mock.patch.object(proxy, "_persist", side_effect=OSError("synthetic")):
            for target, allowed in ((5, True), (6, False)):
                answer = await self.mark(target, allowed)
                self.assertEqual((answer["ok"], "registry save failed" in answer["error"]), (False, True))
        self.assertEqual(proxy.assistant_targets(self.rt), {5: False, 6: False, KLIMA_KEY: False})
        self.assertTrue(self.rt.registry.dirty)  # so the autosave stores it


class EndpointTests(_WebTestBase):
    def setUp(self):
        super().setUp()
        self.rt.alarm_engine = None
        for node, entry in NODES.items():
            self.rt.registry.nodes[node] = dict(entry)

    def test_the_list_and_the_mark(self):
        with mock.patch.object(proxy, "KLIMA", {}):
            self.assertEqual(_post(self.web.address, PATH, {"target": 5, "allowed": True})[0], 200)
            status, _, body = _get(self.web.address, PATH)
        self.assertEqual(status, 200)
        shown = api_contract.AssistantDevices.model_validate_json(body)
        self.assertEqual({item.target: item.allowed for item in shown.targets}, {5: True, 6: False})

    def test_multi_channel_negotiated_at_0_132_0(self):
        import json
        hdr = {"X-Hestia-Contract-Version": "0.132.0"}
        bad_hdr = {"X-Hestia-Contract-Version": "bogus"}
        self.assertEqual(_get(self.web.address, PATH, headers=bad_hdr)[0], 400)
        self.assertEqual(_post(self.web.address, PATH, {"target": 5, "allowed": True}, headers=bad_hdr)[0], 400)
        # Pre-0.132.0 omits multi_channel on GET and rejects multi_channel on POST.
        self.assertEqual(_post(self.web.address, PATH, {"target": 5, "multi_channel": True})[0], 400)
        _, _, old_body = _get(self.web.address, PATH)
        self.assertTrue(all("multi_channel" not in item for item in json.loads(old_body)["targets"]))
        # At 0.132.0, switch lights and plugs expose multi_channel while air conditioning omits it.
        with mock.patch.object(proxy, "KLIMA", KLIMA):
            status, _, body = _get(self.web.address, PATH, headers=hdr)
            self.assertEqual(status, 200)
            by_target = {item["target"]: item for item in json.loads(body)["targets"]}
            self.assertEqual(by_target[5]["multi_channel"], False)
            self.assertEqual(by_target[6]["multi_channel"], False)
            self.assertNotIn("multi_channel", by_target[KLIMA_KEY])
            self.assertEqual(_post(self.web.address, PATH, {"target": 5, "multi_channel": True}, headers=hdr)[0], 200)
            _, _, body2 = _get(self.web.address, PATH, headers=hdr)
            self.assertTrue({item["target"]: item for item in json.loads(body2)["targets"]}[5]["multi_channel"])
            for bad in ([], {"target": 5}, {"target": 5, "extra": 1}, {"target": 256, "multi_channel": True},
                        {"target": 5, "allowed": 1}, {"target": 5, "multi_channel": "yes"},
                        {"target": KLIMA_KEY, "multi_channel": True},
                        {"target": 5, "channel_mode": "one"}):
                with self.subTest(bad=bad):
                    self.assertEqual(_post(self.web.address, PATH, bad, headers=hdr)[0], 400)

    def test_channel_mode_negotiated_at_0_143_0(self):
        import json
        hdr = {"X-Hestia-Contract-Version": "0.143.0"}
        prev = {"X-Hestia-Contract-Version": "0.132.0"}
        with mock.patch.object(proxy, "KLIMA", KLIMA):
            # 0.132.0 omits channel_mode.
            _, _, prev_body = _get(self.web.address, PATH, headers=prev)
            self.assertTrue(all("channel_mode" not in item for item in json.loads(prev_body)["targets"]))
            # 0.143.0 exposes channel_mode on switch targets only.
            status, _, body = _get(self.web.address, PATH, headers=hdr)
            self.assertEqual(status, 200)
            by_target = {item["target"]: item for item in json.loads(body)["targets"]}
            self.assertEqual(by_target[5]["channel_mode"], "unknown")
            self.assertEqual(by_target[6]["channel_mode"], "unknown")
            self.assertNotIn("channel_mode", by_target[KLIMA_KEY])
            self.assertEqual(_post(self.web.address, PATH, {"target": 5, "channel_mode": "one"}, headers=hdr)[0], 200)
            self.assertEqual(_post(self.web.address, PATH, {"target": 6, "channel_mode": "two"}, headers=hdr)[0], 200)
            _, _, body2 = _get(self.web.address, PATH, headers=hdr)
            by_target2 = {item["target"]: item for item in json.loads(body2)["targets"]}
            self.assertEqual(by_target2[5]["channel_mode"], "one")
            self.assertIs(by_target2[5]["multi_channel"], False)
            self.assertEqual(by_target2[6]["channel_mode"], "two")
            self.assertIs(by_target2[6]["multi_channel"], True)
            for bad in ({"target": 5, "multi_channel": True, "channel_mode": "two"},
                        {"target": 5, "channel_mode": "three"},
                        {"target": KLIMA_KEY, "channel_mode": "one"}):
                with self.subTest(bad=bad):
                    self.assertEqual(_post(self.web.address, PATH, bad, headers=hdr)[0], 400)

    def test_bad_requests(self):
        for body in ({"target": 5}, {"target": "tv", "allowed": True}, {"target": 256, "allowed": True},
                     {"target": 5, "allowed": 1}, {"target": 5, "allowed": True, "extra": 1}, [], {"target": 7, "allowed": True}):
            with self.subTest(body=body):
                self.assertEqual(_post(self.web.address, PATH, body)[0], 400)
                if body != {"target": 7, "allowed": True}:
                    with self.assertRaises(ValueError):
                        api_contract.AssistantDeviceRequest.model_validate(body)
        self.assertEqual(_post(self.web.address, PATH, b"{")[0], 400)
