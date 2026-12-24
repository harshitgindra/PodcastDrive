"""Instrumentation hooks: each pipeline stage writes the run event it owns."""

import json
from pathlib import Path

import pytest

import run_events


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_LOGS_HOST", "h")
    monkeypatch.setenv("RUN_GIT_SHA", "s")
    path = run_events.start_run(tmp_path, kind="sync", mode="sync")
    monkeypatch.setenv("RUN_DIR", str(path))
    return path


def events(run_dir: Path, event_type: str) -> list[dict]:
    lines = (run_dir / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["type"] == event_type]


class TestRetry:
    def test_each_retry_is_recorded(self, run_dir):
        from retry import retry_call

        calls = iter([OSError("reset"), OSError("reset"), "ok"])

        def flaky():
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with run_events.scope(podcast="p"):
            assert retry_call(flaky, attempts=3, label="download") == "ok"
        retries = events(run_dir, "retry")
        assert [r["attempt"] for r in retries] == [1, 2]
        assert retries[0]["label"] == "download"
        assert retries[0]["error"] == "OSError: reset"
        assert retries[0]["podcast"] == "p"


def _bedrock_client(*replies):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    client = MagicMock()
    client.meta = SimpleNamespace(service_model=SimpleNamespace(service_name="bedrock-runtime"))
    client.converse.side_effect = [
        {"output": {"message": {"content": [{"text": r}]}}, "usage": {"inputTokens": 100 + i, "outputTokens": 7}}
        for i, r in enumerate(replies)
    ]
    return client


_TRANSCRIPT = [
    {"start": 0.0, "end": 10.0, "text": "Welcome to the show."},
    {"start": 10.0, "end": 110.0, "text": "This episode is brought to you by Acme. Use code SAVE."},
    {"start": 110.0, "end": 300.0, "text": "Back to the interview."},
]


class TestBedrockCalls:
    def test_detect_and_verify_calls_are_recorded(self, run_dir, monkeypatch):
        import sys

        import ad_remover  # noqa: F401

        ar = sys.modules["ad_remover"]
        monkeypatch.setenv("AD_VERIFY_THRESHOLD_SECS", "90")
        monkeypatch.setattr(ar, "retry_aws_call", lambda fn, **kw: fn())
        client = _bedrock_client('{"start": 10.0, "end": 110.0}]', '"is_ad": true, "reason": "sponsor"}')
        ar.detect_ads(_TRANSCRIPT, client=client, detect_model_id="m-detect", verify_model_id="m-verify")
        calls = events(run_dir, "bedrock_call")
        assert [(c["label"], c["model"], c["input_tokens"]) for c in calls] == [
            ("ad_detect", "m-detect", 100),
            ("ad_verify", "m-verify", 101),
        ]

    def test_summary_call_is_recorded(self, run_dir):
        from unittest.mock import patch

        from summary_generator import generate_episode_summary

        client = _bedrock_client("A summary.")
        with patch("summary_generator.retry_aws_call", side_effect=lambda fn, **kw: fn()):
            generate_episode_summary(_TRANSCRIPT, "Ep", model_id="m-sum", client=client)
        (call,) = events(run_dir, "bedrock_call")
        assert call["label"] == "summary" and call["model"] == "m-sum" and call["output_tokens"] == 7


class TestTranscribeCalls:
    def _patch(self, monkeypatch, job):
        import sys
        from unittest.mock import MagicMock

        import ad_remover  # noqa: F401

        ar = sys.modules["ad_remover"]
        tr = sys.modules["ad_remover._transcribe"]
        monkeypatch.setenv("S3_BUCKET", "b")
        monkeypatch.setenv("TRANSCRIBE_CACHE_ENABLED", "false")
        monkeypatch.setattr(ar, "boto3", MagicMock())
        monkeypatch.setattr(ar, "_get_audio_duration", lambda p: 1800.5)
        monkeypatch.setattr(tr, "_run_transcribe_job", job)
        return tr

    def test_full_file_job_records_audio_seconds_and_outcome(self, run_dir, monkeypatch):
        tr = self._patch(monkeypatch, lambda *a, **k: [{"start": 0, "end": 1, "text": "x"}])
        tr.transcribe_audio("/tmp/a.mp3", "ep1")
        (call,) = events(run_dir, "transcribe_call")
        assert call["audio_secs"] == 1800.5
        assert call["ok"] is True and call["segments"] == 1
        assert "wall_secs" in call

    def test_failed_job_is_recorded_and_reraised(self, run_dir, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("Transcribe job pad-x timed out after 60s")

        tr = self._patch(monkeypatch, boom)
        with pytest.raises(RuntimeError):
            tr.transcribe_audio("/tmp/a.mp3", "ep1")
        (call,) = events(run_dir, "transcribe_call")
        assert call["ok"] is False and "timed out" in call["error"]

    def test_window_jobs_record_window_length(self, run_dir, monkeypatch):
        tr = self._patch(monkeypatch, lambda *a, **k: [])
        monkeypatch.setenv("AD_TRANSCRIBE_WINDOWS", "0:300")
        import sys

        monkeypatch.setattr(sys.modules["ad_remover"], "_extract_audio_window", lambda *a: None)
        tr.transcribe_audio("/tmp/a.mp3", "ep1")
        (call,) = events(run_dir, "transcribe_call")
        assert call["audio_secs"] == 300.0 and call["window"] == 0


class TestAdDetectionOutcome:
    @pytest.fixture
    def ar(self, monkeypatch):
        import sys

        import ad_remover  # noqa: F401

        mod = sys.modules["ad_remover"]
        for name, value in {
            "REMOVE_ADS": "true",
            "TRANSCRIBE_CACHE_ENABLED": "false",
            "S3_BUCKET": "",
            "GENERATE_SUMMARIES": "false",
            "AD_SNAP_TO_SILENCE": "false",
            "TRIM_MUSIC_INTRO": "false",
            "TRIM_MUSIC_OUTRO": "false",
            "REMOVE_ADS_DRY_RUN": "false",
            "LLM_SHADOW_ENABLED": "false",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(mod, "transcribe_audio", lambda *a, **k: _TRANSCRIPT)
        return mod

    def test_removed_ads_are_summarised(self, run_dir, ar, monkeypatch, tmp_path):
        def splice(src, segs, out):
            run_events.trace_incr("splice_attempts")

        monkeypatch.setattr(ar, "detect_ads", lambda *a, **k: [{"start": 10.0, "end": 70.0}])
        monkeypatch.setattr(ar, "splice_audio", splice)
        cleaned, ads, _ = ar.remove_ads(str(tmp_path / "a.mp3"), "ep1", str(tmp_path))
        assert cleaned.endswith("ep1_clean.mp3")
        (event,) = events(run_dir, "ad_detection")
        assert event["outcome"] == "removed"
        assert event["source"] == "fresh"
        assert event["segments"] == 1
        assert event["seconds_removed"] == 60.0
        assert event["splice_attempts"] == 1
        assert event["error_code"] is None

    def test_failed_stage_reports_its_error_code(self, run_dir, ar, monkeypatch, tmp_path):
        def boom(*a, **k):
            raise RuntimeError("bedrock down")

        monkeypatch.setattr(ar, "detect_ads", boom)
        ar.remove_ads(str(tmp_path / "a.mp3"), "ep1", str(tmp_path))
        (event,) = events(run_dir, "ad_detection")
        assert event["outcome"] == "failed"
        assert event["error_code"] == "DETECT_FAILED"
        assert event["seconds_removed"] == 0

    def test_no_ads(self, run_dir, ar, monkeypatch, tmp_path):
        monkeypatch.setattr(ar, "detect_ads", lambda *a, **k: [])
        ar.remove_ads(str(tmp_path / "a.mp3"), "ep1", str(tmp_path))
        (event,) = events(run_dir, "ad_detection")
        assert event["outcome"] == "no_ads"


class TestVerifyAndSpliceCounters:
    def test_verify_outcomes_are_counted(self, monkeypatch):
        import sys

        import ad_remover  # noqa: F401

        det = sys.modules["ad_remover._detect"]
        monkeypatch.setattr(sys.modules["ad_remover"], "retry_aws_call", lambda fn, **kw: fn())
        client = _bedrock_client('"is_ad": false, "reason": "content"}')
        with run_events.trace() as t:
            det._verify_ad_segment({"start": 10.0, "end": 110.0}, _TRANSCRIPT, client, "m")
        assert t == {"verify_rejected": 1}


class TestPodcastEpisodeOutcome:
    @pytest.mark.parametrize(
        "result, outcome, code",
        [
            ({"ok": True, "uploaded": True, "ads_removed": True}, "uploaded", None),
            (
                {"ok": True, "uploaded": True, "ad_removal_failed": True, "fail_reason": "SPLICE_FAILED: x"},
                "uploaded",
                "SPLICE_FAILED",
            ),
            (
                {"ok": True, "uploaded": False, "held_for_ffmpeg": True, "fail_reason": "FFMPEG_CRASHED: y"},
                "held",
                "FFMPEG_CRASHED",
            ),
            ({"ok": True, "uploaded": False, "download_validation_failed": True}, "failed", "DOWNLOAD_INVALID"),
            ({"ok": True, "uploaded": False, "repair_failed": True}, "repair_failed", "REPAIR_FAILED"),
            ({"ok": True, "uploaded": False, "splice_failed": True}, "failed", "SPLICE_FAILED"),
            ({"ok": False, "error": TimeoutError("read timed out")}, "failed", "TimeoutError"),
        ],
    )
    def test_outcome_mapping(self, result, outcome, code):
        import podcast_sync

        fields = podcast_sync._episode_outcome(result)
        assert fields["outcome"] == outcome
        assert fields["error_code"] == code

    def test_record_episode_tags_nested_events_and_emits_outcome(self, run_dir):
        import podcast_sync

        def work():
            run_events.emit("probe")
            return {"ok": False, "error": ConnectionResetError("reset by peer")}

        podcast_sync._record_episode("cold-call", "ep9", "megaphone", work)
        (probe,) = events(run_dir, "probe")
        assert (probe["feed"], probe["episode"], probe["cdn"]) == ("cold-call", "ep9", "megaphone")
        (ep,) = events(run_dir, "episode")
        assert ep["source"] == "rss"
        assert ep["outcome"] == "failed" and ep["error_code"] == "ConnectionResetError"
        assert "reset by peer" in ep["error"]
        assert ep["feed"] == "cold-call" and ep["cdn"] == "megaphone"
        assert "duration_secs" in ep


class TestPodcastOutcome:
    def test_successful_source_records_counters_and_tags_nested_events(self, run_dir, monkeypatch):
        import orchestrator

        monkeypatch.setattr(orchestrator, "append_notify_entry", lambda entry: None)

        def pipeline():
            run_events.emit("probe")
            return {"slug": "cold-call", "new_episodes": 2, "failed": 1, "splice_failed": 0, "bot_detected": False}

        orchestrator.run_one(name="Cold Call", identifier_key="slug", pipeline=pipeline)
        (probe,) = events(run_dir, "probe")
        assert probe["podcast"] == "Cold Call"
        (pod,) = events(run_dir, "podcast")
        assert pod["podcast"] == "Cold Call"
        assert pod["ok"] is False
        assert pod["new_episodes"] == 2 and pod["failed"] == 1
        assert "duration_secs" in pod

    def test_crashed_source_records_the_error(self, run_dir, monkeypatch):
        import orchestrator

        monkeypatch.setattr(orchestrator, "append_notify_entry", lambda entry: None)

        def pipeline():
            raise RuntimeError("feed 500")

        orchestrator.run_one(name="X", identifier_key="slug", pipeline=pipeline)
        (pod,) = events(run_dir, "podcast")
        assert pod["ok"] is False and pod["error_code"] == "RuntimeError" and "feed 500" in pod["error"]
