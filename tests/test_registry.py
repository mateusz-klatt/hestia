"""Unit tests for the per-install device registry (hestia.registry)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hestia.registry import Registry, _key


class KeyTests(unittest.TestCase):
    def test_normalises_int_decimal_hex(self):
        self.assertEqual(_key(5), "5")
        self.assertEqual(_key("5"), "5")
        self.assertEqual(_key("0x05"), "5")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "registry.json"

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_load_missing_is_empty(self):
        self.assertEqual(Registry.load(self.path).nodes, {})

    def test_load_corrupt_starts_empty(self):
        for raw, mode in ((b"not json", "proxy"), (b"[]", "proxy"), (b'{"nodes": null}', "proxy"),
                          (b'{"nodes": {"5": {"name": "Synthetic \xff"}}}', "proxy"),       # not UTF-8
                          (b'{"nodes": ["Synthetic"], "mode": "standalone"}', "standalone")):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw), self.assertLogs("hestia.registry", "WARNING") as logs:
                registry = Registry.load(self.path)
                self.assertEqual((registry.nodes, registry.mode), ({}, mode))
                self.assertNotIn("Synthetic", "".join(logs.output))

    def test_the_first_save_keeps_a_copy_of_a_damaged_file(self):
        """What can't be read is left out, so the next save would delete it for good (#769)."""
        for raw in (b"not json", b"[]", b'{"nodes": null}', b'{"nodes": {"5": {"name": "Synthetic \xff"}}}',
                    b'{"nodes": {"5": null}}', b'{"nodes": {"5": {"endpoint_exclude": {"left": true}}}}'):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "registry.json"
                path.write_bytes(raw)
                with self.assertLogs("hestia.registry", "WARNING"):
                    registry = Registry.load(path)
                registry.set_user(7, name="Synthetic lamp")
                with mock.patch("hestia.registry.os.fsync", side_effect=OSError("no space")):
                    self.assertRaises(OSError, registry.save)   # no copy, no save
                self.assertEqual({file.name: file.read_bytes() for file in Path(folder).iterdir()},
                                 {"registry.json": raw})
                registry.save()
                registry.save()
                Registry.load(path).save()   # the file is healthy now, so there is no second copy
                self.assertEqual([file.read_bytes() for file in Path(folder).glob("registry.json.damaged-*")], [raw])
                self.assertEqual(Registry.load(path).nodes["7"]["name"], "Synthetic lamp")

    def test_the_copy_of_a_damaged_file_is_never_overwritten(self):
        self.path.write_bytes(b"not json")
        with self.assertLogs("hestia.registry", "WARNING"):
            both = [Registry.load(self.path), Registry.load(self.path)]
        for registry in both:
            registry.save()
        copies = [copy.read_bytes() for copy in self.dir.glob("registry.json.damaged-*")]
        self.assertEqual((len(copies), copies.count(b"not json")), (2, 1))

    def test_a_damaged_file_that_was_moved_away_does_not_stop_the_save(self):
        self.path.write_bytes(b"not json")
        with self.assertLogs("hestia.registry", "WARNING"):
            registry = Registry.load(self.path)
        self.path.unlink()
        registry.save()
        self.assertEqual(list(self.dir.iterdir()), [self.path])

    def test_an_entry_under_another_form_of_the_number_belongs_to_the_device(self):
        """Otherwise nothing finds the entry, and its marks no longer keep a command away."""
        marked = {"type": "light", "inactive": True, "exclude_from_all": True}
        plain = {"name": "Synthetic lamp", "endpoint_exclude": {"1": False}}
        older = {"name": "Synthetic old", "assistant": True, "inactive": True, "endpoint_exclude": {"2": True}}
        klima = {"assistant": True}
        for first, second in (("7", "07"), ("07", "7")):
            stored = {"05": marked, "0x06": marked, first: plain if first == "7" else older,
                      second: plain if second == "7" else older, "8": marked, " 08": {}, "klima": klima, "lamp": {}}
            self.path.write_text(json.dumps({"nodes": stored}), encoding="utf-8")
            with self.subTest(first=first), self.assertLogs("hestia.registry", "WARNING") as logs:
                nodes = Registry.load(self.path).nodes
                # Of two entries the one under the plain number counts. Only what protects the device comes along.
                self.assertEqual(nodes, {
                    "5": marked, "6": marked, "8": marked, "klima": klima, "lamp": {},
                    "7": {"name": "Synthetic lamp", "inactive": True, "endpoint_exclude": {"1": False, "2": True}}})
                self.assertEqual({record.args for record in logs.records},
                                 {("05", "5"), ("0x06", "6"), ("07", "7"), (" 08", "8")})

    def test_load_leaves_out_damaged_parts_and_keeps_the_rest(self):
        whole = {"name": "Synthetic lamp", "endpoint_names": {"1": "Synthetic left"}, "endpoint_exclude": {"2": True}}
        self.path.write_text(json.dumps({"nodes": {
            "5": None, "6": ["Synthetic"], "7": whole,
            "8": {"type": "light", "endpoint_names": {"left": "Synthetic left", "2": "Synthetic right"}},
            "9": {"type": "plug", "endpoint_names": ["Synthetic"]},
            "10": {"type": "light", "endpoint_names": None, "endpoint_exclude": {"left": False}},
            "11": {"endpoint_names": {"01": "Synthetic old", "1": "Synthetic left", " 2": "Synthetic right"},
                   "endpoint_exclude": {"1": False, "+1": True, "left": True}}}}), encoding="utf-8")
        with self.assertLogs("hestia.registry", "WARNING") as logs:
            nodes = Registry.load(self.path).nodes
        # A device that somebody gave channels is never switched as a whole, also if none of them can be read.
        self.assertEqual(nodes, {
            "7": whole, "8": {"type": "light", "endpoint_names": {"2": "Synthetic right"}, "multi_channel": True},
            "9": {"type": "plug", "endpoint_names": {}, "multi_channel": True},
            "10": {"type": "light", "endpoint_names": {}, "endpoint_exclude": {}, "multi_channel": True},
            "11": {"endpoint_names": {"1": "Synthetic left", "2": "Synthetic right"}, "endpoint_exclude": {"1": True},
                   "multi_channel": True, "exclude_from_all": True}})
        self.assertEqual([record.args for record in logs.records], [
            ("5",), ("6",), ("endpoint_names", "8"), ("endpoint_names", "9"), ("endpoint_exclude", "10"),
            ("endpoint_exclude", "11"), ("11",)])

    def test_roundtrip_with_unicode(self):
        reg = Registry(self.path)
        reg.set_user(5, name="Room C", room="Room D")
        reg.observe(5, "blind", "inferred", power="mains")
        reg.save()
        again = Registry.load(self.path)
        self.assertEqual(again.nodes["5"]["name"], "Room C")
        self.assertEqual(again.nodes["5"]["power"], "mains")

    def test_save_creates_parent_dir(self):
        nested = self.dir / "a" / "b" / "registry.json"
        Registry(nested).save()
        self.assertTrue(nested.exists())

    def test_save_cleans_tmp_on_error(self):
        reg = Registry(self.path)
        reg.observe(5, "blind", "inferred")
        with mock.patch("os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                reg.save()
        self.assertEqual(list(self.dir.glob("*.tmp")), [])   # temp file removed

    def test_observe_new_then_update(self):
        reg = Registry(self.path)
        reg.observe(5, "blind", "inferred")                  # power None branch
        self.assertEqual(reg.nodes["5"]["type"], "blind")
        self.assertNotIn("power", reg.nodes["5"])
        reg.observe(5, "blind", "probable", power="mains")   # existing node + power
        self.assertEqual(reg.nodes["5"]["power"], "mains")
        self.assertEqual(reg.nodes["5"]["confidence"], "probable")

    def test_observe_returns_true_only_on_real_change(self):
        reg = Registry(self.path)
        self.assertTrue(reg.observe(5, "blind", "inferred", power="mains"))   # new node → changed
        self.assertFalse(reg.observe(5, "blind", "inferred", power="mains"))  # identical → no change
        self.assertTrue(reg.observe(5, "blind", "inferred", battery=80))      # battery appeared
        self.assertFalse(reg.observe(5, "blind", "inferred", battery=80))     # same battery

    def test_observe_battery_persists_dirty_on_change(self):
        reg = Registry(self.path)
        reg.observe(12, "thermostat", "inferred", battery=74)
        self.assertEqual(reg.nodes["12"]["battery"], 74)
        self.assertTrue(reg.dirty)
        reg.dirty = False
        reg.observe(12, "thermostat", "inferred", battery=74)   # unchanged → no churn
        self.assertFalse(reg.dirty)
        reg.observe(12, "thermostat", "inferred", battery=70)   # drained → persist
        self.assertTrue(reg.dirty)
        self.assertEqual(reg.nodes["12"]["battery"], 70)

    def test_name_does_not_freeze_type_but_dtype_does(self):
        reg = Registry(self.path)
        reg.set_user(5, name="Room A")                        # name only → NOT type_confirmed
        reg.observe(5, "blind", "inferred")                  # auto-type still applies
        self.assertEqual(reg.nodes["5"]["type"], "blind")
        reg.set_user(5, dtype="cover")                       # confirm the type
        reg.observe(5, "light", "inferred")                  # must NOT overwrite now
        self.assertEqual(reg.nodes["5"]["type"], "cover")
        self.assertEqual(reg.nodes["5"]["confidence"], "confirmed")

    def test_set_user_all_fields(self):
        reg = Registry(self.path)
        reg.set_user(7, name="n", room="r", dtype="light")
        entry = reg.nodes["7"]
        self.assertEqual(
            (entry["name"], entry["room"], entry["type"], entry["confidence"]),
            ("n", "r", "light", "confirmed"),
        )
        self.assertTrue(entry["type_confirmed"])

    def test_set_user_room_only(self):
        reg = Registry(self.path)
        reg.set_user(8, room="Room B")                      # name None, dtype None branches
        entry = reg.nodes["8"]
        self.assertEqual(entry["room"], "Room B")
        self.assertNotIn("name", entry)
        self.assertNotIn("type_confirmed", entry)

    def test_set_user_endpoint_name(self):
        reg = Registry(self.path)
        reg.set_user(7, name="node-name")                    # node-level name first
        reg.set_user(7, ep=2, name="Room E")               # endpoint label → endpoint_names
        entry = reg.nodes["7"]
        self.assertEqual(entry["name"], "node-name")          # node name untouched
        self.assertEqual(entry["endpoint_names"], {"2": "Room E"})

    def test_set_user_endpoint_without_name_noop(self):
        reg = Registry(self.path)
        reg.set_user(7, ep=1)                                # ep but no name → no-op, no ghost entry
        self.assertNotIn("7", reg.nodes)
        self.assertFalse(reg.dirty)

    def test_set_user_all_none_noop(self):
        reg = Registry(self.path)
        reg.set_user(9)                                      # nothing to write → no entry, not dirty
        self.assertNotIn("9", reg.nodes)
        self.assertFalse(reg.dirty)

    def test_set_user_exclude_from_all(self):
        reg = Registry(self.path)
        reg.set_user(5, exclude_from_all=True)               # sole field → still writes (not a no-op)
        self.assertIs(reg.nodes["5"]["exclude_from_all"], True)
        self.assertTrue(reg.dirty)
        reg.set_user(5, exclude_from_all=False)              # False re-includes (an explicit write, not None)
        self.assertIs(reg.nodes["5"]["exclude_from_all"], False)

    def test_set_user_exclude_from_all_with_ep_targets_one_gang(self):
        reg = Registry(self.path)
        reg.set_user(5, ep=2, exclude_from_all=True)         # ep+flag → per-GANG opt-out, no ep label
        self.assertEqual(reg.nodes["5"]["endpoint_exclude"], {"2": True})
        self.assertNotIn("exclude_from_all", reg.nodes["5"])  # node-level flag untouched
        self.assertNotIn("endpoint_names", reg.nodes["5"])
        reg.set_user(5, ep=2, exclude_from_all=False)        # re-include just that gang
        self.assertEqual(reg.nodes["5"]["endpoint_exclude"], {"2": False})

    def test_snapshot_is_a_copy(self):
        reg = Registry(self.path)
        reg.observe(5, "blind", "inferred")
        snap = reg.snapshot()
        snap["nodes"].pop("5")                               # mutate the snapshot
        self.assertIn("5", reg.nodes)                        # registry untouched
        self.assertEqual(snap["schema"], 2)
        self.assertEqual(snap["mode"], "proxy")              # default mode persisted in the snapshot

    def test_dirty_flag_tracking(self):
        reg = Registry(self.path)
        self.assertFalse(reg.dirty)
        reg.observe(5, "blind", "inferred")
        self.assertTrue(reg.dirty)
        reg.save()
        self.assertFalse(reg.dirty)                          # cleared after save
        reg.set_user(5, name="x")
        self.assertTrue(reg.dirty)                           # set_user also dirties

    def test_unknown_does_not_overwrite_real_type(self):
        reg = Registry(self.path)
        reg.observe(5, "blind", "inferred")
        reg.observe(5, "unknown", "unknown")                 # must NOT clobber the real type
        self.assertEqual(reg.nodes["5"]["type"], "blind")

    def test_unknown_sets_when_no_prior(self):
        reg = Registry(self.path)
        reg.observe(5, "unknown", "unknown")                 # nothing better → write it
        self.assertEqual(reg.nodes["5"]["type"], "unknown")

    def test_observe_dirty_only_on_change(self):
        reg = Registry(self.path)
        reg.observe(5, "blind", "inferred")
        reg.save()
        self.assertFalse(reg.dirty)
        reg.observe(5, "blind", "inferred")                  # identical → no dirty
        self.assertFalse(reg.dirty)
        reg.observe(5, "blind", "probable")                  # confidence changed → dirty
        self.assertTrue(reg.dirty)

    def test_record_scene_new_dirties_and_creates_entry(self):
        reg = Registry(self.path)
        self.assertTrue(reg.record_scene(2, 3, "deadbeef"))  # unseen node → entry created
        self.assertEqual(reg.nodes["2"]["scenes"]["3"], "deadbeef")
        self.assertTrue(reg.dirty)

    def test_record_scene_identical_is_noop(self):
        reg = Registry(self.path)
        reg.record_scene(2, 3, "deadbeef")
        reg.save()
        self.assertFalse(reg.dirty)
        self.assertFalse(reg.record_scene(2, 3, "deadbeef"))  # identical → no change, no dirty
        self.assertFalse(reg.dirty)

    def test_record_scene_overwrite(self):
        reg = Registry(self.path)
        reg.record_scene(2, 3, "deadbeef")
        self.assertTrue(reg.record_scene(2, 3, "cafe"))       # different batch → overwrite
        self.assertEqual(reg.nodes["2"]["scenes"]["3"], "cafe")

    def test_record_scene_persists(self):
        reg = Registry(self.path)
        reg.record_scene("0x02", 3, "deadbeef")               # hex node key normalised
        reg.save()
        again = Registry.load(self.path)
        self.assertEqual(again.scene_batch(2, 3), "deadbeef")

    def test_scene_batch_misses(self):
        reg = Registry(self.path)
        self.assertIsNone(reg.scene_batch(2, 3))              # unknown node
        reg.record_scene(2, 3, "deadbeef")
        self.assertIsNone(reg.scene_batch(2, 9))              # known node, unknown scene
        self.assertEqual(reg.scene_batch(2, 3), "deadbeef")


class RegistryModeTests(unittest.TestCase):
    """Phase-3 graduation: the persisted runtime `mode` field + __main__.resolve_mode."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "registry.json"

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_default_mode_proxy(self):
        self.assertEqual(Registry(self.path).mode, "proxy")

    def test_bad_mode_coerced_to_proxy(self):
        self.assertEqual(Registry(self.path, mode="bogus").mode, "proxy")

    def test_set_mode_dirties_and_round_trips(self):
        reg = Registry(self.path)
        reg.set_mode("standalone")
        self.assertEqual(reg.mode, "standalone")
        self.assertTrue(reg.dirty)
        reg.save()
        self.assertEqual(Registry.load(self.path).mode, "standalone")

    def test_set_mode_rejects_unknown(self):
        reg = Registry(self.path)
        with self.assertRaises(ValueError):
            reg.set_mode("nope")

    def test_payload_for_mode_rejects_unknown(self):
        reg = Registry(self.path)
        with self.assertRaises(ValueError):
            reg.payload_for_mode("nope")

    def test_load_schema1_defaults_proxy(self):
        self.path.write_text('{"schema": 1, "nodes": {}}', encoding="utf-8")   # legacy, no mode key
        self.assertEqual(Registry.load(self.path).mode, "proxy")

    def test_load_bad_mode_coerced(self):
        self.path.write_text('{"schema": 2, "mode": "weird", "nodes": {}}', encoding="utf-8")
        self.assertEqual(Registry.load(self.path).mode, "proxy")

    def test_resolve_mode_env_override_lowercased(self):
        from hestia.__main__ import resolve_mode
        self.assertEqual(resolve_mode("Standalone", self.path), "standalone")   # env wins (no registry read)

    def test_resolve_mode_uses_persisted(self):
        from hestia.__main__ import resolve_mode
        Registry(self.path, mode="standalone").save()
        self.assertEqual(resolve_mode(None, self.path), "standalone")

    def test_resolve_mode_default_proxy(self):
        from hestia.__main__ import resolve_mode
        self.assertEqual(resolve_mode(None, self.path), "proxy")               # missing file → proxy


if __name__ == "__main__":
    unittest.main()
