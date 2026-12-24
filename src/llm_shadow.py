"""Shadow-compare a local LM Studio model against Bedrock, without touching production.

How it fits together:

1. **Capture (production run).**  When ``LLM_SHADOW_ENABLED=true``,
   ``remove_ads`` calls :func:`capture` after every *fresh* Bedrock detection.
   It writes the transcript plus Bedrock's ad segments and timing to
   ``<LLM_SHADOW_DIR>/pending/``.  Bedrock's answer is the only one used for
   the published audio; capture failures are logged and ignored.
2. **Replay (separate job, ``shadow.sh``).**  :func:`replay` runs each capture
   through the *same* ``detect_ads`` code (same prompts, chunking, narrowing and
   verification) and the same summary prompt, with an :class:`LMStudioClient`
   in place of Bedrock.  Results land in ``results/<date>/``; the capture moves
   to ``processed/`` so it can be replayed against another model later.
3. **Report.**  :func:`report` aggregates recent results into ``report.md`` /
   ``report.json`` with pass/fail decision gates.

Replay runs in its own process, so a slow, hung or crashed local model can
delay nothing but itself.  If LM Studio is unreachable the captures simply
wait for the next replay.

CLI::

    python -m llm_shadow replay        # process pending captures, then refresh the report
    python -m llm_shadow report [--days N]
    python -m llm_shadow status
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import run_events
import settings
from llm_shadow_metrics import build_report, compare_ads, render_markdown
from lmstudio_client import LMStudioClient, LMStudioError

logger = logging.getLogger("llm_shadow")

REPO_ROOT = Path(__file__).resolve().parent.parent
_SNIPPET_CHARS = 400
PROCESSED_RETENTION_DAYS = 30


def shadow_dir() -> Path:
    path = Path(os.path.expanduser(settings.get("LLM_SHADOW_DIR") or "shadow"))
    return path if path.is_absolute() else REPO_ROOT / path


def _key(namespace: str, video_id: str) -> str:
    safe = lambda s: re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_")[:80] or "_"  # noqa: E731
    digest = hashlib.sha1(f"{namespace}\0{video_id}".encode()).hexdigest()[:8]
    return f"{safe(namespace)}__{safe(video_id)}__{digest}"


def _now() -> datetime:
    return datetime.now(UTC)


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 1. Capture (called from the production run)
# ---------------------------------------------------------------------------


def capture(
    *,
    video_id: str,
    namespace: str,
    title: str,
    ad_hints: str,
    duration_secs: float | None,
    transcript: list[dict],
    bedrock_ads: list[dict],
    bedrock_detect_secs: float,
) -> str | None:
    """Queue one fresh Bedrock detection for replay.  Returns the file path, or None when disabled."""
    if not settings.get("LLM_SHADOW_ENABLED"):
        return None
    verify_model = settings.get("BEDROCK_MODEL_ID")
    record = {
        "video_id": video_id,
        "namespace": namespace,
        "title": title,
        "ad_hints": ad_hints,
        "duration_secs": duration_secs,
        "captured_at": _now().isoformat(),
        "bedrock": {
            "ads": [{"start": float(a["start"]), "end": float(a["end"])} for a in bedrock_ads],
            "detect_secs": round(bedrock_detect_secs, 3),
            "detect_model": settings.get("BEDROCK_DETECT_MODEL_ID") or verify_model,
            "verify_model": verify_model,
        },
        "transcript": transcript,
    }
    path = shadow_dir() / "pending" / f"{_key(namespace, video_id)}.json"
    _write_json_atomic(path, record)
    logger.info(
        "[LLMShadow] Captured %s/%s for LM Studio replay (%d Bedrock ads)", namespace, video_id, len(bedrock_ads)
    )
    return str(path)


# ---------------------------------------------------------------------------
# 2. Replay (separate job)
# ---------------------------------------------------------------------------


def make_client() -> LMStudioClient:
    return LMStudioClient(
        settings.get("LMSTUDIO_BASE_URL"),
        settings.get("LMSTUDIO_MODEL"),
        timeout_secs=settings.get("LMSTUDIO_TIMEOUT_SECS"),
    )


def _load_bedrock_summary(record: dict) -> str:
    """Bedrock's summary for this episode, from the production summary cache ("" if none)."""
    if not settings.get("GENERATE_SUMMARIES"):
        return ""
    bucket = settings.get("S3_BUCKET")
    if not bucket:
        return ""
    try:
        import boto3

        import ad_remover

        s3 = boto3.client("s3", region_name=settings.get("AWS_DEFAULT_REGION"))
        return ad_remover._load_summary_cache(s3, bucket, record["video_id"], record.get("namespace", "")) or ""
    except Exception as exc:  # noqa: BLE001 - a missing reference summary only skips that comparison
        logger.warning("[LLMShadow] Could not load Bedrock summary for %s: %s", record.get("video_id"), exc)
        return ""


def _call_stats(calls: list[dict]) -> dict[str, Any]:
    return {
        "calls": len(calls),
        "failed_calls": sum(1 for c in calls if not c.get("ok")),
        "json_failures": sum(1 for c in calls if c.get("json_ok") is False),
        "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
        "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
    }


def _snippet(transcript: list[dict], start: float, end: float) -> str:
    import ad_remover

    text = " ".join(s["text"] for s in ad_remover._transcript_overlapping(transcript, start, end, pad=0))
    return text[:_SNIPPET_CHARS] + ("…" if len(text) > _SNIPPET_CHARS else "")


class _ServerGone(Exception):
    """LM Studio stopped answering mid-run; the capture must stay pending."""


def _replay_one(record: dict, client) -> dict:
    import ad_remover
    from summary_generator import generate_episode_summary

    transcript = record["transcript"]
    client.reset_calls()
    error: str | None = None
    ads: list[dict] = []
    started = time.monotonic()
    try:
        ads = ad_remover.detect_ads(
            transcript,
            ad_hints=record.get("ad_hints", ""),
            client=client,
            detect_model_id=client.model,
            verify_model_id=client.model,
        )
    except LMStudioError as exc:
        healthy, detail = client.preflight()
        if not healthy:
            raise _ServerGone(detail) from exc
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - any local failure is a data point, not a crash
        error = f"{type(exc).__name__}: {exc}"
    detect_secs = round(time.monotonic() - started, 3)
    calls = [{**c, "stage": "detect"} for c in client.reset_calls()]
    # detect_ads swallows narrow/verify failures and falls back, so a clean
    # return can still hide failed calls.  Scoring that as the model's answer
    # would blame (or credit) the model for a timeout.
    failed = [c for c in calls if not c.get("ok")]
    if error is None and failed:
        healthy, detail = client.preflight()
        if not healthy:
            raise _ServerGone(detail)
        error = f"{len(failed)} LM Studio call(s) failed: {failed[0].get('error') or 'unknown error'}"

    bedrock_summary = _load_bedrock_summary(record)
    local_summary, summary_secs = "", None
    if bedrock_summary and error is None:
        started = time.monotonic()
        local_summary = generate_episode_summary(
            transcript, record.get("title") or record["video_id"], model_id=client.model, client=client
        )
        summary_secs = round(time.monotonic() - started, 3)
        calls += [{**c, "stage": "summary"} for c in client.reset_calls()]

    comparison = compare_ads(record["bedrock"]["ads"], ads) if error is None else None
    disagreements = []
    if comparison:
        for kind in ("missed", "extra"):
            for span in comparison[f"{kind}_spans"]:
                disagreements.append({"kind": kind, **span, "text": _snippet(transcript, span["start"], span["end"])})

    return {
        "video_id": record["video_id"],
        "namespace": record.get("namespace", ""),
        "title": record.get("title", ""),
        "duration_secs": record.get("duration_secs"),
        "captured_at": record.get("captured_at"),
        "replayed_at": _now().isoformat(),
        "bedrock": {**record["bedrock"], "summary": bedrock_summary},
        "local": {
            "model": client.model,
            "ads": ads,
            "detect_secs": detect_secs,
            "summary": local_summary,
            "summary_secs": summary_secs,
            "error": error,
            "stats": _call_stats(calls),
            "calls": calls,
        },
        "comparison": comparison,
        "disagreements": disagreements,
    }


@contextlib.contextmanager
def _exclusive(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".replay.lock", "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _pending_files(root: Path) -> list[Path]:
    pending = root / "pending"
    if not pending.is_dir():
        return []
    return sorted((p for p in pending.glob("*.json") if not p.name.startswith(".")), key=lambda p: p.stat().st_mtime)


def _prune_processed(root: Path, days: int = PROCESSED_RETENTION_DAYS) -> int:
    """Delete replayed captures (full transcripts) older than ``days``; results are kept."""
    processed = root / "processed"
    if not processed.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for path in processed.glob("*.json"):
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
    return removed


def _quarantine(root: Path, path: Path) -> None:
    (root / "failed").mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.replace(path, root / "failed" / path.name)


def replay(client=None) -> dict[str, Any]:
    """Replay pending captures through LM Studio.  Never raises for LM Studio problems."""
    root = shadow_dir()
    client = client or make_client()
    summary: dict[str, Any] = {"processed": 0, "errors": 0, "skipped_reason": None}

    _prune_processed(root)
    files = _pending_files(root)
    if not files:
        summary["skipped_reason"] = "nothing pending"
        return summary
    healthy, detail = client.preflight()
    if not healthy:
        logger.warning("[LLMShadow] LM Studio not ready (%s) — %d capture(s) left pending", detail, len(files))
        summary["skipped_reason"] = detail
        return summary

    budget = settings.get("LLM_SHADOW_BUDGET_SECS")
    started = time.monotonic()
    with _exclusive(root) as acquired:
        if not acquired:
            summary["skipped_reason"] = "another replay is running"
            return summary
        for path in files[: max(0, settings.get("LLM_SHADOW_MAX_EPISODES"))]:
            if time.monotonic() - started > budget:
                summary["skipped_reason"] = f"time budget of {budget:.0f}s used"
                break
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                record["transcript"], record["bedrock"]["ads"]  # noqa: B018 - validate shape early
            except FileNotFoundError:
                continue  # consumed by someone else since listing
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.warning("[LLMShadow] Unreadable capture %s (%s) — moved to failed/", path.name, exc)
                _quarantine(root, path)
                summary["errors"] += 1
                continue
            try:
                result = _replay_one(record, client)
            except _ServerGone as exc:
                logger.warning("[LLMShadow] LM Studio went away (%s) — stopping; captures stay pending", exc)
                summary["skipped_reason"] = str(exc)
                break
            except Exception as exc:  # noqa: BLE001 - one bad episode must not stop the rest
                logger.warning(
                    "[LLMShadow] Replay crashed on %s (%s) — moved to failed/", path.name, exc, exc_info=True
                )
                _quarantine(root, path)
                summary["errors"] += 1
                continue
            day = result["replayed_at"][:10]
            _write_json_atomic(root / "results" / day / path.name, result)
            (root / "processed").mkdir(parents=True, exist_ok=True)
            os.replace(path, root / "processed" / path.name)
            summary["processed"] += 1
            if result["local"]["error"]:
                summary["errors"] += 1
            c = result["comparison"] or {}
            logger.info(
                "[LLMShadow] %s/%s: %s (IoU %s, missed %.0fs, extra %.0fs, local %.0fs vs Bedrock %.0fs)",
                result["namespace"],
                result["video_id"],
                c.get("verdict", "error: " + str(result["local"]["error"])),
                f"{c['iou']:.2f}" if c else "n/a",
                c.get("missed_secs", 0),
                c.get("extra_secs", 0),
                result["local"]["detect_secs"],
                result["bedrock"].get("detect_secs") or 0,
            )
            run_events.emit(
                "shadow_comparison",
                feed=result["namespace"],
                episode=result["video_id"],
                local_model=result["local"]["model"],
                error=result["local"]["error"],
                verdict=c.get("verdict"),
                iou=c.get("iou"),
                missed_secs=c.get("missed_secs"),
                extra_secs=c.get("extra_secs"),
                local_detect_secs=result["local"]["detect_secs"],
                bedrock_detect_secs=result["bedrock"].get("detect_secs"),
                **{f"local_{k}": v for k, v in result["local"]["stats"].items()},
            )
    summary["remaining"] = len(_pending_files(root))
    run_events.emit("shadow_replay", **summary)
    return summary


# ---------------------------------------------------------------------------
# 3. Report
# ---------------------------------------------------------------------------


def load_results(days: int | None = None) -> list[dict]:
    root = shadow_dir() / "results"
    if not root.is_dir():
        return []
    cutoff = (_now() - timedelta(days=days)).date().isoformat() if days else ""
    latest: dict[str, dict] = {}  # an episode replayed twice (e.g. re-queued) counts once: newest wins
    for day_dir in sorted(p for p in root.iterdir() if p.is_dir() and p.name >= cutoff):
        for path in sorted(day_dir.glob("*.json")):
            try:
                result = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("[LLMShadow] Skipping unreadable result %s: %s", path, exc)
                continue
            prev = latest.get(path.name)
            if prev is None or str(result.get("replayed_at", "")) >= str(prev.get("replayed_at", "")):
                latest[path.name] = result
    return list(latest.values())


def report(days: int | None = None) -> Path:
    results = load_results(days)
    data = build_report(results)
    root = shadow_dir()
    root.mkdir(parents=True, exist_ok=True)
    (root / "report.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    out = root / "report.md"
    out.write_text(render_markdown(data, results), encoding="utf-8")
    return out


def status() -> dict[str, int]:
    root = shadow_dir()
    count = lambda sub: len(list((root / sub).glob("*.json"))) if (root / sub).is_dir() else 0  # noqa: E731
    return {
        "pending": count("pending"),
        "processed": count("processed"),
        "failed": count("failed"),
        "results": len(load_results()),
    }


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(prog="llm_shadow", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("replay", help="replay pending captures through LM Studio, then refresh the report")
    rep = sub.add_parser("report", help="write report.md / report.json")
    rep.add_argument("--days", type=int, default=None, help="only include results from the last N days")
    sub.add_parser("status", help="count captures and results")
    args = parser.parse_args(argv)

    if args.command == "replay":
        print(json.dumps(replay()))
        print(report())
    elif args.command == "report":
        print(report(args.days))
    else:
        print(json.dumps(status()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
