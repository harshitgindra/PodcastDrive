"""Ship local run folders to S3 and fetch them back for audit.

Layout: ``s3://<RUN_LOGS_BUCKET>/<RUN_LOGS_ROOT>/<RUN_LOGS_SERVICE>/<host>/YYYY/MM/DD/<run-id>/<file>``,
mirroring ``<LOG_DIR>/runs/YYYY/MM/DD/<run-id>/`` locally.  Pushing is best-effort: it never
raises, stays inside a time budget, and a run that did not upload keeps no ``.uploaded``
marker so the next push retries it.  Only text logs are uploaded, after redaction.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import shutil
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import run_events
import settings

logger = logging.getLogger("run_logs")

UPLOADED_MARKER = ".uploaded"
MANIFEST = "manifest.json"
ABANDONED_AFTER_SECS = 6 * 3600
ALLOWED_SUFFIXES = frozenset({".log", ".json", ".jsonl", ".md", ".txt"})
_SENSITIVE_NAME = re.compile(r"cookie|credential|secret|token|\.env$|^config\.", re.I)
_MEDIA_MAGIC = (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"OggS", b"fLaC", b"RIFF", b"\x1a\x45\xdf\xa3")
_CONTENT_TYPES = {".json": "application/json", ".jsonl": "application/x-ndjson"}
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def default_audit_dir() -> Path:
    return Path("~/.podcastdrive/audit").expanduser()


def store_from_settings():
    """Return ``(store, None)`` or ``(None, reason)`` when run logs stay local."""
    bucket = settings.get("RUN_LOGS_BUCKET").strip()
    if not bucket:
        return None, "RUN_LOGS_BUCKET is empty"
    try:
        from common.s3_log_store import LogStore

        return (
            LogStore(
                bucket,
                settings.get("RUN_LOGS_ROOT").strip(),
                settings.get("RUN_LOGS_SERVICE").strip(),
                profile=settings.get("RUN_LOGS_PROFILE").strip(),
                region=settings.get("RUN_LOGS_REGION").strip(),
            ),
            None,
        )
    except Exception as exc:  # noqa: BLE001 - a bad setting must not fail the run
        return None, f"run-log store unavailable: {exc}"


# ---------------------------------------------------------------------------
# Local run folders
# ---------------------------------------------------------------------------


def run_folders(log_dir: str | Path) -> list[Path]:
    root = Path(log_dir).expanduser() / "runs"
    return sorted(p for p in root.glob("*/*/*/*") if p.is_dir())


def _is_finished(run_dir: Path) -> bool:
    path = run_dir / run_events.EVENTS_FILE
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            tail = fh.read()
    except OSError:
        return False
    return b'"type":"run_end"' in tail


def _last_activity(run_dir: Path) -> float:
    return max((p.stat().st_mtime for p in run_dir.iterdir() if p.is_file()), default=run_dir.stat().st_mtime)


def _ready(run_dir: Path, now: float) -> bool:
    if (run_dir / UPLOADED_MARKER).exists():
        return False
    return _is_finished(run_dir) or now - _last_activity(run_dir) > ABANDONED_AFTER_SECS


def _host_of(run_dir: Path) -> str:
    try:
        host = json.loads((run_dir / run_events.META_FILE).read_text()).get("host") or ""
    except (OSError, ValueError):
        host = ""
    return host if _SAFE_SEGMENT.match(host) else run_events.host_name()


# ---------------------------------------------------------------------------
# What may leave the machine
# ---------------------------------------------------------------------------


def _skip_reason(path: Path, max_bytes: int) -> str | None:
    if path.is_dir():
        return "directory"
    if path.suffix.lower() not in ALLOWED_SUFFIXES:
        return "not an allowed log type"
    if _SENSITIVE_NAME.search(path.name):
        return "sensitive file name"
    if path.stat().st_size > max_bytes:
        return f"larger than {max_bytes} bytes"
    return None


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data or data.startswith(_MEDIA_MAGIC) or data[4:8] == b"ftyp"


def _sanitise(name: str, data: bytes) -> bytes:
    text = data.decode("utf-8", errors="replace")
    if name.endswith(".json"):
        try:
            return (json.dumps(run_events.redact(json.loads(text)), indent=2) + "\n").encode()
        except ValueError:
            pass
    if name.endswith(".jsonl"):
        lines = []
        for line in text.splitlines():
            try:
                lines.append(json.dumps(run_events.redact(json.loads(line)), separators=(",", ":")))
            except ValueError:
                lines.append(run_events.redact_text(line))
        return ("\n".join(lines) + "\n").encode() if lines else b""
    return run_events.redact_text(text).encode()


def _push_one(store, run_dir: Path, max_bytes: int) -> int:
    year, month, day = run_dir.parts[-4:-1]
    host = _host_of(run_dir)
    files: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for path in sorted(run_dir.iterdir()):
        if path.name.startswith(".") or path.name == MANIFEST:
            continue
        reason = _skip_reason(path, max_bytes)
        data = b""
        if reason is None:
            data = path.read_bytes()
            if _is_binary(data):
                reason = "binary content"
        if reason is not None:
            skipped.append({"name": path.name, "reason": reason})
            continue
        clean = _sanitise(path.name, data)
        store.put_bytes(
            store.key(host, year, month, day, run_dir.name, path.name),
            clean,
            _CONTENT_TYPES.get(path.suffix.lower(), "text/plain; charset=utf-8"),
        )
        files.append(
            {
                "name": path.name,
                "bytes": len(clean),
                "sha256": hashlib.sha256(clean).hexdigest(),
                "redacted": clean != data,
            }
        )
    uploaded_at = datetime.now(UTC).isoformat()
    manifest = {
        "schema": run_events.SCHEMA_VERSION,
        "run_id": run_dir.name,
        "host": host,
        "finished": _is_finished(run_dir),
        "uploaded_at": uploaded_at,
        "files": files,
        "skipped": skipped,
    }
    store.put_bytes(
        store.key(host, year, month, day, run_dir.name, MANIFEST),
        (json.dumps(manifest, indent=2) + "\n").encode(),
        "application/json",
    )
    (run_dir / UPLOADED_MARKER).write_text(uploaded_at + "\n")
    return len(files)


def push(
    log_dir: str | Path,
    *,
    store=None,
    runs: Iterable[str | Path] | None = None,
    budget_secs: float | None = None,
) -> dict[str, Any]:
    """Upload finished (or abandoned) run folders that lack an upload marker.  Never raises."""
    summary: dict[str, Any] = {
        "uploaded_runs": 0,
        "uploaded_files": 0,
        "failed_runs": 0,
        "deferred_runs": 0,
        "errors": [],
        "skipped_reason": None,
    }
    try:
        if store is None:
            store, reason = store_from_settings()
            if store is None:
                summary["skipped_reason"] = reason
                return summary
        budget = settings.get("RUN_LOGS_PUSH_BUDGET_SECS") if budget_secs is None else budget_secs
        max_bytes = max(1, settings.get("RUN_LOGS_MAX_FILE_MB")) * 1024 * 1024
        explicit = {Path(r).resolve() for r in runs or ()}
        now = time.time()
        pending = [
            r
            for r in run_folders(log_dir)
            if (r.resolve() in explicit and not (r / UPLOADED_MARKER).exists()) or _ready(r, now)
        ]
        started = time.monotonic()
        for index, run_dir in enumerate(pending):
            if time.monotonic() - started >= budget or summary["failed_runs"]:
                summary["deferred_runs"] = len(pending) - index
                break
            try:
                summary["uploaded_files"] += _push_one(store, run_dir, max_bytes)
                summary["uploaded_runs"] += 1
            except Exception as exc:  # noqa: BLE001 - keep it local; the next push retries
                summary["failed_runs"] += 1
                summary["errors"].append(f"{run_dir.name}: {type(exc).__name__}: {exc}"[:400])
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"{type(exc).__name__}: {exc}"[:400])
    for error in summary["errors"]:
        logger.warning("[RunLogs] push failed, kept locally for the next run: %s", error)
    return summary


# ---------------------------------------------------------------------------
# Audit: pull
# ---------------------------------------------------------------------------


def pull(
    to_dir: str | Path,
    *,
    since_days: int = 7,
    store=None,
    host: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Download every run folder from the last *since_days* UTC days into ``<to_dir>/<host>/YYYY/MM/DD/<run>/``."""
    if store is None:
        store, reason = store_from_settings()
        if store is None:
            raise SystemExit(f"cannot pull: {reason}")
    dest_root = Path(to_dir).expanduser().resolve()
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    days = [today - timedelta(days=n) for n in range(max(0, since_days) + 1)]
    hosts = [f"{store.prefix}{host}/"] if host else store.list_prefixes(store.prefix)
    runs: set[str] = set()
    downloaded = 0
    for host_prefix in hosts:
        for day in days:
            for obj in store.list_objects(f"{host_prefix}{day:%Y/%m/%d}/"):
                try:
                    key = store.guard(obj["Key"])
                except ValueError as exc:
                    logger.warning("[RunLogs] skipping unsafe key: %s", exc)
                    continue
                rel = key[len(store.prefix) :]
                dest = (dest_root / rel).resolve()
                if dest_root not in dest.parents:
                    continue
                runs.add(rel.rsplit("/", 1)[0])
                if dest.exists() and dest.stat().st_size == obj.get("Size"):
                    continue
                store.get_file(key, dest)
                downloaded += 1
    return {"to": str(dest_root), "hosts": len(hosts), "runs": len(runs), "downloaded": downloaded}


# ---------------------------------------------------------------------------
# Local retention
# ---------------------------------------------------------------------------


def prune(log_dir: str | Path, *, days: int | None = None, now: float | None = None) -> int:
    """Delete uploaded run folders whose upload is older than *days*; 0 keeps everything."""
    keep_days = settings.get("RUN_LOGS_LOCAL_RETENTION_DAYS") if days is None else days
    if keep_days <= 0:
        return 0
    cutoff = (now or time.time()) - keep_days * 86400
    removed = 0
    for run_dir in run_folders(log_dir):
        marker = run_dir / UPLOADED_MARKER
        if marker.exists() and marker.stat().st_mtime < cutoff:
            shutil.rmtree(run_dir, ignore_errors=True)
            removed += 1
            for parent in run_dir.parents[:3]:
                try:
                    parent.rmdir()
                except OSError:
                    break
    return removed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _days(raw: str) -> int:
    match = re.fullmatch(r"(\d+)d?", raw.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"expected a number of days like 7d, got {raw!r}")
    return int(match.group(1))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="run_logs", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_push = sub.add_parser("push", help="upload run folders not yet uploaded")
    p_push.add_argument("--log-dir", default=None)
    p_push.add_argument("--run", action="append", default=[], help="also push this run folder even if unfinished")
    p_push.add_argument("--budget", type=float, default=None, help="seconds (default RUN_LOGS_PUSH_BUDGET_SECS)")
    p_pull = sub.add_parser("pull", help="download recent run folders for audit")
    p_pull.add_argument("--since", type=_days, default=7, help="UTC days back, e.g. 7d (default 7d)")
    p_pull.add_argument("--to", default=str(default_audit_dir()))
    p_pull.add_argument("--host", default=None)
    p_prune = sub.add_parser("prune", help="delete uploaded run folders older than N days")
    p_prune.add_argument("--log-dir", default=None)
    p_prune.add_argument("--days", type=int, default=None, help="default RUN_LOGS_LOCAL_RETENTION_DAYS (0 = keep)")
    args = parser.parse_args(argv)

    if args.cmd == "push":
        summary = push(args.log_dir or settings.log_dir(), runs=args.run, budget_secs=args.budget)
        print(json.dumps(summary))
        return 1 if summary["failed_runs"] or (summary["errors"] and not summary["uploaded_runs"]) else 0
    if args.cmd == "pull":
        print(json.dumps(pull(args.to, since_days=args.since, host=args.host)))
        return 0
    print(json.dumps({"pruned": prune(args.log_dir or settings.log_dir(), days=args.days)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
