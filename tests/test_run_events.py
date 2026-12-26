"""Tests for run_events: the per-run events.jsonl writer and its redactor."""

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_secrets import (
    AWS_KEY_ID,
    AWS_KEY_ID_ALT,
    AWS_SECRET_KEY,
    AWS_TEMP_KEY_ID,
    NOTION_LEGACY_TOKEN,
    NOTION_TOKEN,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_TOKEN_SECRET,
)

import run_events

ROOT = Path(__file__).resolve().parent.parent


def _events(run_dir: Path) -> list[dict]:
    path = run_dir / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_LOGS_HOST", "test-host")
    monkeypatch.setenv("RUN_GIT_SHA", "abc123")
    path = run_events.start_run(
        tmp_path / "logs", kind="sync", mode="sync", now=datetime(2026, 12, 24, 6, 15, 0, tzinfo=UTC)
    )
    monkeypatch.setenv("RUN_DIR", str(path))
    return path


def test_start_run_creates_a_dated_unique_folder_with_meta(run_dir, tmp_path):
    assert run_dir.parent == tmp_path / "logs" / "runs" / "2026" / "12" / "24"
    assert run_dir.name.startswith("20261224T061500Z-sync-")
    meta = json.loads((run_dir / "run_meta.json").read_text())
    assert meta["run_id"] == run_dir.name
    assert meta["host"] == "test-host"
    assert meta["git_sha"] == "abc123"
    assert meta["kind"] == "sync"
    assert meta["started_at"] == "2026-12-24T06:15:00+00:00"
    (start,) = _events(run_dir)
    assert start["type"] == "run_start"
    assert start["mode"] == "sync"


def test_two_runs_in_the_same_second_get_different_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_LOGS_HOST", "h")
    now = datetime(2026, 12, 24, tzinfo=UTC)
    a = run_events.start_run(tmp_path, kind="sync", mode="sync", now=now)
    b = run_events.start_run(tmp_path, kind="sync", mode="sync", now=now)
    assert a != b


def test_every_event_carries_the_envelope(run_dir):
    run_events.emit("lock", action="acquired")
    event = _events(run_dir)[-1]
    assert event["schema"] == run_events.SCHEMA_VERSION == 1
    assert event["host"] == "test-host"
    assert event["run_id"] == run_dir.name
    assert event["git_sha"] == "abc123"
    assert event["type"] == "lock"
    assert event["action"] == "acquired"
    datetime.fromisoformat(event["ts"])
    assert event["ts"].endswith("+00:00")


def test_git_sha_is_unknown_when_git_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_GIT_SHA", raising=False)
    monkeypatch.setattr(run_events, "_repo_git_sha", lambda: None)
    path = run_events.start_run(tmp_path, kind="sync", mode="sync")
    assert json.loads((path / "run_meta.json").read_text())["git_sha"] == "unknown"


def test_emit_is_a_no_op_without_a_run(tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_DIR", raising=False)
    run_events.emit("lock", action="acquired")
    monkeypatch.setenv("RUN_DIR", str(tmp_path / "missing"))
    run_events.emit("lock", action="acquired")
    assert not (tmp_path / "missing").exists()


def test_emit_never_raises(run_dir, monkeypatch):
    monkeypatch.setattr(run_events.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    run_events.emit("lock", action="acquired")


def test_scope_tags_nested_events_and_is_thread_local(run_dir):
    seen = []

    def other_thread():
        run_events.emit("probe", where="thread")
        seen.append(True)

    with run_events.scope(podcast="cold-call"), run_events.scope(episode="e1", cdn="megaphone"):
        run_events.emit("probe", where="inner")
        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
    run_events.emit("probe", where="outer")
    by_where = {e["where"]: e for e in _events(run_dir) if e["type"] == "probe"}
    assert by_where["inner"]["podcast"] == "cold-call"
    assert by_where["inner"]["episode"] == "e1"
    assert "podcast" not in by_where["thread"]
    assert "podcast" not in by_where["outer"]


def test_end_run_records_status_and_duration(run_dir):
    run_events.end_run(
        run_dir, status="partial_failure", exit_code=1, now=datetime(2026, 12, 24, 6, 20, 30, tzinfo=UTC)
    )
    end = _events(run_dir)[-1]
    assert end["type"] == "run_end"
    assert end["status"] == "partial_failure"
    assert end["exit_code"] == 1
    assert end["duration_secs"] == 330


def test_concurrent_writers_never_interleave_lines(run_dir):
    def writer(n):
        for i in range(200):
            run_events.emit("probe", writer=n, i=i, pad="x" * 500)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([e for e in _events(run_dir) if e["type"] == "probe"]) == 800


@pytest.mark.parametrize(
    "raw, leaked",
    [
        (
            f"https://s3.us-west-2.amazonaws.com/b/t.json?X-Amz-Algorithm=AWS4&X-Amz-Credential={AWS_KEY_ID_ALT}%2F&X-Amz-Signature=deadbeef",
            ["X-Amz-Signature", "deadbeef", AWS_KEY_ID_ALT],
        ),
        (f"key {AWS_KEY_ID} used", [AWS_KEY_ID]),
        (f"temp {AWS_TEMP_KEY_ID}", [AWS_TEMP_KEY_ID]),
        (f"AWS_SECRET_ACCESS_KEY={AWS_SECRET_KEY}", ["wJalrXUtnFEMI"]),
        ("aws_session_token = IQoJb3JpZ2luX2VjEXAMPLE", ["IQoJb3JpZ2luX2VjEXAMPLE"]),
        (f"NOTION_API_KEY={NOTION_TOKEN}", [NOTION_TOKEN]),
        (f"token {NOTION_LEGACY_TOKEN}", [NOTION_LEGACY_TOKEN]),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", ["eyJhbGciOiJIUzI1NiJ9"]),
        ("Cookie: SAPISID=abc123def456; LOGIN_INFO=AFmmF2swRQIh", ["abc123def456", "AFmmF2swRQIh"]),
        (".youtube.com\tTRUE\t/\tTRUE\t1830000000\t__Secure-3PSID\tg.a000kwj", ["g.a000kwj"]),
        (f"bot {TELEGRAM_BOT_TOKEN} sent", [TELEGRAM_TOKEN_SECRET]),
    ],
)
def test_redact_text_removes_secrets(raw, leaked):
    out = run_events.redact_text(raw)
    for secret in leaked:
        assert secret not in out


def test_redact_text_keeps_ordinary_urls_and_text():
    text = "fetched https://www.youtube.com/playlist?list=PL123 and https://feeds.megaphone.fm/x.mp3 in 3.2s"
    assert run_events.redact_text(text) == text


def test_redact_drops_secret_valued_keys_but_keeps_token_counts():
    out = run_events.redact(
        {"input_tokens": 12, "output_tokens": 3, "refresh_token": "abc", "nested": {"api_key": "k", "n": "ok"}}
    )
    assert out == {
        "input_tokens": 12,
        "output_tokens": 3,
        "refresh_token": "[redacted]",
        "nested": {"api_key": "[redacted]", "n": "ok"},
    }


def test_emitted_fields_are_redacted(run_dir):
    run_events.emit("episode", error="GET https://x.s3.amazonaws.com/a?X-Amz-Signature=feedface failed")
    assert "feedface" not in (run_dir / "events.jsonl").read_text()


class _FakeBedrock:
    meta = SimpleNamespace(service_model=SimpleNamespace(service_name="bedrock-runtime"))

    def __init__(self, fail=False):
        self.fail = fail

    def converse(self, **kwargs):
        if self.fail:
            raise RuntimeError("throttled")
        return {"output": {}, "usage": {"inputTokens": 1200, "outputTokens": 80}, "metrics": {"latencyMs": 900}}


def test_converse_records_model_usage_and_latency(run_dir):
    with run_events.scope(podcast="p", episode="e"):
        resp = run_events.converse(_FakeBedrock(), "detect", modelId="us.anthropic.claude-haiku", messages=[])
    assert resp["usage"]["inputTokens"] == 1200
    call = [e for e in _events(run_dir) if e["type"] == "bedrock_call"][-1]
    assert call["label"] == "detect"
    assert call["model"] == "us.anthropic.claude-haiku"
    assert call["input_tokens"] == 1200
    assert call["output_tokens"] == 80
    assert call["latency_ms"] == 900
    assert call["ok"] is True
    assert call["podcast"] == "p"
    assert call["episode"] == "e"
    assert "wall_secs" in call


def test_converse_records_failures_and_reraises(run_dir):
    with pytest.raises(RuntimeError):
        run_events.converse(_FakeBedrock(fail=True), "verify", modelId="m")
    call = [e for e in _events(run_dir) if e["type"] == "bedrock_call"][-1]
    assert call["ok"] is False
    assert "throttled" in call["error"]
    assert "input_tokens" not in call


def test_converse_does_not_record_non_bedrock_clients(run_dir):
    class LocalModel:
        def converse(self, **kwargs):
            return {"usage": {}}

    run_events.converse(LocalModel(), "detect", modelId="m")
    assert not [e for e in _events(run_dir) if e["type"] == "bedrock_call"]


def test_trace_collects_counters_per_thread():
    with run_events.trace() as t:
        run_events.trace_incr("splice_attempts")
        run_events.trace_incr("splice_attempts")
        run_events.trace_set("source", "cache")
    assert t == {"splice_attempts": 2, "source": "cache"}
    run_events.trace_incr("splice_attempts")  # outside a trace: ignored


def _cli(*args, env):
    return subprocess.run(
        [sys.executable, "-m", "run_events", *args],
        capture_output=True,
        text=True,
        env={**env, "PYTHONPATH": str(ROOT / "src")},
        timeout=30,
    )


def test_cli_start_emit_end(tmp_path):
    import os

    env = {**os.environ, "RUN_LOGS_HOST": "cli-host", "RUN_GIT_SHA": "f00"}
    env.pop("RUN_DIR", None)
    started = _cli("start", "--log-dir", str(tmp_path), "--kind", "sync", "--mode", "dry_run", env=env)
    assert started.returncode == 0, started.stderr
    run_dir = Path(started.stdout.strip())
    env["RUN_DIR"] = str(run_dir)
    assert _cli("emit", "cookie_refresh", "result=failed", "attempts=2", "ok=false", env=env).returncode == 0
    assert _cli("end", "--status", "lease_lost", "--exit-code", "1", env=env).returncode == 0
    types = [e["type"] for e in _events(run_dir)]
    assert types == ["run_start", "cookie_refresh", "run_end"]
    cookie = _events(run_dir)[1]
    assert cookie["result"] == "failed" and cookie["attempts"] == 2 and cookie["ok"] is False


def test_run_events_imports_only_the_stdlib_and_settings():
    code = (
        "import sys, run_events; bad = sorted(m for m in sys.modules if m.split('.')[0] in "
        "{'boto3','botocore','yt_dlp','ad_remover','mutagen'}); print(','.join(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src")}, timeout=30
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""


def test_carry_scope_brings_the_callers_tags_into_a_worker_thread(run_dir):
    """RSS episode events showed podcast=null: the pool's threads never saw the orchestrator's scope."""
    from concurrent.futures import ThreadPoolExecutor

    def work(n):
        with run_events.scope(episode=f"e{n}"):
            run_events.emit("probe", where=f"worker{n}")
        return run_events._scope_tags()

    with run_events.scope(podcast="cold-call"), ThreadPoolExecutor(max_workers=2) as pool:
        leftovers = list(pool.map(run_events.carry_scope(work), [1, 2]))
    by_where = {e["where"]: e for e in _events(run_dir) if e["type"] == "probe"}
    assert (by_where["worker1"]["podcast"], by_where["worker1"]["episode"]) == ("cold-call", "e1")
    assert by_where["worker2"]["podcast"] == "cold-call"
    assert leftovers == [{"podcast": "cold-call"}] * 2
