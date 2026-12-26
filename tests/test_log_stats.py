"""Stats over a pulled run-log folder, computed from events.jsonl alone."""

import json
import subprocess
import sys
from pathlib import Path

import log_stats

ROOT = Path(__file__).resolve().parent.parent


def _ev(type_, **fields):
    return {"schema": 1, "ts": "2026-12-24T06:00:00+00:00", "host": "mini", "git_sha": "abc", "type": type_, **fields}


def _write_run(root: Path, host: str, run_id: str, events: list[dict]) -> None:
    run_dir = root / host / "2026" / "12" / "24" / run_id
    run_dir.mkdir(parents=True)
    lines = [json.dumps({**e, "host": host, "run_id": run_id}) for e in events]
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n")


def _fixture(root: Path) -> None:
    _write_run(
        root,
        "mini",
        "r1",
        [
            _ev("run_start", kind="sync", mode="sync"),
            _ev("lock", action="acquired"),
            _ev("cookie_refresh", result="ok"),
            _ev("episode", podcast="Cold Call", cdn="megaphone", outcome="uploaded", error_code=None),
            _ev("episode", podcast="Cold Call", cdn="megaphone", outcome="failed", error_code="SPLICE_FAILED"),
            _ev("episode", podcast="Tech", cdn="youtube", outcome="failed", error_code="BOT_DETECTED"),
            _ev("episode", podcast="Tech", cdn="youtube", outcome="skipped", error_code="TOO_OLD"),
            _ev("retry", label="download", attempt=1),
            _ev("retry", label="download", attempt=2),
            _ev(
                "bedrock_call",
                label="ad_detect",
                model="m1",
                input_tokens=1000,
                output_tokens=50,
                latency_ms=900,
                ok=True,
            ),
            _ev("bedrock_call", label="ad_verify", model="m1", ok=False, error="throttled"),
            _ev("transcribe_call", audio_secs=1800.0, wall_secs=95.0, ok=True),
            _ev("transcribe_call", ok=True, wall_secs=60.0),
            _ev(
                "ad_detection",
                podcast="Cold Call",
                outcome="removed",
                seconds_removed=120.0,
                segments=2,
                splice_attempts=2,
                verify_confirmed=1,
                verify_rejected=1,
            ),
            _ev("ad_detection", podcast="Cold Call", outcome="failed", error_code="SPLICE_FAILED", seconds_removed=0),
            _ev("podcast", podcast="Cold Call", ok=False, new_episodes=1, failed=1),
            _ev("run_end", status="partial_failure", exit_code=1, duration_secs=300),
        ],
    )
    _write_run(
        root,
        "mbp",
        "r2",
        [
            _ev("run_start", kind="sync", mode="sync"),
            _ev("lock", action="conflict"),
            _ev("run_end", status="lock_conflict", exit_code=99, duration_secs=2),
        ],
    )
    _write_run(root, "mbp", "r3", [_ev("run_start", kind="mediasync"), _ev("mediasync_result", processed=3, failed=1)])
    _write_run(root, "mbp", "r4", [_ev("run_start", kind="shadow"), _ev("shadow_comparison", verdict="agree")])


def test_summary_covers_every_question(tmp_path):
    _fixture(tmp_path)
    s = log_stats.compute(tmp_path)

    assert s["runs"]["total"] == 4
    assert s["runs"]["by_status"] == {"partial_failure": 1, "lock_conflict": 1, "unterminated": 2}
    assert s["runs"]["unterminated"] == ["mbp/r3", "mbp/r4"]
    assert s["runs"]["duration_secs"]["max"] == 300
    assert s["runs"]["by_host"] == {"mbp": 3, "mini": 1}

    cold = s["podcasts"]["Cold Call"]
    assert cold["uploaded"] == 1 and cold["failed"] == 1 and cold["success_rate"] == 0.5
    assert s["podcasts"]["Tech"]["skipped"] == 1

    assert s["cdns"]["megaphone"]["success_rate"] == 0.5
    assert s["cdns"]["youtube"]["success_rate"] == 0.0

    assert s["failure_codes"] == {"SPLICE_FAILED": 1, "BOT_DETECTED": 1}
    assert s["retries"] == {"total": 2, "by_label": {"download": 2}}

    ads = s["ad_removal"]
    assert ads["outcomes"] == {"removed": 1, "failed": 1}
    assert ads["seconds_removed"] == 120.0
    assert ads["splice_attempts"] == 2
    assert ads["verify"] == {"confirmed": 1, "rejected": 1, "unparsed": 0, "errors": 0}

    bedrock = s["cost"]["bedrock"]["m1"]
    assert bedrock["calls"] == 2 and bedrock["failed"] == 1
    assert bedrock["input_tokens"] == 1000 and bedrock["output_tokens"] == 50
    transcribe = s["cost"]["transcribe"]
    assert transcribe["jobs"] == 2 and transcribe["audio_secs"] == 1800.0
    assert transcribe["jobs_without_audio_secs"] == 1

    assert s["locks"] == {"acquired": 1, "conflict": 1}
    assert s["cookie_refresh"] == {"ok": 1}
    assert s["mediasync"] == {"runs": 1, "processed": 3, "failed": 1, "deleted": 0, "skipped": 0}
    assert s["shadow"] == {"agree": 1}


def test_text_report_mentions_the_headline_numbers(tmp_path):
    _fixture(tmp_path)
    text = log_stats.render(log_stats.compute(tmp_path))
    for needle in ("Runs: 4", "megaphone", "SPLICE_FAILED", "Lock conflicts: 1", "unterminated"):
        assert needle in text


def test_cli_json(tmp_path):
    _fixture(tmp_path)
    out = subprocess.run(
        [sys.executable, "-m", "log_stats", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(ROOT / "src")},
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["runs"]["total"] == 4


def test_corrupt_lines_and_future_schemas_are_counted_not_fatal(tmp_path):
    run_dir = tmp_path / "h" / "2026" / "12" / "24" / "r"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text('not json\n{"schema": 99, "type": "run_start"}\n')
    s = log_stats.compute(tmp_path)
    assert s["unreadable_lines"] == 1 and s["unknown_schema_events"] == 1


def test_imports_only_the_standard_library():
    code = (
        "import sys; before = set(sys.modules); import log_stats; "
        "extra = sorted(m.split('.')[0] for m in set(sys.modules) - before); "
        "print(','.join(sorted({m for m in extra if m not in sys.stdlib_module_names and m != 'log_stats'})))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src")}, timeout=30
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""


def test_cli_text_in_process(tmp_path, capsys):
    _fixture(tmp_path)
    assert log_stats.main([str(tmp_path)]) == 0
    assert "Runs: 4" in capsys.readouterr().out


def test_cli_missing_folder_fails_cleanly(tmp_path, capsys):
    assert log_stats.main([str(tmp_path / "nope")]) != 0


def test_blank_and_non_object_lines_are_handled(tmp_path):
    run_dir = tmp_path / "h" / "2026" / "12" / "24" / "r"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text('\n[1, 2]\n{"schema": 1, "type": "run_start", "kind": "sync"}\n')
    assert log_stats.compute(tmp_path)["unreadable_lines"] == 1


def _new_fields_fixture(root: Path) -> None:
    _write_run(
        root,
        "mini",
        "r9",
        [
            _ev("run_start", kind="sync", mode="sync"),
            _ev("episode", podcast="Republic", outcome="skipped", error_code="DUPLICATE_TITLE"),
            _ev("episode", podcast="Republic", outcome="skipped", error_code="DUPLICATE_TITLE"),
            _ev("episode", podcast="Tech", outcome="skipped", error_code="TOO_OLD"),
            _ev("transcribe_call", ok=False, error_code="TOO_LONG_FOR_TRANSCRIBE", audio_secs=30916.0, wall_secs=0.0),
            _ev("transcribe_call", ok=False, error="BadRequest", audio_secs=600.0, wall_secs=5.0),
            _ev("ad_eval", episode="a", result="clean", residuals=0, residual_secs=0.0, removed_secs=90.0),
            _ev("ad_eval", episode="b", result="residual", residuals=2, residual_secs=45.5, removed_secs=30.0),
            _ev("ad_eval", episode="c", result="skipped", error="boom"),
            _ev("run_end", status="ok", exit_code=0, duration_secs=10),
        ],
    )


def test_skipped_codes_are_counted_separately(tmp_path):
    _new_fields_fixture(tmp_path)
    s = log_stats.compute(tmp_path)
    assert s["skip_codes"] == {"DUPLICATE_TITLE": 2, "TOO_OLD": 1}
    assert "DUPLICATE_TITLE" not in s["failure_codes"]


def test_too_long_refusals_are_not_failed_aws_jobs(tmp_path):
    _new_fields_fixture(tmp_path)
    t = log_stats.compute(tmp_path)["cost"]["transcribe"]
    assert t["refused_too_long"] == 1
    assert t["jobs"] == 1 and t["failed"] == 1
    assert t["audio_secs"] == 600.0


def test_ad_eval_summary(tmp_path):
    _new_fields_fixture(tmp_path)
    e = log_stats.compute(tmp_path)["ad_eval"]
    assert e["results"] == {"clean": 1, "residual": 1, "skipped": 1}
    assert e["residuals"] == 2 and e["residual_secs"] == 45.5 and e["removed_secs"] == 120.0


def test_text_report_shows_new_fields(tmp_path):
    _new_fields_fixture(tmp_path)
    text = log_stats.render(log_stats.compute(tmp_path))
    for needle in ("Skip codes: DUPLICATE_TITLE 2", "1 refused as too long", "Ad eval: clean 1"):
        assert needle in text
