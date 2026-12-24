"""Pure comparison and reporting maths for the LM Studio shadow comparison.

Bedrock's result is the **reference**, not ground truth: "missed" means time
Bedrock cut that the local model did not, "extra" means the reverse.  Which
side was right in a disagreement still needs a human listen; the report lists
every disagreement with its transcript text for exactly that reason.
"""

from __future__ import annotations

import statistics
from functools import partial
from typing import Any

#: IoU at or above which an episode counts as agreeing / roughly agreeing.
AGREE_IOU = 0.8
MINOR_IOU = 0.5
#: A segment counts as found when this share of it is covered by the other side.
SEGMENT_MATCH_SHARE = 0.5
#: Disagreement spans shorter than this are boundary noise, not worth listening to.
MIN_SPAN_SECS = 1.0

#: Decision gates: every one must pass before switching detection to LM Studio.
MIN_EPISODES = 15
MAX_ERROR_RATE_PCT = 2.0
MAX_JSON_FAILURE_RATE_PCT = 2.0
MAX_MISSED_PCT = 10.0
MAX_EXTRA_PCT = 10.0
MIN_AGREEMENT_PCT = 80.0

Interval = tuple[float, float]


def _merge(ads: list[dict]) -> list[Interval]:
    spans = sorted((float(a["start"]), float(a["end"])) for a in ads if float(a["end"]) > float(a["start"]))
    merged: list[Interval] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _total(spans: list[Interval]) -> float:
    return sum(end - start for start, end in spans)


def _overlap(a: Interval, b: Interval) -> float:
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _intersect_total(a: list[Interval], b: list[Interval]) -> float:
    return sum(_overlap(x, y) for x in a for y in b)


def _subtract(a: list[Interval], b: list[Interval]) -> list[Interval]:
    """Parts of *a* not covered by *b* (both merged)."""
    out: list[Interval] = []
    for start, end in a:
        cursor = start
        for b_start, b_end in b:
            if b_end <= cursor or b_start >= end:
                continue
            if b_start > cursor:
                out.append((cursor, b_start))
            cursor = max(cursor, b_end)
        if cursor < end:
            out.append((cursor, end))
    return out


def compare_ads(bedrock: list[dict], local: list[dict]) -> dict[str, Any]:
    """Compare two ad-segment lists for one episode."""
    b, lo = _merge(bedrock), _merge(local)
    b_secs, l_secs = _total(b), _total(lo)
    overlap = _intersect_total(b, lo)
    union = b_secs + l_secs - overlap
    iou = 1.0 if union == 0 else overlap / union

    found, start_errs, end_errs = 0, [], []
    for seg in b:
        covered = sum(_overlap(seg, other) for other in lo)
        if covered >= SEGMENT_MATCH_SHARE * (seg[1] - seg[0]):
            found += 1
            best = max(lo, key=partial(_overlap, seg))
            start_errs.append(abs(seg[0] - best[0]))
            end_errs.append(abs(seg[1] - best[1]))
    supported = sum(
        1 for seg in lo if sum(_overlap(seg, other) for other in b) >= SEGMENT_MATCH_SHARE * (seg[1] - seg[0])
    )

    verdict = "agree" if iou >= AGREE_IOU else "minor" if iou >= MINOR_IOU else "disagree"
    spans = lambda xs: [{"start": s, "end": e} for s, e in xs if e - s >= MIN_SPAN_SECS]  # noqa: E731
    return {
        "bedrock_secs": b_secs,
        "local_secs": l_secs,
        "overlap_secs": overlap,
        "missed_secs": b_secs - overlap,
        "extra_secs": l_secs - overlap,
        "iou": iou,
        "bedrock_segments": len(b),
        "local_segments": len(lo),
        "segments_found": found,
        "segments_supported": supported,
        "mean_start_error_secs": statistics.fmean(start_errs) if start_errs else None,
        "mean_end_error_secs": statistics.fmean(end_errs) if end_errs else None,
        "missed_spans": spans(_subtract(b, lo)),
        "extra_spans": spans(_subtract(lo, b)),
        "verdict": verdict,
    }


def _pct(part: float, whole: float) -> float:
    return 100.0 * part / whole if whole else 0.0


def _pct_of_reference(part: float, reference: float) -> float:
    """Like :func:`_pct`, but any *part* against a zero reference is 100%, not 0%.

    Cutting 5 minutes from an episode where Bedrock cut nothing must fail the
    "extra time" gate rather than divide its way to a pass.
    """
    if reference:
        return 100.0 * part / reference
    return 100.0 if part > 0 else 0.0


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def build_report(results: list[dict]) -> dict[str, Any]:
    """Aggregate per-episode shadow results into headline metrics and decision gates."""
    compared = [r for r in results if r.get("comparison")]
    comps = [r["comparison"] for r in compared]
    stats = [r["local"].get("stats") or {} for r in results]

    verdicts = {"agree": 0, "minor": 0, "disagree": 0}
    for c in comps:
        verdicts[c["verdict"]] += 1

    bedrock_secs = sum(c["bedrock_secs"] for c in comps)
    missed = sum(c["missed_secs"] for c in comps)
    extra = sum(c["extra_secs"] for c in comps)
    # Episodes where neither side found anything agree trivially; counting them
    # would let a model that finds nothing look like it agrees most of the time.
    comps_with_ads = [c for c in comps if c["bedrock_secs"] or c["local_secs"]]
    with_ads = [c["iou"] for c in comps_with_ads]
    calls = sum(s.get("calls", 0) for s in stats)
    json_failures = sum(s.get("json_failures", 0) for s in stats)
    local_errors = sum(1 for r in results if r["local"].get("error"))

    local_detect = [r["local"]["detect_secs"] for r in results if r["local"].get("detect_secs") is not None]
    bedrock_detect = [r["bedrock"]["detect_secs"] for r in results if r["bedrock"].get("detect_secs") is not None]

    report: dict[str, Any] = {
        "episodes": len(results),
        "compared": len(compared),
        "local_errors": local_errors,
        "error_rate_pct": _pct(local_errors, len(results)),
        "calls": calls,
        "failed_calls": sum(s.get("failed_calls", 0) for s in stats),
        "json_failures": json_failures,
        "json_failure_rate_pct": _pct(json_failures, calls),
        "verdicts": verdicts,
        "episodes_with_ads": len(comps_with_ads),
        "agreement_pct": _pct(sum(1 for c in comps_with_ads if c["verdict"] == "agree"), len(comps_with_ads)),
        "mean_iou_with_ads": statistics.fmean(with_ads) if with_ads else None,
        "bedrock_ad_secs": bedrock_secs,
        "local_ad_secs": sum(c["local_secs"] for c in comps),
        "missed_secs": missed,
        "extra_secs": extra,
        "missed_pct": _pct_of_reference(missed, bedrock_secs),
        "extra_pct": _pct_of_reference(extra, bedrock_secs),
        "segment_recall_pct": _pct(sum(c["segments_found"] for c in comps), sum(c["bedrock_segments"] for c in comps)),
        "segment_precision_pct": _pct(
            sum(c["segments_supported"] for c in comps), sum(c["local_segments"] for c in comps)
        ),
        "bedrock_detect_p50_secs": _quantile(bedrock_detect, 0.5),
        "local_detect_p50_secs": _quantile(local_detect, 0.5),
        "local_detect_p95_secs": _quantile(local_detect, 0.95),
        "local_input_tokens": sum(s.get("input_tokens", 0) for s in stats),
        "local_output_tokens": sum(s.get("output_tokens", 0) for s in stats),
    }
    gates = [
        ("Episodes compared", report["compared"], f">= {MIN_EPISODES}", report["compared"] >= MIN_EPISODES),
        (
            "Episode error rate %",
            report["error_rate_pct"],
            f"<= {MAX_ERROR_RATE_PCT}",
            report["error_rate_pct"] <= MAX_ERROR_RATE_PCT,
        ),
        (
            "Unparseable JSON rate %",
            report["json_failure_rate_pct"],
            f"<= {MAX_JSON_FAILURE_RATE_PCT}",
            report["json_failure_rate_pct"] <= MAX_JSON_FAILURE_RATE_PCT,
        ),
        (
            "Episodes with ads agreeing %",
            report["agreement_pct"],
            f">= {MIN_AGREEMENT_PCT}",
            report["agreement_pct"] >= MIN_AGREEMENT_PCT,
        ),
        (
            "Ad time missed vs Bedrock %",
            report["missed_pct"],
            f"<= {MAX_MISSED_PCT}",
            report["missed_pct"] <= MAX_MISSED_PCT,
        ),
        (
            "Extra time cut vs Bedrock %",
            report["extra_pct"],
            f"<= {MAX_EXTRA_PCT}",
            report["extra_pct"] <= MAX_EXTRA_PCT,
        ),
    ]
    report["gates"] = [{"name": n, "value": v, "threshold": t, "passed": bool(p)} for n, v, t, p in gates]
    report["ready"] = bool(results) and all(g["passed"] for g in report["gates"])
    return report


def _fmt(value: Any, digits: int = 1) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _clock(secs: float) -> str:
    secs = int(secs)
    return f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


def render_markdown(report: dict[str, Any], results: list[dict]) -> str:
    """Human-readable report.md: gates, headline numbers, disagreements, summary pairs."""
    lines = ["# LM Studio vs Bedrock shadow report", ""]
    models = sorted({r["local"].get("model", "?") for r in results})
    lines.append(f"Local model(s): {', '.join(models) or 'n/a'} | episodes: {report['episodes']}")
    lines.append("")
    lines.append(f"**Ready to switch detection: {'YES' if report['ready'] else 'NOT YET'}**")
    lines += ["", "| Gate | Value | Threshold | Pass |", "|---|---|---|---|"]
    for g in report["gates"]:
        lines.append(f"| {g['name']} | {_fmt(g['value'])} | {g['threshold']} | {'yes' if g['passed'] else 'no'} |")

    v = report["verdicts"]
    lines += [
        "",
        "## Headline numbers",
        "",
        f"- Verdicts: {v['agree']} agree, {v['minor']} minor differences, {v['disagree']} disagree",
        f"- Mean IoU (episodes with ads): {_fmt(report['mean_iou_with_ads'], 2)}",
        f"- Ad time: Bedrock {_fmt(report['bedrock_ad_secs'] / 60)} min, LM Studio {_fmt(report['local_ad_secs'] / 60)} min",
        f"- Missed {_fmt(report['missed_secs'])}s ({_fmt(report['missed_pct'])}%), "
        f"extra {_fmt(report['extra_secs'])}s ({_fmt(report['extra_pct'])}%)",
        f"- Segment recall {_fmt(report['segment_recall_pct'])}%, precision {_fmt(report['segment_precision_pct'])}% (vs Bedrock)",
        f"- Calls {report['calls']}, failed {report['failed_calls']}, unparseable JSON {report['json_failures']}",
        f"- Detection time p50: Bedrock {_fmt(report['bedrock_detect_p50_secs'])}s, LM Studio "
        f"{_fmt(report['local_detect_p50_secs'])}s (p95 {_fmt(report['local_detect_p95_secs'])}s)",
        f"- LM Studio tokens: {report['local_input_tokens']} in, {report['local_output_tokens']} out",
        "",
        "## Episodes",
        "",
        "| Episode | Verdict | IoU | Missed s | Extra s | Local detect s | Error |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        c = r.get("comparison") or {}
        lines.append(
            f"| {r['namespace']} / {r.get('title') or r['video_id']} | {c.get('verdict', 'error')} | "
            f"{_fmt(c.get('iou'), 2)} | {_fmt(c.get('missed_secs'))} | {_fmt(c.get('extra_secs'))} | "
            f"{_fmt(r['local'].get('detect_secs'))} | {r['local'].get('error') or ''} |"
        )

    disagreements = [(r, d) for r in results for d in r.get("disagreements", [])]
    lines += ["", "## Disagreements to listen to", ""]
    if not disagreements:
        lines.append("None.")
    for r, d in disagreements:
        who = "Bedrock cut, LM Studio kept" if d["kind"] == "missed" else "LM Studio cut, Bedrock kept"
        lines.append(
            f"- **{r['namespace']} / {r.get('title') or r['video_id']}** {_clock(d['start'])}-{_clock(d['end'])} "
            f"({d['end'] - d['start']:.0f}s, {who}): {d['text']}"
        )

    pairs = [r for r in results if r["bedrock"].get("summary") and r["local"].get("summary")]
    lines += ["", "## Summaries side by side", ""]
    if not pairs:
        lines.append("None yet.")
    for r in pairs:
        lines += [
            f"### {r.get('title') or r['video_id']}",
            "",
            f"**Bedrock:** {r['bedrock']['summary']}",
            "",
            f"**LM Studio:** {r['local']['summary']}",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"
