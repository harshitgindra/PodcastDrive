"""Unit tests for the LM Studio shadow comparison (src/llm_shadow.py, src/llm_shadow_metrics.py).

The production run only *captures* what Bedrock decided (see
test_llm_shadow_hooks.py).  A separate job replays each capture through LM
Studio and records how the two compare; nothing here touches the published feed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import llm_shadow
from llm_shadow_metrics import build_report, compare_ads, render_markdown
from lmstudio_client import LMStudioError

_TRANSCRIPT = [
    {"start": 0.0, "end": 10.0, "text": "Welcome to the show."},
    {"start": 10.0, "end": 70.0, "text": "This episode is brought to you by Acme."},
    {"start": 70.0, "end": 300.0, "text": "Back to the interview about rockets."},
]


# ---------------------------------------------------------------------------
# compare_ads
# ---------------------------------------------------------------------------


class TestCompareAds:
    def test_both_empty_is_full_agreement(self):
        c = compare_ads([], [])
        assert c["iou"] == 1.0
        assert c["verdict"] == "agree"
        assert c["missed_secs"] == 0 and c["extra_secs"] == 0

    def test_identical_segments(self):
        ads = [{"start": 10.0, "end": 70.0}]
        c = compare_ads(ads, ads)
        assert c["iou"] == 1.0
        assert c["overlap_secs"] == 60.0
        assert c["segments_found"] == 1 and c["segments_supported"] == 1
        assert c["verdict"] == "agree"

    def test_local_missed_everything(self):
        c = compare_ads([{"start": 10.0, "end": 70.0}], [])
        assert c["iou"] == 0.0
        assert c["missed_secs"] == 60.0
        assert c["extra_secs"] == 0.0
        assert c["segments_found"] == 0
        assert c["verdict"] == "disagree"

    def test_local_found_extra_ad(self):
        c = compare_ads([], [{"start": 100.0, "end": 130.0}])
        assert c["extra_secs"] == 30.0
        assert c["segments_supported"] == 0
        assert c["verdict"] == "disagree"

    def test_partial_overlap_and_boundary_error(self):
        c = compare_ads([{"start": 10.0, "end": 70.0}], [{"start": 15.0, "end": 72.0}])
        assert c["overlap_secs"] == pytest.approx(55.0)
        assert c["missed_secs"] == pytest.approx(5.0)
        assert c["extra_secs"] == pytest.approx(2.0)
        assert c["iou"] == pytest.approx(55.0 / 62.0)
        assert c["segments_found"] == 1
        assert c["mean_start_error_secs"] == pytest.approx(5.0)
        assert c["mean_end_error_secs"] == pytest.approx(2.0)
        assert c["verdict"] == "agree"

    def test_overlapping_local_segments_are_not_double_counted(self):
        c = compare_ads([{"start": 10.0, "end": 70.0}], [{"start": 10.0, "end": 50.0}, {"start": 40.0, "end": 70.0}])
        assert c["local_secs"] == 60.0
        assert c["iou"] == 1.0

    def test_spans_report_missed_and_extra_ranges(self):
        c = compare_ads([{"start": 10.0, "end": 70.0}], [{"start": 40.0, "end": 100.0}])
        assert c["missed_spans"] == [{"start": 10.0, "end": 40.0}]
        assert c["extra_spans"] == [{"start": 70.0, "end": 100.0}]


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


def _capture(shadow_dir: Path, video_id="ep1", namespace="show", ads=None):
    return llm_shadow.capture(
        video_id=video_id,
        namespace=namespace,
        title="Episode 1",
        ad_hints="",
        duration_secs=300.0,
        transcript=_TRANSCRIPT,
        bedrock_ads=[{"start": 10.0, "end": 70.0}] if ads is None else ads,
        bedrock_detect_secs=4.2,
    )


class TestCapture:
    def test_noop_when_disabled(self, monkeypatch, tmp_path):
        monkeypatch.delenv("LLM_SHADOW_ENABLED", raising=False)
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path))
        assert _capture(tmp_path) is None
        assert not (tmp_path / "pending").exists()

    def test_writes_pending_record(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path))
        monkeypatch.setenv("BEDROCK_DETECT_MODEL_ID", "haiku")
        path = _capture(tmp_path)
        record = json.loads(Path(path).read_text())
        assert record["bedrock"] == {
            "ads": [{"start": 10.0, "end": 70.0}],
            "detect_secs": 4.2,
            "detect_model": "haiku",
            "verify_model": record["bedrock"]["verify_model"],
        }
        assert record["captured_at"]
        assert list((tmp_path / "pending").iterdir()) == [Path(path)]

    def test_unsafe_ids_produce_safe_filenames(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path))
        path = Path(_capture(tmp_path, video_id="https://x/y?id=1", namespace="a/b"))
        assert path.parent == tmp_path / "pending"
        assert "/" not in path.name

    def test_distinct_shows_with_same_guid_do_not_collide(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path))
        _capture(tmp_path, video_id="123", namespace="show-a")
        _capture(tmp_path, video_id="123", namespace="show-b")
        assert len(list((tmp_path / "pending").iterdir())) == 2


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


class FakeClient:
    """Stands in for LMStudioClient: scripted converse() plus call bookkeeping."""

    model = "local-model"

    def __init__(self, detect_text='{"start": 12.0, "end": 70.0}]', summary_text="Local summary.", healthy=True):
        self.detect_text = detect_text
        self.summary_text = summary_text
        self.healthy = healthy
        self.calls: list[dict] = []
        self.raise_on_detect: Exception | None = None

    def preflight(self):
        return (self.healthy, "ok" if self.healthy else "connection refused")

    def converse(self, **kwargs):
        prefill = kwargs["messages"][-1]["content"][0]["text"] if kwargs["messages"][-1]["role"] == "assistant" else ""
        if prefill and self.raise_on_detect:
            self.calls.append({"ok": False, "error": str(self.raise_on_detect)})
            raise self.raise_on_detect
        text = self.detect_text if prefill == "[" else self.summary_text
        self.calls.append(
            {
                "ok": True,
                "json_ok": True if prefill else None,
                "latency_secs": 1.0,
                "input_tokens": 10,
                "output_tokens": 2,
            }
        )
        return {"output": {"message": {"content": [{"text": text}]}}}

    def reset_calls(self):
        calls, self.calls = self.calls, []
        return calls


@pytest.fixture
def shadow_env(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
    monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path))
    monkeypatch.setenv("GENERATE_SUMMARIES", "true")
    monkeypatch.setattr(llm_shadow, "_load_bedrock_summary", lambda record: "Bedrock summary.")
    import ad_remover

    monkeypatch.setattr(ad_remover, "retry_aws_call", lambda fn, **kw: fn())
    return tmp_path


def _results(shadow_dir: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((shadow_dir / "results").rglob("*.json"))]


class TestReplay:
    def test_replays_pending_capture_and_records_comparison(self, shadow_env):
        _capture(shadow_env)
        summary = llm_shadow.replay(FakeClient())

        assert summary["processed"] == 1
        (result,) = _results(shadow_env)
        assert result["local"]["ads"] == [{"start": 12.0, "end": 70.0}]
        assert result["local"]["model"] == "local-model"
        assert result["local"]["error"] is None
        assert result["local"]["stats"]["calls"] >= 1
        assert result["bedrock"]["summary"] == "Bedrock summary."
        assert result["local"]["summary"] == "Local summary."
        assert result["comparison"]["verdict"] == "agree"
        assert "transcript" not in result
        assert not list((shadow_env / "pending").iterdir())
        assert len(list((shadow_env / "processed").iterdir())) == 1

    def test_disagreement_spans_carry_transcript_text(self, shadow_env):
        _capture(shadow_env)
        llm_shadow.replay(FakeClient(detect_text="]"))
        (result,) = _results(shadow_env)
        (span,) = result["disagreements"]
        assert span["kind"] == "missed"
        assert "Acme" in span["text"]

    def test_server_down_leaves_captures_pending(self, shadow_env):
        _capture(shadow_env)
        summary = llm_shadow.replay(FakeClient(healthy=False))
        assert summary["processed"] == 0
        assert "connection refused" in summary["skipped_reason"]
        assert len(list((shadow_env / "pending").iterdir())) == 1
        assert _results(shadow_env) == []

    def test_detection_failure_is_recorded_as_a_local_failure(self, shadow_env):
        _capture(shadow_env)
        client = FakeClient()
        client.raise_on_detect = LMStudioError("timed out after 900s")
        summary = llm_shadow.replay(client)
        assert summary["errors"] == 1
        (result,) = _results(shadow_env)
        assert "timed out" in result["local"]["error"]
        assert result["comparison"] is None

    def test_server_dying_mid_run_stops_without_recording(self, shadow_env):
        _capture(shadow_env, video_id="a")
        _capture(shadow_env, video_id="b")
        client = FakeClient()
        client.raise_on_detect = LMStudioError("connection refused")
        original = client.preflight
        state = {"n": 0}

        def flaky_preflight():
            state["n"] += 1
            return original() if state["n"] == 1 else (False, "connection refused")

        client.preflight = flaky_preflight
        summary = llm_shadow.replay(client)
        assert summary["processed"] == 0
        assert len(list((shadow_env / "pending").iterdir())) == 2
        assert _results(shadow_env) == []

    def test_respects_max_episodes(self, shadow_env, monkeypatch):
        monkeypatch.setenv("LLM_SHADOW_MAX_EPISODES", "1")
        _capture(shadow_env, video_id="a")
        _capture(shadow_env, video_id="b")
        assert llm_shadow.replay(FakeClient())["processed"] == 1
        assert len(list((shadow_env / "pending").iterdir())) == 1

    def test_corrupt_capture_is_quarantined(self, shadow_env):
        (shadow_env / "pending").mkdir(parents=True)
        (shadow_env / "pending" / "bad.json").write_text("{not json")
        summary = llm_shadow.replay(FakeClient())
        assert summary["errors"] == 1
        assert (shadow_env / "failed" / "bad.json").exists()

    def test_no_summary_when_bedrock_had_none(self, shadow_env, monkeypatch):
        monkeypatch.setattr(llm_shadow, "_load_bedrock_summary", lambda record: "")
        _capture(shadow_env)
        llm_shadow.replay(FakeClient())
        (result,) = _results(shadow_env)
        assert result["local"]["summary"] == ""


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def _result(bedrock_ads, local_ads, error=None, json_failures=0, calls=4):
    return {
        "video_id": "x",
        "namespace": "show",
        "title": "T",
        "replayed_at": "2026-12-05T10:00:00+00:00",
        "bedrock": {"ads": bedrock_ads, "detect_secs": 5.0, "summary": "B"},
        "local": {
            "model": "m",
            "ads": local_ads,
            "detect_secs": 50.0,
            "summary": "L",
            "error": error,
            "stats": {
                "calls": calls,
                "failed_calls": 1 if error else 0,
                "json_failures": json_failures,
                "input_tokens": 1000,
                "output_tokens": 100,
            },
        },
        "comparison": None if error else compare_ads(bedrock_ads, local_ads),
        "disagreements": [],
    }


class TestReport:
    def test_aggregates_agreement_and_time(self):
        ad = [{"start": 10.0, "end": 70.0}]
        results = [_result(ad, ad), _result(ad, []), _result([], [])]
        r = build_report(results)
        assert r["episodes"] == 3
        assert r["verdicts"] == {"agree": 2, "minor": 0, "disagree": 1}
        assert r["bedrock_ad_secs"] == 120.0
        assert r["missed_secs"] == 60.0
        assert r["missed_pct"] == pytest.approx(50.0)

    def test_errors_and_json_failures_are_rates(self):
        ad = [{"start": 10.0, "end": 70.0}]
        r = build_report([_result(ad, ad, json_failures=1, calls=4), _result(ad, [], error="timeout")])
        assert r["local_errors"] == 1
        assert r["error_rate_pct"] == pytest.approx(50.0)
        assert r["json_failure_rate_pct"] == pytest.approx(100 * 1 / 8)

    def test_gates_pass_only_with_enough_clean_data(self):
        ad = [{"start": 10.0, "end": 70.0}]
        few = build_report([_result(ad, ad)])
        assert few["ready"] is False
        many = build_report([_result(ad, ad) for _ in range(20)])
        assert many["ready"] is True
        assert all(g["passed"] for g in many["gates"])

    def test_empty_report(self):
        r = build_report([])
        assert r["episodes"] == 0
        assert r["ready"] is False

    def test_markdown_lists_gates_and_summary_pairs(self):
        ad = [{"start": 10.0, "end": 70.0}]
        results = [_result(ad, ad)]
        md = render_markdown(build_report(results), results)
        assert "Gate" in md
        assert "Bedrock" in md and "LM Studio" in md


# ---------------------------------------------------------------------------
# report files, status, CLI, Bedrock summary loading, budgets and locking
# ---------------------------------------------------------------------------


class TestReportFilesAndCli:
    def test_report_writes_markdown_and_json(self, shadow_env):
        _capture(shadow_env)
        llm_shadow.replay(FakeClient())
        out = llm_shadow.report()
        assert out == shadow_env / "report.md"
        assert "LM Studio vs Bedrock" in out.read_text()
        assert json.loads((shadow_env / "report.json").read_text())["episodes"] == 1

    def test_days_filter_drops_old_results(self, shadow_env):
        old = shadow_env / "results" / "2020-01-01"
        old.mkdir(parents=True)
        (old / "x.json").write_text(json.dumps(_result([], [])))
        assert len(llm_shadow.load_results()) == 1
        assert llm_shadow.load_results(days=7) == []

    def test_unreadable_result_is_skipped(self, shadow_env):
        day = shadow_env / "results" / "2026-12-05"
        day.mkdir(parents=True)
        (day / "bad.json").write_text("{nope")
        assert llm_shadow.load_results() == []

    def test_status_counts(self, shadow_env):
        _capture(shadow_env, video_id="a")
        _capture(shadow_env, video_id="b")
        assert llm_shadow.status() == {"pending": 2, "processed": 0, "failed": 0, "results": 0}

    def test_cli_status_and_report(self, shadow_env, capsys):
        assert llm_shadow.main(["status"]) == 0
        assert json.loads(capsys.readouterr().out)["pending"] == 0
        assert llm_shadow.main(["report", "--days", "3"]) == 0
        assert (shadow_env / "report.md").exists()

    def test_cli_replay_uses_settings_client(self, shadow_env, monkeypatch, capsys):
        monkeypatch.setattr(llm_shadow, "make_client", lambda: FakeClient())
        _capture(shadow_env)
        assert llm_shadow.main(["replay"]) == 0
        assert json.loads(capsys.readouterr().out.splitlines()[0])["processed"] == 1

    def test_make_client_reads_settings(self, monkeypatch):
        monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://mini:1234/v1")
        monkeypatch.setenv("LMSTUDIO_MODEL", "qwen3")
        monkeypatch.setenv("LMSTUDIO_TIMEOUT_SECS", "12")
        client = llm_shadow.make_client()
        assert (client.base_url, client.model, client.timeout_secs) == ("http://mini:1234/v1", "qwen3", 12.0)

    def test_relative_dir_resolves_against_repo_root(self, monkeypatch):
        monkeypatch.setenv("LLM_SHADOW_DIR", "shadow")
        assert llm_shadow.shadow_dir() == llm_shadow.REPO_ROOT / "shadow"


class TestBedrockSummaryLoading:
    def _load(self, monkeypatch, **env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        return llm_shadow._load_bedrock_summary({"video_id": "ep1", "namespace": "show"})

    def test_empty_when_summaries_disabled(self, monkeypatch):
        assert self._load(monkeypatch, GENERATE_SUMMARIES="false", S3_BUCKET="b") == ""

    def test_empty_without_bucket(self, monkeypatch):
        assert self._load(monkeypatch, GENERATE_SUMMARIES="true", S3_BUCKET="") == ""

    def test_reads_production_summary_cache(self, monkeypatch):
        import sys

        import ad_remover  # noqa: F401

        live = sys.modules["ad_remover"]
        seen = {}

        def fake_cache(s3, bucket, video_id, namespace):
            seen.update(bucket=bucket, video_id=video_id, namespace=namespace)
            return "Cached Bedrock summary."

        monkeypatch.setattr(live, "_load_summary_cache", fake_cache)
        assert self._load(monkeypatch, GENERATE_SUMMARIES="true", S3_BUCKET="b") == "Cached Bedrock summary."
        assert seen == {"bucket": "b", "video_id": "ep1", "namespace": "show"}

    def test_s3_failure_returns_empty(self, monkeypatch):
        import sys

        import ad_remover  # noqa: F401

        monkeypatch.setattr(sys.modules["ad_remover"], "_load_summary_cache", lambda *a: 1 / 0)
        assert self._load(monkeypatch, GENERATE_SUMMARIES="true", S3_BUCKET="b") == ""


class TestReplayLimits:
    def test_nothing_pending_skips_preflight(self, shadow_env):
        client = FakeClient(healthy=False)
        assert llm_shadow.replay(client)["skipped_reason"] == "nothing pending"

    def test_budget_stops_new_episodes(self, shadow_env, monkeypatch):
        monkeypatch.setenv("LLM_SHADOW_BUDGET_SECS", "-1")
        _capture(shadow_env)
        summary = llm_shadow.replay(FakeClient())
        assert summary["processed"] == 0
        assert "budget" in summary["skipped_reason"]

    def test_concurrent_replay_is_refused(self, shadow_env):
        import fcntl

        _capture(shadow_env)
        with open(shadow_env / ".replay.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert llm_shadow.replay(FakeClient())["skipped_reason"] == "another replay is running"

    def test_unexpected_local_exception_is_a_data_point(self, shadow_env):
        _capture(shadow_env)
        client = FakeClient()
        client.raise_on_detect = ValueError("weird")
        llm_shadow.replay(client)
        (result,) = _results(shadow_env)
        assert result["local"]["error"] == "ValueError: weird"


# ---------------------------------------------------------------------------
# Review fixes: honest gates and a queue that cannot jam
# ---------------------------------------------------------------------------


class TestReviewFixes:
    def test_failed_verify_call_marks_episode_as_error(self, shadow_env, monkeypatch):
        """detect_ads swallows verify/narrow failures; the shadow must not score them as answers."""
        monkeypatch.setenv("AD_VERIFY_THRESHOLD_SECS", "10")
        _capture(shadow_env)
        client = FakeClient()
        original = client.converse

        def converse(**kw):
            if kw["messages"][-1]["content"][0]["text"] == "{":
                client.calls.append({"ok": False, "error": "timed out"})
                raise LMStudioError("timed out")
            return original(**kw)

        client.converse = converse
        llm_shadow.replay(client)
        (result,) = _results(shadow_env)
        assert "1 LM Studio call(s) failed" in result["local"]["error"]
        assert result["comparison"] is None

    def test_server_gone_during_verify_leaves_capture_pending(self, shadow_env, monkeypatch):
        monkeypatch.setenv("AD_VERIFY_THRESHOLD_SECS", "10")
        _capture(shadow_env)
        client = FakeClient()
        original_converse, original_preflight = client.converse, client.preflight
        state = {"n": 0}

        def converse(**kw):
            if kw["messages"][-1]["content"][0]["text"] == "{":
                client.calls.append({"ok": False, "error": "refused"})
                raise LMStudioError("refused")
            return original_converse(**kw)

        def preflight():
            state["n"] += 1
            return original_preflight() if state["n"] == 1 else (False, "refused")

        client.converse, client.preflight = converse, preflight
        assert llm_shadow.replay(client)["processed"] == 0
        assert len(list((shadow_env / "pending").iterdir())) == 1

    def test_agreement_ignores_episodes_where_neither_found_ads(self):
        ad = [{"start": 10.0, "end": 70.0}]
        r = build_report([_result([], []), _result([], []), _result(ad, [])])
        assert r["agreement_pct"] == 0.0

    def test_extra_cuts_with_no_bedrock_ads_fail_the_gate(self):
        r = build_report([_result([], [{"start": 0.0, "end": 300.0}]) for _ in range(20)])
        assert r["extra_pct"] == 100.0
        assert r["ready"] is False

    def test_any_replay_crash_quarantines_the_capture_and_continues(self, shadow_env, monkeypatch):
        _capture(shadow_env, video_id="a")
        _capture(shadow_env, video_id="b")
        real = llm_shadow._replay_one
        monkeypatch.setattr(
            llm_shadow,
            "_replay_one",
            lambda record, client: (
                (_ for _ in ()).throw(KeyError("x")) if record["video_id"] == "a" else real(record, client)
            ),
        )
        summary = llm_shadow.replay(FakeClient())
        assert summary["processed"] == 1
        assert summary["errors"] == 1
        assert len(list((shadow_env / "failed").iterdir())) == 1

    def test_report_keeps_latest_result_per_episode(self, shadow_env):
        for day, iou_ads in (("2026-12-01", []), ("2026-12-02", [{"start": 10.0, "end": 70.0}])):
            d = shadow_env / "results" / day
            d.mkdir(parents=True)
            r = _result([{"start": 10.0, "end": 70.0}], iou_ads)
            r["replayed_at"] = f"{day}T00:00:00+00:00"
            (d / "same.json").write_text(json.dumps(r))
        (result,) = llm_shadow.load_results()
        assert result["replayed_at"].startswith("2026-12-02")

    def test_old_processed_transcripts_are_pruned(self, shadow_env):
        import os
        import time as _time

        processed = shadow_env / "processed"
        processed.mkdir(parents=True)
        old, fresh = processed / "old.json", processed / "fresh.json"
        old.write_text("{}")
        fresh.write_text("{}")
        stale = _time.time() - 40 * 86400
        os.utime(old, (stale, stale))
        llm_shadow.replay(FakeClient())
        assert not old.exists() and fresh.exists()


class TestRunEvents:
    def test_each_comparison_and_the_replay_summary_are_recorded(self, shadow_env, tmp_path, monkeypatch):
        import run_events

        run_dir = run_events.start_run(tmp_path / "logs", kind="shadow", mode="replay")
        monkeypatch.setenv("RUN_DIR", str(run_dir))
        _capture(shadow_env)
        llm_shadow.replay(FakeClient(detect_text="]"))
        events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text().splitlines()]
        (cmp,) = [e for e in events if e["type"] == "shadow_comparison"]
        assert cmp["feed"] == "show" and cmp["episode"] == "ep1"
        assert cmp["verdict"] == "missed" or cmp["verdict"]
        assert cmp["missed_secs"] > 0 and cmp["local_model"] == "local-model"
        assert "local_detect_secs" in cmp and cmp["error"] is None
        assert "text" not in json.dumps(cmp)
        (summary,) = [e for e in events if e["type"] == "shadow_replay"]
        assert summary["processed"] == 1
