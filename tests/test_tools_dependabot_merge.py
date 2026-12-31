"""Only a green, untouched minor or patch update by Dependabot is merged without a person."""
import contextlib
import copy
import io
import json
import unittest
from unittest.mock import patch

from tools import dependabot_merge

_SHA = "a" * 40
_BOT = {"id": dependabot_merge.DEPENDABOT_ID}
_RANGE = "chore(deps): update sample requirement from <{},>=3.8.2 to >=3.10.3,<{}"


def _message(*kinds):
    return "\n".join(["Bumps.", "", "---", "updated-dependencies:", *(
        "- dependency-name: sample\n  dependency-type: direct:production"
        + (f"\n  update-type: version-update:semver-{kind}" if kind else "") for kind in kinds), "..."])


class SmallUpdateTests(unittest.TestCase):
    def test_the_named_kinds_decide(self):
        for kinds, small in ((("minor", "patch"), True), (("patch", "major"), False), (("major",), False),
                             (("minor", None), False), ((), False)):
            with self.subTest(kinds=kinds):
                self.assertIs(dependabot_merge.is_small("bump the group with 2 updates", _message(*kinds)), small)

    def test_without_a_kind_the_versions_in_the_title_decide(self):
        for title, small in (
                ("chore(deps-dev): bump sample from 11.0.10 to 11.0.31 in /ui", True),
                ("chore(deps-dev): bump sample from 11.0.10 to 12.0.0 in /ui", False),
                ("chore(deps): bump owner/sample from 8 to 9", False),
                (_RANGE.format("4", "4"), True), (_RANGE.format("4", "5"), False),
                ("chore(deps): update sample requirement from >=3.8 to >=4.0", False),
                ("chore(deps): something else", False)):
            with self.subTest(title=title):
                self.assertIs(dependabot_merge.is_small(title, _message(None)), small)


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.pull = {"number": 7, "title": "chore(deps): bump sample from 1.1 to 1.2", "user": dict(_BOT),
                     "head": {"sha": _SHA}}
        self.commits = [{"author": dict(_BOT), "commit": {"message": _message("minor"),
                                                          "verification": {"verified": True}}}]
        self.files = [{"filename": "requirements.txt"}]

    def _refusal(self):
        return dependabot_merge.refusal(self.pull, self.commits, self.files, _SHA)

    def test_a_clean_update_is_accepted(self):
        self.assertIsNone(self._refusal())

    def test_anything_unusual_is_left_to_a_person(self):
        changes = {
            "isn't from Dependabot": lambda: self.pull["user"].update(id=1),
            "changed after": lambda: self.pull["head"].update(sha="b" * 40),
            "exactly one signed commit": lambda: self.commits.append(copy.deepcopy(self.commits[0])),
            "signed commit by": lambda: self.commits[0].update(author=None),
            "one signed": lambda: self.commits[0]["commit"]["verification"].update(verified=False),
            "changes hestia/web.py": lambda: self.files.append({"filename": "hestia/web.py"}),
            "minor or patch": lambda: self.commits[0]["commit"].update(message=_message("major")),
        }
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                self.setUp()
                change()
                self.assertIn(reason, self._refusal())

    def _run(self, conclusions, pulls=None):
        calls, answers = [], iter(conclusions)

        def gh(*arguments):
            calls.append(arguments)
            path = arguments[1]
            if arguments[0] != "api":
                return ""
            if "/check-runs" in path:
                return json.dumps({"check_runs": [{"app": {"slug": "sonarqubecloud"}, "conclusion": next(answers),
                                                   "name": "SonarCloud Code Analysis"}]})
            if "/commits" in path:
                return json.dumps(self.commits)
            if "/files" in path:
                return json.dumps(self.files)
            return json.dumps([self.pull] if pulls is None else pulls)

        with patch.object(dependabot_merge, "_gh", gh), contextlib.redirect_stdout(io.StringIO()) as output:
            code = dependabot_merge.main("owner/repo", "dependabot/pip/sample", _SHA, attempts=2, pause=0)
        return code, output.getvalue(), [call for call in calls if call[0] != "api"]

    def test_it_waits_for_the_quality_gate_then_merges_that_commit_and_starts_ci_on_master(self):
        code, output, actions = self._run([None, "success"])
        self.assertEqual((code, output), (0, "#7 is merged.\n"))
        self.assertEqual(actions, [
            ("pr", "merge", "7", "--repo", "owner/repo", "--squash", "--match-head-commit", _SHA),
            ("workflow", "run", "ci.yml", "--repo", "owner/repo", "--ref", "master")])

    def test_it_doesnt_merge_without_a_green_quality_gate(self):
        for conclusions in (["failure"], [None, None]):
            with self.subTest(conclusions=conclusions):
                code, _, actions = self._run(conclusions)
                self.assertEqual((code, actions), (1, []))

    def test_it_does_nothing_for_a_refused_or_closed_pull_request(self):
        self.assertEqual(self._run([], pulls=[]), (0, "No open pull request.\n", []))
        self.files.append({"filename": ".github/workflows/ci.yml"})
        code, output, actions = self._run([])
        self.assertEqual((code, actions), (0, []))
        self.assertIn("left to a person", output)


if __name__ == "__main__":
    unittest.main()
