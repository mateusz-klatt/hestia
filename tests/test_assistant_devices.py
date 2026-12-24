"""The devices that an admin allows assistants to control (#597). The mark alone controls nothing."""
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hestia import api_contract, proxy
from hestia.classifier import DeviceType
from hestia.registry import ASSISTANT_TYPES, KLIMA_KEY, Registry, assistant_allowed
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
        self.assertEqual(self.rt.registry.nodes, NODES)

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

    def test_bad_requests(self):
        for body in ({"target": 5}, {"target": "tv", "allowed": True}, {"target": 256, "allowed": True},
                     {"target": 5, "allowed": 1}, {"target": 5, "allowed": True, "extra": 1}, [], {"target": 7, "allowed": True}):
            with self.subTest(body=body):
                self.assertEqual(_post(self.web.address, PATH, body)[0], 400)
                if body != {"target": 7, "allowed": True}:
                    with self.assertRaises(ValueError):
                        api_contract.AssistantDeviceRequest.model_validate(body)
        self.assertEqual(_post(self.web.address, PATH, b"{")[0], 400)
