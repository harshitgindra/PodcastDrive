"""Summarise a pulled run-log folder (``logs.sh pull``) from its ``events.jsonl`` files alone.

Standard library only, so an audit machine needs no AWS SDK, ffmpeg, yt-dlp or
model access to read what the fleet did.

    python -m log_stats ~/.podcastdrive/audit           # human-readable report
    python -m log_stats ~/.podcastdrive/audit --json    # machine-readable
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
_ATTEMPTED = ("uploaded", "failed", "held", "repair_failed")


def _rate(counts: Counter) -> float | None:
    attempted = sum(counts[o] for o in _ATTEMPTED)
    return round(counts["uploaded"] / attempted, 4) if attempted else None


def _read_runs(root: Path) -> tuple[list[tuple[str, list[dict]]], int, int]:
    runs: list[tuple[str, list[dict]]] = []
    unreadable = unknown_schema = 0
    for path in sorted(root.rglob("events.jsonl")):
        events: list[dict] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                unreadable += 1
                continue
            if not isinstance(event, dict):
                unreadable += 1
                continue
            if event.get("schema") != SCHEMA_VERSION:
                unknown_schema += 1
                continue
            events.append(event)
        host = events[0].get("host") if events else None
        run_id = events[0].get("run_id") if events else None
        runs.append((f"{host or path.parent.parent.parent.parent.parent.name}/{run_id or path.parent.name}", events))
    return runs, unreadable, unknown_schema


def compute(root: str | Path) -> dict[str, Any]:
    runs, unreadable, unknown_schema = _read_runs(Path(root).expanduser())
    by_status: Counter = Counter()
    by_host: Counter = Counter()
    by_kind: Counter = Counter()
    unterminated: list[str] = []
    durations: list[float] = []
    podcasts: dict[str, Counter] = defaultdict(Counter)
    cdns: dict[str, Counter] = defaultdict(Counter)
    failure_codes: Counter = Counter()
    skip_codes: Counter = Counter()
    ad_eval: Counter = Counter()
    ad_eval_totals = {"residuals": 0, "residual_secs": 0.0, "removed_secs": 0.0}
    retries: Counter = Counter()
    ad_outcomes: Counter = Counter()
    ad_failure_codes: Counter = Counter()
    ad_seconds = 0.0
    splice_attempts = 0
    splice_fallbacks = 0
    verify: Counter = Counter({"confirmed": 0, "rejected": 0, "unparsed": 0, "errors": 0})
    bedrock: dict[str, Counter] = defaultdict(Counter)
    bedrock_latency: dict[str, list[float]] = defaultdict(list)
    transcribe: Counter = Counter()
    transcribe_audio = 0.0
    transcribe_wall = 0.0
    locks: Counter = Counter()
    cookies: Counter = Counter()
    mediasync: Counter = Counter({"runs": 0, "processed": 0, "failed": 0, "deleted": 0, "skipped": 0})
    shadow: Counter = Counter()
    podcast_runs: dict[str, Counter] = defaultdict(Counter)

    for name, events in runs:
        host = name.split("/", 1)[0]
        by_host[host] += 1
        end = None
        for e in events:
            kind = e.get("type")
            if kind == "run_start":
                by_kind[e.get("kind") or "unknown"] += 1
            elif kind == "run_end":
                end = e
            elif kind == "episode":
                outcome = e.get("outcome") or "unknown"
                podcasts[e.get("podcast") or e.get("feed") or "unknown"][outcome] += 1
                cdns[e.get("cdn") or "unknown"][outcome] += 1
                if outcome in ("failed", "held", "repair_failed") and e.get("error_code"):
                    failure_codes[e["error_code"]] += 1
                elif outcome == "skipped" and e.get("error_code"):
                    skip_codes[e["error_code"]] += 1
            elif kind == "podcast":
                podcast_runs[e.get("podcast") or "unknown"]["ok" if e.get("ok") else "not_ok"] += 1
            elif kind == "retry":
                retries[e.get("label") or "unknown"] += 1
            elif kind == "ad_detection":
                ad_outcomes[e.get("outcome") or "unknown"] += 1
                if e.get("error_code"):
                    ad_failure_codes[e["error_code"]] += 1
                ad_seconds += float(e.get("seconds_removed") or 0)
                splice_attempts += int(e.get("splice_attempts") or 0)
                splice_fallbacks += 1 if e.get("splice_fallback") else 0
                for k in ("confirmed", "rejected", "unparsed", "errors"):
                    verify[k] += int(e.get(f"verify_{k}") or 0)
            elif kind == "bedrock_call":
                model = e.get("model") or "unknown"
                bedrock[model]["calls"] += 1
                bedrock[model]["failed"] += 0 if e.get("ok") else 1
                bedrock[model]["input_tokens"] += int(e.get("input_tokens") or 0)
                bedrock[model]["output_tokens"] += int(e.get("output_tokens") or 0)
                if e.get("latency_ms") is not None:
                    bedrock_latency[model].append(float(e["latency_ms"]))
            elif kind == "transcribe_call" and e.get("error_code") == "TOO_LONG_FOR_TRANSCRIBE":
                transcribe["refused_too_long"] += 1
            elif kind == "ad_eval":
                ad_eval[e.get("result") or "unknown"] += 1
                ad_eval_totals["residuals"] += int(e.get("residuals") or 0)
                ad_eval_totals["residual_secs"] += float(e.get("residual_secs") or 0)
                ad_eval_totals["removed_secs"] += float(e.get("removed_secs") or 0)
            elif kind == "transcribe_call":
                transcribe["jobs"] += 1
                transcribe["failed"] += 0 if e.get("ok") else 1
                if e.get("audio_secs") is None:
                    transcribe["jobs_without_audio_secs"] += 1
                else:
                    transcribe_audio += float(e["audio_secs"])
                transcribe_wall += float(e.get("wall_secs") or 0)
            elif kind == "lock":
                locks[e.get("action") or "unknown"] += 1
            elif kind == "cookie_refresh":
                cookies[e.get("result") or "unknown"] += 1
            elif kind == "mediasync_result":
                mediasync["runs"] += 1
                for k in ("processed", "failed", "deleted", "skipped"):
                    mediasync[k] += int(e.get(k) or 0)
            elif kind == "shadow_comparison":
                shadow[e.get("verdict") or ("error" if e.get("error") else "unknown")] += 1
        if end is None:
            by_status["unterminated"] += 1
            unterminated.append(name)
        else:
            by_status[end.get("status") or "unknown"] += 1
            if end.get("duration_secs") is not None:
                durations.append(float(end["duration_secs"]))

    def _num(v: float) -> float | int:
        return int(v) if float(v).is_integer() else round(v, 3)

    return {
        "root": str(root),
        "runs": {
            "total": len(runs),
            "by_status": dict(by_status),
            "by_host": dict(sorted(by_host.items())),
            "by_kind": dict(by_kind),
            "unterminated": sorted(unterminated),
            "duration_secs": {
                "count": len(durations),
                "min": _num(min(durations)) if durations else None,
                "median": _num(statistics.median(durations)) if durations else None,
                "mean": _num(statistics.fmean(durations)) if durations else None,
                "max": _num(max(durations)) if durations else None,
            },
        },
        "podcasts": {
            name: {**dict(c), "success_rate": _rate(c), **{f"runs_{k}": v for k, v in podcast_runs[name].items()}}
            for name, c in sorted(podcasts.items())
        },
        "cdns": {name: {**dict(c), "success_rate": _rate(c)} for name, c in sorted(cdns.items())},
        "failure_codes": dict(failure_codes.most_common()),
        "skip_codes": dict(skip_codes.most_common()),
        "retries": {"total": sum(retries.values()), "by_label": dict(retries.most_common())},
        "ad_removal": {
            "outcomes": dict(ad_outcomes),
            "failure_codes": dict(ad_failure_codes),
            "seconds_removed": round(ad_seconds, 3),
            "splice_attempts": splice_attempts,
            "splice_fallbacks": splice_fallbacks,
            "verify": dict(verify),
        },
        "ad_eval": {
            "results": dict(ad_eval),
            "residuals": ad_eval_totals["residuals"],
            "residual_secs": round(ad_eval_totals["residual_secs"], 3),
            "removed_secs": round(ad_eval_totals["removed_secs"], 3),
        },
        "cost": {
            "bedrock": {
                model: {
                    **dict(c),
                    "mean_latency_ms": round(statistics.fmean(bedrock_latency[model]), 1)
                    if bedrock_latency[model]
                    else None,
                }
                for model, c in sorted(bedrock.items())
            },
            "transcribe": {
                "jobs": transcribe["jobs"],
                "failed": transcribe["failed"],
                "audio_secs": round(transcribe_audio, 3),
                "jobs_without_audio_secs": transcribe["jobs_without_audio_secs"],
                "wall_secs": round(transcribe_wall, 3),
                "refused_too_long": transcribe["refused_too_long"],
            },
        },
        "locks": dict(locks),
        "cookie_refresh": dict(cookies),
        "mediasync": dict(mediasync) if mediasync["runs"] else {},
        "shadow": dict(shadow),
        "unreadable_lines": unreadable,
        "unknown_schema_events": unknown_schema,
    }


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


def render(s: dict[str, Any]) -> str:
    r = s["runs"]
    d = r["duration_secs"]
    out = [
        f"Runs: {r['total']}  ({', '.join(f'{k} {v}' for k, v in sorted(r['by_status'].items())) or 'none'})",
        f"  hosts: {', '.join(f'{k} {v}' for k, v in r['by_host'].items()) or 'none'}",
        f"  duration: median {d['median']}s, mean {d['mean']}s, max {d['max']}s over {d['count']} finished run(s)",
    ]
    if r["unterminated"]:
        out.append(f"  unterminated (crashed, killed or still running): {', '.join(r['unterminated'])}")
    out.append("")
    out.append("Podcasts (episodes: uploaded / failed / held / skipped, success rate):")
    for name, c in s["podcasts"].items():
        out.append(
            f"  {name}: {c.get('uploaded', 0)} / {c.get('failed', 0)} / {c.get('held', 0)} / "
            f"{c.get('skipped', 0)}  {_pct(c['success_rate'])}"
        )
    out.append("CDNs (success rate over attempted episodes):")
    for name, c in s["cdns"].items():
        attempted = sum(c.get(o, 0) for o in _ATTEMPTED)
        out.append(f"  {name}: {_pct(c['success_rate'])} of {attempted}")
    out.append("Failure codes: " + (", ".join(f"{k} {v}" for k, v in s["failure_codes"].items()) or "none"))
    if s["skip_codes"]:
        out.append("Skip codes: " + ", ".join(f"{k} {v}" for k, v in s["skip_codes"].items()))
    out.append(
        f"Retries: {s['retries']['total']}"
        + (
            " (" + ", ".join(f"{k} {v}" for k, v in s["retries"]["by_label"].items()) + ")"
            if s["retries"]["total"]
            else ""
        )
    )
    a = s["ad_removal"]
    out.append(
        "Ad removal: "
        + (", ".join(f"{k} {v}" for k, v in a["outcomes"].items()) or "none")
        + f"; {a['seconds_removed']:.0f}s removed; splice attempts {a['splice_attempts']}"
        + f" (concat fallback {a['splice_fallbacks']}); verify "
        + ", ".join(f"{k} {v}" for k, v in a["verify"].items())
    )
    if a["failure_codes"]:
        out.append("  ad-removal failure codes: " + ", ".join(f"{k} {v}" for k, v in a["failure_codes"].items()))
    ev = s["ad_eval"]
    if ev["results"]:
        out.append(
            "Ad eval: "
            + ", ".join(f"{k} {v}" for k, v in ev["results"].items())
            + f"; {ev['residuals']} residual ad(s), {ev['residual_secs']:.0f}s residual, "
            + f"{ev['removed_secs']:.0f}s removed"
        )
    out.append("Cost drivers:")
    for model, c in s["cost"]["bedrock"].items():
        out.append(
            f"  Bedrock {model}: {c.get('calls', 0)} call(s), {c.get('failed', 0)} failed, "
            f"{c.get('input_tokens', 0)} in / {c.get('output_tokens', 0)} out tokens, "
            f"mean latency {c['mean_latency_ms']} ms"
        )
    t = s["cost"]["transcribe"]
    out.append(
        f"  Transcribe: {t['jobs']} job(s), {t['failed']} failed, {t['audio_secs']:.0f}s audio submitted"
        + (f" ({t['jobs_without_audio_secs']} job(s) with unknown length)" if t["jobs_without_audio_secs"] else "")
        + (f"; {t['refused_too_long']} refused as too long" if t["refused_too_long"] else "")
    )
    out.append(f"Lock conflicts: {s['locks'].get('conflict', 0)}  (lock events: {s['locks'] or 'none'})")
    if s["cookie_refresh"]:
        out.append(f"Cookie refresh: {s['cookie_refresh']}")
    if s["mediasync"]:
        out.append(f"MediaSync: {s['mediasync']}")
    if s["shadow"]:
        out.append(f"Shadow comparisons: {s['shadow']}")
    if s["unreadable_lines"] or s["unknown_schema_events"]:
        out.append(
            f"Ignored: {s['unreadable_lines']} unreadable line(s), {s['unknown_schema_events']} other-schema event(s)"
        )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="log_stats", description="Summarise a pulled run-log folder.")
    parser.add_argument("folder", nargs="?", default=str(Path("~/.podcastdrive/audit").expanduser()))
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)
    root = Path(args.folder).expanduser()
    if not root.is_dir():
        print(f"no such folder: {root} (run `./logs.sh pull` first)", file=sys.stderr)
        return 2
    summary = compute(root)
    print(json.dumps(summary, indent=2) if args.json else render(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
