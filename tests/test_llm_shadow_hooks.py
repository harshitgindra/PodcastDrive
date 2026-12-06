"""The production-side hooks the LM Studio shadow comparison relies on.

Every hook defaults to the existing Bedrock behaviour; these tests pin both the
new injection points and that the shadow capture can never change what
``remove_ads`` returns.
"""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

from summary_generator import generate_episode_summary

_TRANSCRIPT = [
    {"start": 0.0, "end": 10.0, "text": "Welcome to the show."},
    {"start": 10.0, "end": 110.0, "text": "This episode is brought to you by Acme. Use code SAVE."},
    {"start": 110.0, "end": 300.0, "text": "Back to the interview."},
]


def _ar():
    """The live package: other tests re-import ``ad_remover``, so a module-level import goes stale."""
    import ad_remover  # noqa: F401

    return sys.modules["ad_remover"]


def _reply(text: str) -> dict:
    return {"output": {"message": {"content": [{"text": text}]}}}


class TestDetectAdsClientInjection:
    def test_uses_injected_client_and_models_instead_of_bedrock(self, monkeypatch):
        monkeypatch.setenv("AD_VERIFY_THRESHOLD_SECS", "90")
        client = MagicMock()
        client.converse.side_effect = [
            _reply('{"start": 10.0, "end": 110.0}]'),  # detection, after the "[" prefill
            _reply('"is_ad": true, "reason": "sponsor read"}'),  # verification, after "{"
        ]
        boto3_mock = MagicMock()
        monkeypatch.setattr(_ar(), "boto3", boto3_mock)
        monkeypatch.setattr(_ar(), "retry_aws_call", lambda fn, **kw: fn())

        ads = _ar().detect_ads(
            _TRANSCRIPT, client=client, detect_model_id="local-detect", verify_model_id="local-verify"
        )

        assert ads == [{"start": 10.0, "end": 110.0}]
        boto3_mock.client.assert_not_called()
        models = [c.kwargs["modelId"] for c in client.converse.call_args_list]
        assert models == ["local-detect", "local-verify"]

    def test_default_still_builds_a_bedrock_client(self, monkeypatch):
        bedrock = MagicMock()
        bedrock.converse.return_value = _reply("]")
        boto3_mock = MagicMock()
        boto3_mock.client.return_value = bedrock
        monkeypatch.setattr(_ar(), "boto3", boto3_mock)
        monkeypatch.setattr(_ar(), "retry_aws_call", lambda fn, **kw: fn())
        monkeypatch.setenv("BEDROCK_DETECT_MODEL_ID", "bedrock-detect")

        assert _ar().detect_ads(_TRANSCRIPT) == []
        assert boto3_mock.client.call_args.args[0] == "bedrock-runtime"
        assert bedrock.converse.call_args.kwargs["modelId"] == "bedrock-detect"


class TestSummaryClientInjection:
    def test_uses_injected_client(self):
        client = MagicMock()
        client.converse.return_value = _reply("A local summary.")
        with (
            patch("summary_generator.boto3") as boto3_mock,
            patch("summary_generator.retry_aws_call", side_effect=lambda fn, **kw: fn()),
        ):
            text = generate_episode_summary(_TRANSCRIPT, "Ep 1", model_id="local", client=client)
        assert text == "A local summary."
        boto3_mock.client.assert_not_called()
        assert client.converse.call_args.kwargs["modelId"] == "local"


class TestRemoveAdsShadowCapture:
    def _run(self, monkeypatch, tmp_path, ads, video_id="v1"):
        monkeypatch.delenv("REMOVE_ADS", raising=False)
        monkeypatch.setenv("REMOVE_ADS_DRY_RUN", "true")
        monkeypatch.setenv("AD_SNAP_TO_SILENCE", "false")
        monkeypatch.setattr(_ar(), "transcribe_audio", MagicMock(return_value=_TRANSCRIPT))
        monkeypatch.setattr(_ar(), "detect_ads", MagicMock(return_value=ads))
        return _ar().remove_ads(
            "/ep.mp3",
            video_id,
            str(tmp_path),
            ad_hints="Acme reads",
            episode_title="Ep 1",
            duration_secs=300.0,
            cache_namespace="show",
        )

    def test_disabled_by_default_writes_nothing(self, monkeypatch, tmp_path):
        monkeypatch.delenv("LLM_SHADOW_ENABLED", raising=False)
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path / "shadow"))
        self._run(monkeypatch, tmp_path, [{"start": 10.0, "end": 110.0}])
        assert not (tmp_path / "shadow").exists()

    def test_enabled_captures_bedrock_result_and_transcript(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path / "shadow"))
        result = self._run(monkeypatch, tmp_path, [{"start": 10.0, "end": 110.0}])

        assert result[1] == [{"start": 10.0, "end": 110.0}]
        (pending,) = list((tmp_path / "shadow" / "pending").glob("*.json"))
        record = json.loads(pending.read_text())
        assert record["video_id"] == "v1"
        assert record["namespace"] == "show"
        assert record["title"] == "Ep 1"
        assert record["ad_hints"] == "Acme reads"
        assert record["duration_secs"] == 300.0
        assert record["transcript"] == _TRANSCRIPT
        assert record["bedrock"]["ads"] == [{"start": 10.0, "end": 110.0}]
        assert record["bedrock"]["detect_secs"] >= 0

    def test_empty_bedrock_result_is_captured_too(self, monkeypatch, tmp_path):
        """The ad cache skips empty results, so "Bedrock found no ads" exists only here."""
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path / "shadow"))
        self._run(monkeypatch, tmp_path, [])
        (pending,) = list((tmp_path / "shadow" / "pending").glob("*.json"))
        assert json.loads(pending.read_text())["bedrock"]["ads"] == []

    def test_capture_failure_never_changes_the_result(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path / "shadow"))
        import llm_shadow

        monkeypatch.setattr(llm_shadow, "capture", MagicMock(side_effect=TypeError("bug in shadow code")))
        result = self._run(monkeypatch, tmp_path, [{"start": 10.0, "end": 110.0}])
        assert result == ("/ep.mp3", [{"start": 10.0, "end": 110.0}], "")

    def test_eval_episodes_are_not_captured(self, monkeypatch, tmp_path):
        monkeypatch.setenv("LLM_SHADOW_ENABLED", "true")
        monkeypatch.setenv("LLM_SHADOW_DIR", str(tmp_path / "shadow"))
        self._run(monkeypatch, tmp_path, [{"start": 10.0, "end": 110.0}], video_id="eval-v1")
        assert not (tmp_path / "shadow").exists()
