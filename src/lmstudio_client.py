"""A Bedrock-``converse``-shaped client for a local LM Studio server.

LM Studio serves an OpenAI-compatible API (``/v1/chat/completions``).  This
client accepts the same keyword arguments as boto3's ``bedrock-runtime``
``converse()`` and returns the same response shape, so ``detect_ads`` and
``generate_episode_summary`` can run against a local model with no changes to
their prompts or parsing.  That is what makes the shadow comparison fair: the
only variable is the model.

Translation notes:

* **Assistant prefill.**  The ad prompts end with an assistant turn containing
  ``"["`` or ``"{"`` to force JSON, and the caller prepends that character to
  the reply.  OpenAI-style chat templates do not reliably continue a trailing
  assistant turn, so it is dropped from the request; if the model then opens
  the JSON itself, the leading character is stripped so ``prefill + text``
  stays valid.
* **Reasoning models** (Qwen3, DeepSeek-R1, ...) may emit a ``<think>`` block
  first; it is removed, along with a surrounding Markdown code fence.
* **Errors** are raised as :class:`LMStudioError`, a ``RuntimeError`` and
  deliberately *not* an ``OSError``: ``retry_aws_call`` retries ``OSError``
  five times, which against a hung local server means five long timeouts.

Every call is appended to :attr:`LMStudioClient.calls` (latency, tokens,
whether the JSON parsed) so the shadow job can report failure rates that the
production code paths would otherwise swallow.

Standard library only: the Mac mini runs this from the project venv and it
must not add a dependency to the production install.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
# A reasoning model cut off by max_tokens leaves the block unclosed: all of it is reasoning.
_UNCLOSED_THINK_RE = re.compile(r"<think>.*\Z", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```$", re.DOTALL)
_CLOSERS = {"[": "]", "{": "}"}


class LMStudioError(RuntimeError):
    """The local LM Studio server could not answer a request."""


def _flatten(content: list[dict] | str) -> str:
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content)


def _clean(text: str) -> str:
    text = _UNCLOSED_THINK_RE.sub("", _THINK_RE.sub("", text)).strip()
    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    return text


def _json_parses(full_text: str, opener: str) -> bool:
    """Can a JSON value opened by *opener* be extracted from *full_text*?

    Mirrors production's ``_parse_ad_response``: anchor on the last closer and
    walk candidate openers backwards, so prose before the JSON is tolerated
    exactly as the real parser tolerates it.
    """
    closer = _CLOSERS[opener]
    end = full_text.rfind(closer)
    search_end = end
    while end != -1 and search_end >= 0:
        start = full_text.rfind(opener, 0, search_end)
        if start == -1:
            break
        try:
            json.loads(full_text[start : end + 1])
            return True
        except json.JSONDecodeError:
            search_end = start
    return False


class LMStudioClient:
    """Minimal ``converse()``-compatible client for LM Studio's OpenAI API."""

    def __init__(self, base_url: str, model: str, timeout_secs: float = 900.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_secs = timeout_secs
        self.calls: list[dict[str, Any]] = []

    # -- HTTP ---------------------------------------------------------------

    def _request(self, path: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method="POST" if payload is not None else "GET",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout_secs) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300] if hasattr(exc, "read") else ""
            raise LMStudioError(f"HTTP {exc.code} from {path}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LMStudioError(f"{path} unreachable: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LMStudioError(f"{path} returned non-JSON: {exc}") from exc

    # -- Public API ---------------------------------------------------------

    def preflight(self) -> tuple[bool, str]:
        """Check the server is up and serving :attr:`model`.  Never raises."""
        if not self.model:
            return False, "LMSTUDIO_MODEL is not set"
        try:
            listing = self._request("/models", timeout=10)
        except LMStudioError as exc:
            return False, str(exc)
        data = listing.get("data") if isinstance(listing, dict) else None
        ids = [m.get("id") for m in data if isinstance(m, dict)] if isinstance(data, list) else []
        if self.model not in ids:
            return False, f"model {self.model!r} not available on {self.base_url} (have: {', '.join(map(str, ids))})"
        return True, f"{self.model} available on {self.base_url}"

    def converse(
        self,
        *,
        modelId: str | None = None,  # noqa: N803 - mirrors boto3's keyword; ignored, self.model is used
        messages: list[dict],
        system: list[dict] | None = None,
        inferenceConfig: dict | None = None,  # noqa: N803 - mirrors boto3's keyword
        **_ignored: Any,
    ) -> dict:
        """Bedrock ``converse()`` drop-in.  See the module docstring for the translation."""
        msgs = list(messages)
        prefill = ""
        if msgs and msgs[-1].get("role") == "assistant":
            prefill = _flatten(msgs.pop()["content"]).strip()

        oa_messages: list[dict] = []
        if system:
            oa_messages.append({"role": "system", "content": _flatten(system)})
        oa_messages.extend({"role": m["role"], "content": _flatten(m["content"])} for m in msgs)

        payload: dict[str, Any] = {"model": self.model, "messages": oa_messages, "stream": False}
        cfg = inferenceConfig or {}
        if "temperature" in cfg:
            payload["temperature"] = cfg["temperature"]
        if "maxTokens" in cfg:
            payload["max_tokens"] = cfg["maxTokens"]

        record: dict[str, Any] = {"ok": False, "json_ok": None, "latency_secs": 0.0, "error": None}
        started = time.monotonic()
        try:
            data = self._request("/chat/completions", payload)
            try:
                raw = data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError) as exc:
                raise LMStudioError(f"unexpected response shape: {str(data)[:300]}") from exc
        except LMStudioError as exc:
            record.update(latency_secs=round(time.monotonic() - started, 3), error=str(exc))
            self.calls.append(record)
            raise

        text = _clean(raw)
        if prefill and text.startswith(prefill):
            text = text[len(prefill) :]
        usage = data.get("usage") or {}
        record.update(
            ok=True,
            latency_secs=round(time.monotonic() - started, 3),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )
        if prefill in _CLOSERS:
            record["json_ok"] = _json_parses(prefill + text, prefill)
        self.calls.append(record)

        return {
            "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
            "usage": {"inputTokens": record["input_tokens"], "outputTokens": record["output_tokens"]},
        }

    def reset_calls(self) -> list[dict[str, Any]]:
        """Return the recorded calls and start a fresh log."""
        calls, self.calls = self.calls, []
        return calls
