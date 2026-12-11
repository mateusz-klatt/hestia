"""Run one CI shard of the backend tests, or check that the shards together ran every test once.

    python -m coverage run -m tools.ci_shards run 2 6 shards/2.json
    python -m tools.ci_shards check shards/*.json      # and the N.coverage beside each N.json

Every shard performs the full stock discovery and keeps its own modules, so a new test file needs no registration.
"""
from collections import Counter
import json
from pathlib import Path
import sys
import time
import unittest

# Balance only, so stale values cost time and nothing else. A module is estimated from its number of tests, except the
# few far slower ones. Each shard report has the measured "seconds" per module.
SECONDS_PER_TEST = 0.25
MODULE_SECONDS = {"test_budget_runtime": 93, "test_calendar_api": 56, "test_budget_analytics_views": 52,
                  "test_budget_receipts": 40}


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _module(test):
    # A module that failed to import becomes a failing test of unittest.loader, which also lands in a shard.
    return type(test).__module__


def assign(sizes, count):
    """Map each module to a shard number: slowest module first, each to the shard with the least work so far."""
    cost = {module: MODULE_SECONDS.get(module, tests * SECONDS_PER_TEST) for module, tests in sizes.items()}
    load = dict.fromkeys(range(1, count + 1), 0.0)
    shards = {}
    for module in sorted(cost, key=lambda name: (-cost[name], name)):
        shards[module] = min(load, key=load.get)
        load[shards[module]] += cost[module]
    return shards


def run(shard, count, report):
    record = {"shard": shard, "count": count, "discovered": [], "ran": [], "seconds": {}}

    class Loader(unittest.TestLoader):
        def discover(self, *args, **kwargs):
            tests = list(_flatten(super().discover(*args, **kwargs)))
            record["discovered"] = sorted(test.id() for test in tests)
            shards = assign(Counter(map(_module, tests)), count)
            return unittest.TestSuite(test for test in tests if shards[_module(test)] == shard)

    class Result(unittest.TextTestResult):
        def startTestRun(self):
            super().startTestRun()
            self._mark = time.perf_counter()

        def startTest(self, test):
            super().startTest(test)
            record["ran"].append(test.id())

        def stopTest(self, test):
            super().stopTest(test)
            now = time.perf_counter()
            module = _module(test)
            record["seconds"][module] = round(record["seconds"].get(module, 0) + now - self._mark, 3)
            self._mark = now

    class Runner(unittest.TextTestRunner):
        resultclass = Result

        def run(self, test):
            result = super().run(test)
            Path(report).write_text(json.dumps(record), encoding="utf-8")
            return result

    # unittest's own program: same warnings, output and exit status as `python -m unittest` (5 for an empty shard).
    unittest.main(module=None, argv=["python -m unittest", "discover", "-s", "tests"],
                  testLoader=Loader(), testRunner=Runner)


def problems(records):
    """Every reason why these shard reports do not add up to one full run."""
    found = []
    count = len(records)
    if not records or sorted((record["shard"], record["count"]) for record in records) != [
            (number, count) for number in range(1, count + 1)]:
        found.append(f"incomplete set of shards: {[(record['shard'], record['count']) for record in records]}")
    found += [f"shard {record['shard']} ran no tests" for record in records if not record["ran"]]
    found += [f"shard {record['shard']} discovered a different set of tests"
              for record in records if record["discovered"] != records[0]["discovered"]]
    ran = Counter(test for record in records for test in record["ran"])
    discovered = Counter(test for record in records[:1] for test in record["discovered"])
    found += [f"not run: {test}" for test in discovered - ran]
    found += [f"run more than once: {test}" for test in ran - discovered]
    return found


def coverage_problems(reports):
    """Reports without a readable branch-coverage file: combining the rest could hide a file that only it measured."""
    from coverage import CoverageData, CoverageException

    found = []
    for report in reports:
        path = Path(report).with_suffix(".coverage")
        data = CoverageData(basename=str(path))
        try:
            if path.is_file():
                data.read()
            if not data.has_arcs() or not data.measured_files():
                found.append(f"no branch coverage: {path.name}")
        except CoverageException as error:
            found.append(f"unreadable coverage: {path.name}: {error}")
        finally:
            data.close()
    return found


def check(reports):
    records = [json.loads(Path(report).read_text(encoding="utf-8")) for report in reports]
    for record in sorted(records, key=lambda record: record["shard"]):
        print(f"shard {record['shard']}/{record['count']}: {len(record['ran'])} tests,"
              f" {sum(record['seconds'].values()):.0f} s")
    found = problems(records) + coverage_problems(reports)
    if found:
        sys.exit("\n".join(found[:50]))
    print(f"{len(records)} shards ran all {len(records[0]['discovered'])} discovered tests exactly once")


if __name__ == "__main__":
    if sys.argv[1] == "run":
        run(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    else:
        check(sys.argv[2:])
