"""Merge a Dependabot pull request whose CI run is green, if it is a minor or patch update.

``.github/workflows/dependabot-merge.yml`` runs this after CI. Whatever isn't clearly such an update stays open for a
person, and the reason is in the log.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time

DEPENDABOT_ID = 49699333
SONAR = ("sonarqubecloud", "SonarCloud Code Analysis")
# Workflow files aren't here: GitHub doesn't let a workflow's own token merge a change to them.
FILES = {"requirements.txt", "requirements-receipt-parser.txt", "ui/package.json", "ui/package-lock.json"}
_BUMP = re.compile(r"\bbump \S+ from v?(\d+)(?:\.\S+)? to v?(\d+)(?:\.\S+)?(?: in \S+)?$", re.IGNORECASE)
_RANGE = re.compile(r"\bupdate \S+ requirement from (\S+) to (\S+)(?: in \S+)?$", re.IGNORECASE)


def _ceiling(requirement):
    return sorted(part for part in requirement.split(",") if part.startswith("<"))


def is_small(title, message):
    """Whether every update is known to be a minor or patch one.

    Dependabot names the kind for most updates. For the others the title has the versions: the major version, or the
    upper limit of a range, has to stay the same.
    """
    kinds = re.findall(r"^\s*update-type: version-update:semver-(\w+)\s*$", message, re.MULTILINE)
    if any(kind not in ("minor", "patch") for kind in kinds):
        return False
    names = len(re.findall(r"^\s*- dependency-name: ", message, re.MULTILINE))
    if names and len(kinds) == names:
        return True
    if names != 1:
        return False
    if bump := _BUMP.search(title):
        return bump[1] == bump[2]
    if change := _RANGE.search(title):
        return bool(_ceiling(change[1])) and _ceiling(change[1]) == _ceiling(change[2])
    return False


def refusal(pull, commits, files, sha):
    """Why the pull request is left to a person, or ``None``."""
    if pull["user"]["id"] != DEPENDABOT_ID:
        return "it isn't from Dependabot"
    if pull["head"]["sha"] != sha:
        return "it changed after this CI run"
    if len(commits) != 1 or any((commit["author"] or {}).get("id") != DEPENDABOT_ID
                                or not commit["commit"]["verification"]["verified"] for commit in commits):
        return "it doesn't have exactly one signed commit by Dependabot"
    if other := sorted({item["filename"] for item in files} - FILES):
        return f"it changes {', '.join(other)}"
    if not is_small(pull["title"], commits[0]["commit"]["message"]):
        return "it isn't clearly a minor or patch update"
    return None


def sonar_conclusion(check_runs):
    """The result of the quality gate, or ``None`` while there is none."""
    return next((run["conclusion"] for run in check_runs if (run["app"]["slug"], run["name"]) == SONAR), None)


def _gh(*arguments):
    return subprocess.run(["gh", *arguments], check=True, stdout=subprocess.PIPE, text=True).stdout


def _get(path):
    return json.loads(_gh("api", path))


def main(repository, branch, sha, *, attempts=20, pause=15):
    owner = repository.split("/")[0]
    pulls = _get(f"repos/{repository}/pulls?state=open&base=master&head={owner}:{branch}")
    if not pulls:
        print("No open pull request.")
        return 0
    number = pulls[0]["number"]
    base = f"repos/{repository}/pulls/{number}"
    reason = refusal(pulls[0], _get(f"{base}/commits?per_page=100"), _get(f"{base}/files?per_page=100"), sha)
    if reason:
        print(f"#{number} is left to a person: {reason}.")
        return 0
    for attempt in range(attempts):  # The quality gate reports a little after CI.
        if attempt:
            time.sleep(pause)
        conclusion = sonar_conclusion(_get(f"repos/{repository}/commits/{sha}/check-runs?per_page=100")["check_runs"])
        if conclusion:
            break
    if conclusion != "success":
        print(f"#{number} is left to a person: the SonarCloud quality gate is {conclusion or 'missing'}.")
        return 1
    _gh("pr", "merge", str(number), "--repo", repository, "--squash", "--match-head-commit", sha)
    print(f"#{number} is merged.")
    # A merge with the workflow's token starts no other workflow by itself.
    _gh("workflow", "run", "ci.yml", "--repo", repository, "--ref", "master")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
