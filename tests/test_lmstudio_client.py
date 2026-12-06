"""Unit tests for src/lmstudio_client.py.

The client speaks LM Studio's OpenAI-compatible HTTP API but exposes the same
``converse()`` call shape as a boto3 ``bedrock-runtime`` client, so the existing
detection/summary code can run against a local model unchanged.  All HTTP is
mocked at ``urllib.request.urlopen``.
"""

from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from lmstudio_client import LMStudioClient, LMStudioError


def _http_response(payload: dict) -> io.BytesIO:
    body = io.BytesIO(json.dumps(payload).encode("utf-8"))
    body.status = 200  # type: ignore[attr-defined]
    return body


class _FakeUrlopen:
    """Records every request and replies with queued payloads (or raises)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.requests.append({"url": req.full_url, "method": req.get_method(), "body": body, "timeout": timeout})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return _http_response(reply)


def _chat_reply(text: str, prompt_tokens: int = 100, completion_tokens: int = 20) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _detect_call(client: LMStudioClient, prefill: str = "["):
    return client.converse(
        modelId="ignored-bedrock-id",
        system=[{"text": "Output ONLY valid JSON."}],
        messages=[
            {"role": "user", "content": [{"text": "find the ads"}]},
            {"role": "assistant", "content": [{"text": prefill}]},
        ],
        inferenceConfig={"temperature": 0.0, "maxTokens": 512},
    )


class TestRequestTranslation:
    def test_posts_openai_chat_completion_with_configured_model(self):
        fake = _FakeUrlopen(_chat_reply('[{"start": 1, "end": 2}]'))
        client = LMStudioClient("http://mini:1234/v1/", "qwen3-14b", timeout_secs=42)
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        req = fake.requests[0]
        assert req["url"] == "http://mini:1234/v1/chat/completions"
        assert req["method"] == "POST"
        assert req["timeout"] == 42
        assert req["body"]["model"] == "qwen3-14b"
        assert req["body"]["stream"] is False

    def test_system_and_user_messages_are_flattened(self):
        fake = _FakeUrlopen(_chat_reply("[]"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        msgs = fake.requests[0]["body"]["messages"]
        assert msgs[0] == {"role": "system", "content": "Output ONLY valid JSON."}
        assert msgs[1] == {"role": "user", "content": "find the ads"}

    def test_trailing_assistant_prefill_is_not_sent(self):
        """Chat templates treat a trailing assistant turn inconsistently, so it is dropped."""
        fake = _FakeUrlopen(_chat_reply("[]"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        assert [m["role"] for m in fake.requests[0]["body"]["messages"]] == ["system", "user"]

    def test_inference_config_is_mapped(self):
        fake = _FakeUrlopen(_chat_reply("[]"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        body = fake.requests[0]["body"]
        assert body["temperature"] == 0.0
        assert body["max_tokens"] == 512


class TestResponseTranslation:
    def test_returns_bedrock_shaped_response(self):
        fake = _FakeUrlopen(_chat_reply("A summary.", prompt_tokens=7, completion_tokens=3))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = client.converse(modelId="x", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        assert resp["output"]["message"]["content"][0]["text"] == "A summary."
        assert resp["usage"] == {"inputTokens": 7, "outputTokens": 3}

    def test_prefill_echoed_by_model_is_stripped_so_caller_can_prepend_it(self):
        """Callers do ``"[" + text``; a model that already opened the array must not double it."""
        fake = _FakeUrlopen(_chat_reply('[{"start": 1.0, "end": 9.0}]'))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = _detect_call(client)
        text = resp["output"]["message"]["content"][0]["text"]
        assert json.loads("[" + text) == [{"start": 1.0, "end": 9.0}]

    def test_object_prefill_is_stripped_too(self):
        fake = _FakeUrlopen(_chat_reply('{"is_ad": false, "reason": "content"}'))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = _detect_call(client, prefill="{")
        assert json.loads("{" + resp["output"]["message"]["content"][0]["text"]) == {
            "is_ad": False,
            "reason": "content",
        }

    def test_reasoning_block_is_removed(self):
        fake = _FakeUrlopen(_chat_reply('<think>\nlet me look...\n</think>\n\n[{"start": 1, "end": 2}]'))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = _detect_call(client)
        assert json.loads("[" + resp["output"]["message"]["content"][0]["text"]) == [{"start": 1, "end": 2}]

    def test_markdown_fence_is_removed(self):
        fake = _FakeUrlopen(_chat_reply('```json\n[{"start": 1, "end": 2}]\n```'))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = _detect_call(client)
        assert json.loads("[" + resp["output"]["message"]["content"][0]["text"]) == [{"start": 1, "end": 2}]


class TestErrors:
    def test_network_error_becomes_lmstudio_error_not_oserror(self):
        """OSError would be retried 5x by retry_aws_call with a long timeout each time."""
        fake = _FakeUrlopen(urllib.error.URLError("connection refused"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake), pytest.raises(LMStudioError) as info:
            _detect_call(client)
        assert not isinstance(info.value, OSError)

    def test_timeout_becomes_lmstudio_error(self):
        fake = _FakeUrlopen(TimeoutError("timed out"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake), pytest.raises(LMStudioError):
            _detect_call(client)

    def test_malformed_payload_becomes_lmstudio_error(self):
        fake = _FakeUrlopen({"error": "model not loaded"})
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake), pytest.raises(LMStudioError):
            _detect_call(client)


class TestCallStats:
    def test_successful_call_is_recorded(self):
        fake = _FakeUrlopen(_chat_reply('[{"start": 1, "end": 2}]', prompt_tokens=11, completion_tokens=5))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        (call,) = client.calls
        assert call["ok"] is True
        assert call["json_ok"] is True
        assert call["input_tokens"] == 11
        assert call["output_tokens"] == 5
        assert call["latency_secs"] >= 0

    def test_unparseable_json_is_flagged(self):
        fake = _FakeUrlopen(_chat_reply("I could not find any advertisements, sorry."))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        assert client.calls[0]["json_ok"] is False

    def test_plain_text_call_has_no_json_verdict(self):
        fake = _FakeUrlopen(_chat_reply("A summary."))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            client.converse(modelId="x", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        assert client.calls[0]["json_ok"] is None

    def test_failed_call_is_recorded(self):
        fake = _FakeUrlopen(urllib.error.URLError("refused"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake), pytest.raises(LMStudioError):
            _detect_call(client)
        assert client.calls[0]["ok"] is False
        assert "refused" in client.calls[0]["error"]

    def test_reset_calls_returns_and_clears(self):
        fake = _FakeUrlopen(_chat_reply("[]"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        assert len(client.reset_calls()) == 1
        assert client.calls == []


class TestPreflight:
    def test_ok_when_model_is_listed(self):
        fake = _FakeUrlopen({"data": [{"id": "other"}, {"id": "qwen3-14b"}]})
        client = LMStudioClient("http://h:1234/v1", "qwen3-14b")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            ok, detail = client.preflight()
        assert ok is True
        assert fake.requests[0]["url"] == "http://h:1234/v1/models"
        assert fake.requests[0]["method"] == "GET"

    def test_fails_when_model_missing(self):
        fake = _FakeUrlopen({"data": [{"id": "other"}]})
        client = LMStudioClient("http://h:1234/v1", "qwen3-14b")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            ok, detail = client.preflight()
        assert ok is False
        assert "qwen3-14b" in detail

    def test_fails_when_server_down(self):
        fake = _FakeUrlopen(urllib.error.URLError("refused"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            ok, detail = client.preflight()
        assert ok is False
        assert "refused" in detail

    def test_fails_when_no_model_configured(self):
        client = LMStudioClient("http://h:1234/v1", "")
        ok, detail = client.preflight()
        assert ok is False
        assert "LMSTUDIO_MODEL" in detail


class TestReviewFixes:
    def test_preflight_never_raises_on_odd_payload(self):
        fake = _FakeUrlopen(["not", "a", "dict"])
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            ok, detail = client.preflight()
        assert ok is False

    def test_json_check_matches_production_backward_search(self):
        fake = _FakeUrlopen(_chat_reply('Here are the ads:\n[{"start": 1, "end": 2}]'))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            _detect_call(client)
        assert client.calls[0]["json_ok"] is True

    def test_unclosed_reasoning_block_is_not_returned_as_text(self):
        fake = _FakeUrlopen(_chat_reply("<think>\nstill thinking when max_tokens hit"))
        client = LMStudioClient("http://h:1234/v1", "m")
        with patch("lmstudio_client.urllib.request.urlopen", fake):
            resp = client.converse(modelId="x", messages=[{"role": "user", "content": [{"text": "hi"}]}])
        assert resp["output"]["message"]["content"][0]["text"] == ""
