"""CI shards: together they run the full discovery exactly once, and anything less is reported."""
from collections import Counter
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from coverage import CoverageData

from tools import ci_shards

_SCRIPT = Path(ci_shards.__file__)
_PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test_one(self): pass\n    def test_two(self): pass\n"


class CIShardRunTests(unittest.TestCase):
    def _shards(self, files, count):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "tests").mkdir()
            for name, source in files.items():
                (Path(root) / "tests" / name).write_text(source, encoding="utf-8")
            runs = [subprocess.run([sys.executable, str(_SCRIPT), "run", str(number), str(count), f"{number}.json"],
                                   cwd=root, capture_output=True, text=True, timeout=60).returncode
                    for number in range(1, count + 1)]
            return runs, [json.loads((Path(root) / f"{number}.json").read_text(encoding="utf-8"))
                          for number in range(1, count + 1)]

    def test_shards_split_whole_modules_and_together_run_every_test_once(self):
        exits, records = self._shards({f"test_{name}.py": _PASSING for name in "abc"}, 2)
        self.assertEqual(exits, [0, 0])
        self.assertEqual(ci_shards.problems(records), [])
        self.assertEqual(sorted(len(record["ran"]) for record in records), [2, 4])
        self.assertEqual(records[0]["discovered"],
                         [f"test_{name}.T.test_{test}" for name in "abc" for test in ("one", "two")])

    def test_a_module_that_fails_to_import_fails_its_shard(self):
        exits, records = self._shards({"test_a.py": _PASSING, "test_broken.py": "import no_such_module_synthetic\n"}, 2)
        self.assertEqual(sorted(exits), [0, 1])
        self.assertIn("unittest.loader._FailedTest.test_broken", records[exits.index(1)]["ran"])

    def test_an_empty_shard_fails(self):
        exits, records = self._shards({"test_a.py": _PASSING}, 2)
        self.assertEqual(sorted(exits), [0, 5])
        self.assertEqual(ci_shards.problems(records), [f"shard {exits.index(5) + 1} ran no tests"])


class CIShardCheckTests(unittest.TestCase):
    @staticmethod
    def _record(shard, ran, *, count=2, discovered=("a", "b")):
        return {"shard": shard, "count": count, "discovered": list(discovered), "ran": ran, "seconds": {"m": 1.0}}

    def test_every_gap_between_the_shards_and_the_discovery_is_reported(self):
        one, two = self._record(1, ["a"]), self._record(2, ["b"])
        self.assertEqual(ci_shards.problems([two, one]), [])
        for label, records, expected in (
            ("no reports", [], ["incomplete set of shards: []"]),
            ("lost shard", [one], ["incomplete set of shards: [(1, 2)]", "not run: b"]),
            ("repeated shard", [one, one], ["incomplete set of shards: [(1, 2), (1, 2)]",
                                            "not run: b", "run more than once: a"]),
            ("lost test", [one, self._record(2, ["a"])], ["not run: b", "run more than once: a"]),
            ("repeated test", [one, self._record(2, ["a", "b"])], ["run more than once: a"]),
            ("empty shard", [self._record(1, ["a", "b"]), self._record(2, [])], ["shard 2 ran no tests"]),
            ("other discovery", [one, self._record(2, ["b"], discovered="abc")],
             ["shard 2 discovered a different set of tests"]),
        ):
            with self.subTest(label):
                self.assertEqual(ci_shards.problems(records), expected)

    def test_check_exits_nonzero_only_when_a_test_is_missing(self):
        with tempfile.TemporaryDirectory() as root:
            reports = []
            for record in (self._record(1, ["a"]), self._record(2, ["b"])):
                reports.append(Path(root) / f"{record['shard']}.json")
                reports[-1].write_text(json.dumps(record), encoding="utf-8")
                self._coverage(reports[-1].with_suffix(".coverage"))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                ci_shards.check(reports)
                self.assertIn("2 shards ran all 2 discovered tests exactly once", output.getvalue())
                with self.assertRaises(SystemExit) as exited:
                    ci_shards.check(reports[:1])
        self.assertIn("not run: b", str(exited.exception.code))

    def test_every_shard_needs_readable_branch_coverage(self):
        with tempfile.TemporaryDirectory() as root:
            good, _missing, broken, empty = reports = [Path(root) / f"{n}.json" for n in (1, 2, 3, 4)]
            self._coverage(good.with_suffix(".coverage"))
            broken.with_suffix(".coverage").write_text("not a database" * 100, encoding="utf-8")
            data = CoverageData(basename=str(empty.with_suffix(".coverage")))
            data.add_lines({"synthetic.py": [1]})
            data.write()
            data.close()
            found = ci_shards.coverage_problems(reports)
        self.assertEqual(len(found), 3, found)
        self.assertEqual(found[0], "no branch coverage: 2.coverage")
        self.assertIn("unreadable coverage: 3.coverage", found[1])
        self.assertEqual(found[2], "no branch coverage: 4.coverage")

    @staticmethod
    def _coverage(path):
        data = CoverageData(basename=str(path))
        data.add_arcs({"synthetic.py": [(-1, 1), (1, -1)]})
        data.write()
        data.close()

    def test_assignment_gives_the_slowest_modules_to_different_shards(self):
        shards = ci_shards.assign(Counter(slow=1000, slower=2000, small=10, tiny=1), 2)
        self.assertEqual(shards, {"slower": 1, "slow": 2, "small": 2, "tiny": 2})
