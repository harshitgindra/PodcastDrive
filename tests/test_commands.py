"""The Command Center manifests in .commands/ must keep matching the scripts they run."""

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = sorted((REPO_ROOT / ".commands").glob("*.json"))
MAKE_TARGETS = set(re.findall(r"^([a-z][a-z0-9-]*):", (REPO_ROOT / "Makefile").read_text(), re.M))


def _load(path):
    return json.loads(path.read_text())


def test_manifests_exist():
    ids = {_load(p)["id"] for p in MANIFESTS}
    assert {"sync", "mediasync", "health", "self-heal", "shadow", "tests", "lint"} <= ids


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.stem)
def test_manifest_targets_a_real_entry_point(path):
    run = _load(path)["run"]
    if run[0] == "make":
        assert set(run[1:]) <= MAKE_TARGETS
    else:
        assert run[0] == "bash"
        assert (REPO_ROOT / run[1]).is_file()


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.stem)
def test_every_flag_is_one_the_script_parses(path):
    m = _load(path)
    if m["run"][0] == "make":
        return
    script = (REPO_ROOT / m["run"][1]).read_text()
    flags = [
        *m["run"][2:],
        *m.get("dryRun", {}).get("args", []),
        *(p["flag"] for p in m.get("params", []) if "flag" in p),
    ]
    for flag in flags:
        assert re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", script), f"{m['run'][1]} never mentions {flag}"


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.stem)
def test_commands_that_change_things_ask_first_and_can_dry_run(path):
    m = _load(path)
    if m["id"] in {"sync", "mediasync", "self-heal"}:
        assert m.get("confirm")
        assert m.get("dryRun", {}).get("args") == ["--dry-run"]
