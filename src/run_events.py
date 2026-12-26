"""Per-run structured events: ``$RUN_DIR/events.jsonl`` plus the run folder that holds it.

A run folder is ``<LOG_DIR>/runs/YYYY/MM/DD/<run_id>/``.  ``run.sh`` creates it with
``python -m run_events start`` and exports ``RUN_DIR`` so every Python process in the
run appends to the same file.  Emitting is best-effort: it never raises and is a no-op
when no run folder exists, so instrumentation can never fail or slow a run.

Stdlib only (plus :mod:`settings`) so the stats tooling and shell hooks stay light.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

SCHEMA_VERSION = 1
EVENTS_FILE = "events.jsonl"
META_FILE = "run_meta.json"

_REPO_ROOT = Path(__file__).resolve().parent.parent
_local = threading.local()
_meta_cache: dict[str, dict[str, Any]] = {}


def host_name() -> str:
    explicit = os.environ.get("RUN_LOGS_HOST", "").strip()
    name = explicit or socket.gethostname().split(".")[0]
    return re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-.") or "unknown-host"


def _repo_git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else None


def git_sha() -> str:
    return os.environ.get("RUN_GIT_SHA", "").strip() or _repo_git_sha() or "unknown"


def start_run(log_dir: str | os.PathLike[str], kind: str, mode: str, now: datetime | None = None) -> Path:
    started = (now or datetime.now(UTC)).astimezone(UTC)
    kind = re.sub(r"[^a-z0-9-]+", "-", kind.lower()).strip("-") or "run"
    day_dir = Path(log_dir).expanduser() / "runs" / started.strftime("%Y/%m/%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    while True:
        run_id = f"{started.strftime('%Y%m%dT%H%M%SZ')}-{kind}-{secrets.token_hex(3)}"
        run_dir = day_dir / run_id
        try:
            run_dir.mkdir()
            break
        except FileExistsError:
            continue
    meta = {
        "run_id": run_id,
        "host": host_name(),
        "git_sha": git_sha(),
        "kind": kind,
        "started_at": started.isoformat(),
    }
    (run_dir / META_FILE).write_text(json.dumps(meta, indent=2) + "\n")
    _write(run_dir, "run_start", {"kind": kind, "mode": mode}, now=started)
    return run_dir


def _meta(run_dir: Path) -> dict[str, Any]:
    key = str(run_dir)
    cached = _meta_cache.get(key)
    if cached is None:
        try:
            cached = json.loads((run_dir / META_FILE).read_text())
        except (OSError, ValueError):
            cached = {"run_id": run_dir.name}
        _meta_cache[key] = cached
    return cached


def _current_run_dir() -> Path | None:
    raw = os.environ.get("RUN_DIR", "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_dir() else None


def _write(run_dir: Path, event_type: str, fields: dict[str, Any], now: datetime | None = None) -> None:
    meta = _meta(run_dir)
    record: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ts": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
        "host": meta.get("host") or host_name(),
        "run_id": meta.get("run_id") or run_dir.name,
        "git_sha": meta.get("git_sha") or "unknown",
        "type": event_type,
    }
    for k, v in redact(fields).items():
        record.setdefault(k, v)
    line = (json.dumps(record, default=str, separators=(",", ":")) + "\n").encode()
    fd = os.open(run_dir / EVENTS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def active() -> bool:
    """True when events are being recorded, so callers can skip work done only to report them."""
    return _current_run_dir() is not None


def emit(event_type: str, **fields: Any) -> None:
    """Append one event to the current run's ``events.jsonl``; never raises."""
    try:
        run_dir = _current_run_dir()
        if run_dir is None:
            return
        merged = {**_scope_tags(), **fields}
        _write(run_dir, event_type, merged)
    except Exception:  # noqa: BLE001 - observability must never break a run
        return


def end_run(run_dir: str | os.PathLike[str], status: str, exit_code: int, now: datetime | None = None) -> None:
    try:
        path = Path(run_dir)
        ended = (now or datetime.now(UTC)).astimezone(UTC)
        duration: float | None = None
        started = _meta(path).get("started_at")
        if started:
            duration = round((ended - datetime.fromisoformat(started)).total_seconds(), 3)
            if duration == int(duration):
                duration = int(duration)
        _write(path, "run_end", {"status": status, "exit_code": exit_code, "duration_secs": duration}, now=ended)
    except Exception:  # noqa: BLE001
        return


# ---------------------------------------------------------------------------
# Context: scope tags and per-call traces (thread-local)
# ---------------------------------------------------------------------------


def _scope_tags() -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for tags in getattr(_local, "scopes", ()):
        merged.update(tags)
    return merged


def carry_scope(fn: Callable[..., T]) -> Callable[..., T]:
    """Wrap *fn* so it runs under the caller's current scope tags in any thread.

    Scopes are thread-local, so work handed to a pool loses tags such as
    ``podcast``; capture them here, at submit time, and re-apply them around
    the call in the worker.
    """
    tags = _scope_tags()

    def _carried(*args: Any, **kwargs: Any) -> T:
        with scope(**tags):
            return fn(*args, **kwargs)

    return _carried


def push_scope(**tags: Any) -> None:
    """Non-nesting form of :func:`scope` for long loop bodies; pair with :func:`pop_scope` in ``finally``."""
    stack = getattr(_local, "scopes", None)
    if stack is None:
        stack = _local.scopes = []
    stack.append(tags)


def pop_scope() -> None:
    stack = getattr(_local, "scopes", None)
    if stack:
        stack.pop()


@contextlib.contextmanager
def scope(**tags: Any) -> Iterator[None]:
    push_scope(**tags)
    try:
        yield
    finally:
        pop_scope()


@contextlib.contextmanager
def trace() -> Iterator[dict[str, Any]]:
    """Collect counters set by deep helpers (e.g. splice attempts) for the caller's event."""
    previous = getattr(_local, "trace", None)
    current: dict[str, Any] = {}
    _local.trace = current
    try:
        yield current
    finally:
        _local.trace = previous


def trace_incr(name: str, by: int = 1) -> None:
    current = getattr(_local, "trace", None)
    if current is not None:
        current[name] = current.get(name, 0) + by


def trace_set(name: str, value: Any) -> None:
    current = getattr(_local, "trace", None)
    if current is not None:
        current[name] = value


# ---------------------------------------------------------------------------
# Bedrock wrapper
# ---------------------------------------------------------------------------


def _is_bedrock(client: Any) -> bool:
    try:
        return client.meta.service_model.service_name == "bedrock-runtime"
    except AttributeError:
        return False


def converse(client: Any, label: str, **kwargs: Any) -> Any:
    """Call ``client.converse(**kwargs)`` and record a ``bedrock_call`` event for real Bedrock clients."""
    if not _is_bedrock(client):
        return client.converse(**kwargs)
    started = time.monotonic()
    try:
        response = client.converse(**kwargs)
    except Exception as exc:
        emit(
            "bedrock_call",
            label=label,
            model=kwargs.get("modelId"),
            ok=False,
            error=f"{type(exc).__name__}: {exc}"[:300],
            wall_secs=round(time.monotonic() - started, 3),
        )
        raise
    usage = response.get("usage") or {} if isinstance(response, dict) else {}
    metrics = response.get("metrics") or {} if isinstance(response, dict) else {}
    fields: dict[str, Any] = {
        "label": label,
        "model": kwargs.get("modelId"),
        "ok": True,
        "wall_secs": round(time.monotonic() - started, 3),
    }
    if "inputTokens" in usage:
        fields["input_tokens"] = usage["inputTokens"]
    if "outputTokens" in usage:
        fields["output_tokens"] = usage["outputTokens"]
    if "latencyMs" in metrics:
        fields["latency_ms"] = metrics["latencyMs"]
    emit("bedrock_call", **fields)
    return response


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_SECRET_KEY = re.compile(r"(token|secret|api_?key|password|passwd|cookie|credential|authorization)", re.I)
_COUNT_KEY = re.compile(r"_tokens$|^tokens$|_token_count$", re.I)

_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\?[^\s\"'<>]*X-Amz-(?:Signature|Credential|Security-Token|Algorithm)[^\s\"'<>]*", re.I),
        "?[redacted]",
    ),
    (
        re.compile(r"^[^\t\n]*\t(?:TRUE|FALSE)\t[^\t\n]*\t(?:TRUE|FALSE)\t\d+\t[^\t\n]+\t[^\n]*$", re.M),
        "[redacted cookie line]",
    ),
    (
        re.compile(
            r"(?i)\b((?:aws_secret_access_key|aws_session_token|aws_access_key_id|[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD))"
            r"\s*[=:]\s*)[\"']?[^\s\"']+"
        ),
        r"\1[redacted]",
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted-aws-key]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"\b(?:ntn|secret)_[A-Za-z0-9]{20,}\b"), "[redacted-token]"),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{35}\b"), "[redacted-bot-token]"),
    (
        re.compile(r"\b((?:__Secure-[0-9A-Z]+PSID[A-Z]*|SAPISID|APISID|SSID|HSID|SID|LOGIN_INFO|SIDCC)=)[^;\s]+"),
        r"\1[redacted]",
    ),
)


def redact_text(text: str) -> str:
    for pattern, replacement in _TEXT_RULES:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: ("[redacted]" if _SECRET_KEY.search(str(k)) and not _COUNT_KEY.search(str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


# ---------------------------------------------------------------------------
# CLI used by the shell runners
# ---------------------------------------------------------------------------


def _coerce(raw: str) -> Any:
    if raw in ("true", "false"):
        return raw == "true"
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_events")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start", help="create a run folder and print its path")
    p_start.add_argument("--log-dir", required=True)
    p_start.add_argument("--kind", required=True)
    p_start.add_argument("--mode", default="")
    p_emit = sub.add_parser("emit", help="append an event to $RUN_DIR/events.jsonl")
    p_emit.add_argument("type")
    p_emit.add_argument("fields", nargs="*", metavar="key=value")
    p_end = sub.add_parser("end", help="record run_end in $RUN_DIR")
    p_end.add_argument("--status", required=True)
    p_end.add_argument("--exit-code", type=int, required=True)
    args = parser.parse_args(argv)

    if args.cmd == "start":
        print(start_run(args.log_dir, kind=args.kind, mode=args.mode))
        return 0
    if args.cmd == "emit":
        fields = {}
        for item in args.fields:
            key, sep, raw = item.partition("=")
            if sep and key:
                fields[key] = _coerce(raw)
        emit(args.type, **fields)
        return 0
    run_dir = _current_run_dir()
    if run_dir is not None:
        end_run(run_dir, status=args.status, exit_code=args.exit_code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
