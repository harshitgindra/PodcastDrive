"""Tests for scripts/run_log_hooks.sh and its wiring into run.sh.

The hooks run for real against the repo's Python modules (with an empty
RUN_LOGS_BUCKET, i.e. local only), so what is asserted is what lands on disk:
a run folder, its events, and an exit code the hooks never change.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOKS = REPO / "scripts" / "run_log_hooks.sh"
RUN_SH_TEXT = (REPO / "run.sh").read_text(encoding="utf-8")

HELPERS = ("RED='\\033[0;31m'", "section()")
TRAPS_BLOCK = ("# Only a run that actually took the S3 lease", "trap on_terminate INT TERM")
DIST_LOCK_BLOCK = ("# --- Distributed lock (prevents concurrent runs across machines) ---", 'ok "Distributed lock held')


def _block(markers):
    start, end = markers
    begin = RUN_SH_TEXT.index(start)
    stop = RUN_SH_TEXT.index(end, begin)
    return RUN_SH_TEXT[begin : RUN_SH_TEXT.index("\n", stop) + 1]


def _dist_lock_block():
    block = _block(DIST_LOCK_BLOCK)
    tail = RUN_SH_TEXT[RUN_SH_TEXT.index(block) + len(block) :]
    return block + tail[: tail.index("fi\n") + 3]


def _env(log_dir: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RUN_LOGS_", "RUN_DIR", "RUNLOG_"))}
    env.update({"LOG_DIR": str(log_dir), "RUN_LOGS_BUCKET": "", "HOME": str(log_dir.parent)})
    env.update(extra)
    return env


def _script(tmp_path: Path, body: str, *, python: str | None = None, name="hooks.sh") -> Path:
    script = tmp_path / name
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        + f'SCRIPT_DIR="{REPO}"\nVENV_PYTHON="{python or sys.executable}"\n'
        + f'source "{HOOKS}"\n'
        + body,
        encoding="utf-8",
    )
    return script


def _run(script: Path, env: dict, timeout=30):
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=timeout, env=env)


def _runs(log_dir: Path) -> list[Path]:
    return sorted(p.parent for p in log_dir.glob("runs/*/*/*/*/events.jsonl"))


def _events(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]


def _types(run_dir: Path) -> list[str]:
    return [e["type"] for e in _events(run_dir)]


class TestHooks:
    def test_start_creates_and_exports_a_run_folder(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(
            tmp_path, 'runlog_start sync dry_run\necho "DIR=$RUN_DIR"\nbash -c \'echo "CHILD=$RUN_DIR"\'\n'
        )
        result = _run(script, _env(logs))

        assert result.returncode == 0, result.stderr
        (run_dir,) = _runs(logs)
        assert f"DIR={run_dir}" in result.stdout
        assert f"CHILD={run_dir}" in result.stdout, "RUN_DIR must be exported to child processes"
        (start,) = _events(run_dir)
        assert start["type"] == "run_start"
        assert start["kind"] == "sync"
        assert start["mode"] == "dry_run"

    def test_emit_records_typed_fields(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(tmp_path, "runlog_start sync\nrunlog_emit lock action=acquired ttl=1800\n")
        assert _run(script, _env(logs)).returncode == 0
        (run_dir,) = _runs(logs)
        lock = _events(run_dir)[-1]
        assert lock["type"] == "lock"
        assert lock["action"] == "acquired"
        assert lock["ttl"] == 1800

    def test_finish_records_the_end_and_preserves_the_callers_exit_code(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(
            tmp_path,
            "runlog_start sync\ntrap 'rc=$?; runlog_finish failed \"$rc\"' EXIT\nexit 7\n",
        )
        result = _run(script, _env(logs))

        assert result.returncode == 7
        (run_dir,) = _runs(logs)
        end = _events(run_dir)[-1]
        assert (end["type"], end["status"], end["exit_code"]) == ("run_end", "failed", 7)

    def test_finish_runs_once(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(tmp_path, "runlog_start sync\nrunlog_finish success 0\nrunlog_finish failed 1\n")
        assert _run(script, _env(logs)).returncode == 0
        (run_dir,) = _runs(logs)
        assert _types(run_dir).count("run_end") == 1

    def test_empty_bucket_keeps_the_run_local_without_a_marker(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(tmp_path, "runlog_start sync\nrunlog_finish success 0\n")
        result = _run(script, _env(logs))

        assert result.returncode == 0, result.stderr
        (run_dir,) = _runs(logs)
        assert not (run_dir / ".uploaded").exists()

    def test_attach_copies_into_the_run_folder(self, tmp_path):
        logs = tmp_path / "logs"
        src = tmp_path / ".notify_results.json"
        src.write_text("[]")
        script = _script(
            tmp_path, f'runlog_start sync\nrunlog_attach "{src}" notify_results.json\nrunlog_attach "{tmp_path}/nope"\n'
        )
        assert _run(script, _env(logs)).returncode == 0
        (run_dir,) = _runs(logs)
        assert (run_dir / "notify_results.json").read_text() == "[]"

    def test_without_a_python_every_hook_is_a_no_op(self, tmp_path):
        logs = tmp_path / "logs"
        script = _script(
            tmp_path,
            "runlog_start sync\nrunlog_emit lock action=x\nrunlog_attach /etc/hosts\nrunlog_finish success 0\necho DONE\n",
            python=str(tmp_path / "missing-python"),
        )
        result = _run(script, _env(logs))

        assert result.returncode == 0, result.stderr
        assert "DONE" in result.stdout
        assert _runs(logs) == []

    def test_a_hung_push_is_killed_at_the_hard_limit(self, tmp_path):
        """The push has its own budget, but one stuck socket must not hold the run open either."""
        logs = tmp_path / "logs"
        stub = tmp_path / "stub_python"
        stub.write_text(
            textwrap.dedent(f"""\
                #!/bin/bash
                if [ "$2" = run_logs ] && [ "$3" = push ]; then exec sleep 30; fi
                exec "{sys.executable}" "$@"
                """)
        )
        stub.chmod(0o755)
        script = _script(tmp_path, "runlog_start sync\nrunlog_finish success 0\necho DONE\n", python=str(stub))
        began = time.monotonic()
        result = _run(script, _env(logs, RUN_LOGS_PUSH_BUDGET_SECS="1", RUNLOG_PUSH_GRACE_SECS="1"))

        assert time.monotonic() - began < 15
        assert result.returncode == 0
        assert "DONE" in result.stdout
        assert "kept locally" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# run.sh wiring
# ---------------------------------------------------------------------------


def _lock_stub(tmp_path: Path, acquire_exit: int, acquire_output="acquired") -> Path:
    """distributed_lock is stubbed; every other module runs on the real interpreter."""
    stub = tmp_path / "lock_stub_python"
    stub.write_text(
        textwrap.dedent(f"""\
            #!/bin/bash
            if [ "$2" = distributed_lock ]; then
                case "$3" in
                    acquire)   echo "{acquire_output}"; exit {acquire_exit} ;;
                    heartbeat) exec sleep 30 ;;
                    *)         exit 0 ;;
                esac
            fi
            exec "{sys.executable}" "$@"
            """)
    )
    stub.chmod(0o755)
    return stub


def _run_sh_harness(tmp_path: Path, body: str, *, python: str) -> Path:
    script = tmp_path / "run_harness.sh"
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        + _block(HELPERS)
        + f'\nSCRIPT_DIR="{REPO}"\nLOG_DIR="{tmp_path}/logs"\nmkdir -p "$LOG_DIR"\n'
        + f'VENV_PYTHON="{python}"\nDRY_RUN=false\nsource "{HOOKS}"\n'
        + _block(TRAPS_BLOCK)
        + "runlog_start sync\n"
        + body,
        encoding="utf-8",
    )
    return script


class TestRunShWiring:
    def test_run_sh_sources_the_hooks_and_starts_a_run(self):
        assert 'source "${SCRIPT_DIR}/scripts/run_log_hooks.sh"' in RUN_SH_TEXT
        assert "runlog_start sync" in RUN_SH_TEXT

    def test_a_crash_is_recorded_as_failed_with_its_exit_code(self, tmp_path):
        script = _run_sh_harness(tmp_path, "false\n", python=sys.executable)
        result = _run(script, _env(tmp_path / "logs"))

        assert result.returncode == 1
        (run_dir,) = _runs(tmp_path / "logs")
        end = _events(run_dir)[-1]
        assert (end["status"], end["exit_code"]) == ("failed", 1)

    def test_lock_conflict_is_an_event_and_a_status(self, tmp_path):
        stub = _lock_stub(tmp_path, 99, "LOCKED:held by mini")
        script = _run_sh_harness(tmp_path, _dist_lock_block() + "echo REACHED-SYNC\n", python=str(stub))
        result = _run(script, _env(tmp_path / "logs"))

        assert result.returncode == 0
        (run_dir,) = _runs(tmp_path / "logs")
        events = _events(run_dir)
        assert {"type": "lock", "action": "conflict"}.items() <= next(e for e in events if e["type"] == "lock").items()
        assert events[-1]["status"] == "lock_conflict"

    def test_acquire_and_release_are_recorded(self, tmp_path):
        stub = _lock_stub(tmp_path, 0)
        script = _run_sh_harness(tmp_path, _dist_lock_block() + "sleep 1\nRUNLOG_STATUS=success\n", python=str(stub))
        result = _run(script, _env(tmp_path / "logs"))

        assert result.returncode == 0, result.stdout + result.stderr
        (run_dir,) = _runs(tmp_path / "logs")
        actions = [e["action"] for e in _events(run_dir) if e["type"] == "lock"]
        assert actions == ["acquired", "released"]
        assert (run_dir / "lock_renewal.log").exists(), "heartbeat output belongs to the run folder"

    def test_a_lost_lease_is_recorded_as_lease_lost(self, tmp_path):
        stub = _lock_stub(tmp_path, 0)
        body = _dist_lock_block() + ': > "$LEASE_LOST_FLAG"\nkill -TERM $$\nsleep 5\n'
        script = _run_sh_harness(tmp_path, body, python=str(stub))
        result = _run(script, _env(tmp_path / "logs"))

        assert result.returncode != 0
        (run_dir,) = _runs(tmp_path / "logs")
        events = _events(run_dir)
        assert [e["action"] for e in events if e["type"] == "lock"] == ["acquired", "lost"]
        assert events[-1]["status"] == "lease_lost"

    def test_default_log_dir_is_outside_the_repo(self):
        assert 'LOG_DIR="${LOG_DIR:-${HOME}/.podcastdrive/logs}"' in RUN_SH_TEXT
        assert "${SCRIPT_DIR}/logs" not in RUN_SH_TEXT


@pytest.mark.parametrize("script", ["run_mediasync.sh", "shadow.sh"])
def test_other_entry_points_record_runs_outside_the_repo(script):
    text = (REPO / script).read_text(encoding="utf-8")
    assert 'source "${SCRIPT_DIR}/scripts/run_log_hooks.sh"' in text
    assert "runlog_start" in text
    assert "runlog_finish" in text
    assert "${SCRIPT_DIR}/logs" not in text


class TestShadowSh:
    def _project(self, tmp_path: Path, shadow_exit: int) -> Path:
        root = tmp_path / "proj"
        (root / "scripts").mkdir(parents=True)
        (root / ".venv" / "bin").mkdir(parents=True)
        for name in ("shadow.sh", "scripts/run_log_hooks.sh"):
            (root / name).write_text((REPO / name).read_text())
        (root / "src").symlink_to(REPO / "src")
        python = root / ".venv" / "bin" / "python3"
        python.write_text(
            textwrap.dedent(f"""\
                #!/bin/bash
                if [ "$2" = llm_shadow ]; then echo "replayed: $3"; exit {shadow_exit}; fi
                exec "{sys.executable}" "$@"
                """)
        )
        python.chmod(0o755)
        return root

    def test_replay_is_recorded_with_its_output(self, tmp_path):
        root = self._project(tmp_path, shadow_exit=2)
        result = _run_plain(root / "shadow.sh", tmp_path)

        assert result.returncode == 2
        (run_dir,) = _runs(tmp_path / ".podcastdrive" / "logs")
        assert "replayed: replay" in (run_dir / "shadow.log").read_text()
        events = _events(run_dir)
        assert (events[0]["kind"], events[-1]["status"], events[-1]["exit_code"]) == ("shadow", "failed", 2)
        assert not (root / "logs").exists()

    def test_status_is_not_a_recorded_run(self, tmp_path):
        root = self._project(tmp_path, shadow_exit=0)
        result = _run_plain(root / "shadow.sh", tmp_path, "status")

        assert result.returncode == 0
        assert "replayed: " in result.stdout
        assert _runs(tmp_path / ".podcastdrive" / "logs") == []


def _run_plain(script: Path, home: Path, *args: str):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RUN_LOGS_", "RUN_DIR", "LOG_DIR"))}
    env["HOME"] = str(home)
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, timeout=30, env=env)


class TestLogsSh:
    def _project(self, tmp_path: Path) -> Path:
        root = tmp_path / "proj"
        (root / ".venv" / "bin").mkdir(parents=True)
        (root / "logs.sh").write_text((REPO / "logs.sh").read_text())
        (root / "src").symlink_to(REPO / "src")
        (root / ".venv" / "bin" / "python3").symlink_to(sys.executable)
        (root / "config.env").write_text("RUN_LOGS_BUCKET=\nLOG_DIR=~/elsewhere/logs\n")
        return root

    def test_stats_reads_a_folder_as_json(self, tmp_path):
        root = self._project(tmp_path)
        run = tmp_path / "audit" / "host-a" / "2026" / "12" / "23" / "r1"
        run.mkdir(parents=True)
        (run / "events.jsonl").write_text(
            '{"schema":1,"type":"run_start","kind":"sync"}\n{"schema":1,"type":"run_end","status":"success"}\n'
        )
        result = _run_plain(root / "logs.sh", tmp_path, "stats", str(tmp_path / "audit"), "--json")

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["runs"]["by_status"] == {"success": 1}

    def test_push_uses_config_env_log_dir_and_stays_local_without_a_bucket(self, tmp_path):
        root = self._project(tmp_path)
        result = _run_plain(root / "logs.sh", tmp_path, "push")

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["skipped_reason"] == "RUN_LOGS_BUCKET is empty"

    def test_pull_without_a_bucket_says_why(self, tmp_path):
        root = self._project(tmp_path)
        result = _run_plain(root / "logs.sh", tmp_path, "pull", "--since", "1d")

        assert result.returncode != 0
        assert "RUN_LOGS_BUCKET is empty" in result.stderr

    def test_unknown_command_prints_usage(self, tmp_path):
        result = _run_plain(self._project(tmp_path) / "logs.sh", tmp_path, "nope")
        assert result.returncode == 2
        assert "usage" in result.stderr.lower()


def test_a_malformed_budget_cannot_change_the_exit_code(tmp_path):
    logs = tmp_path / "logs"
    script = _script(tmp_path, "runlog_start sync\ntrap 'runlog_finish failed 3' EXIT\nexit 3\n")
    result = _run(script, _env(logs, RUN_LOGS_PUSH_BUDGET_SECS="twenty", RUNLOG_PUSH_GRACE_SECS="x"))
    assert result.returncode == 3, result.stderr
    (run_dir,) = _runs(logs)
    assert _events(run_dir)[-1]["status"] == "failed"
