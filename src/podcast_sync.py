"""RSS podcast feed sync pipeline.

Orchestrates the full pipeline for ``Source=Podcast`` Notion entries:
  1. Resolve Apple Podcasts / iTunes URLs → real RSS feed URL (write-back).
  2. Fetch and parse the RSS feed.
  3. Diff episodes against existing S3 objects.
  4. Download new episodes, remove ads, upload to S3 (parallel, see PODCAST_EPISODE_WORKERS).
  5. Generate and upload ``feed.xml``.
  6. Update Notion status / last-run timestamp.

Environment variables:
    PODCAST_EPISODE_WORKERS – Number of episodes to process in parallel (default: 1 —
                              sequential, original behaviour).  Set to 3 for typical use;
                              download + Transcribe + Bedrock are all IO-bound so workers
                              spend most of their time waiting, not competing for CPU.
                              Higher values increase S3/Transcribe concurrency.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from email.utils import format_datetime

import ad_remover
import run_events
import settings
from ad_remover import (
    FFMPEG_CRASHED,
    REMOVE_ADS_ERROR_CODES,
    TOO_LONG_FOR_TRANSCRIBE,
    remove_ads,
    validate_audio_file,
    whole_file_length_limit_applies,
)
from config_provider import PodcastConfig
from episode_object import REVISION_FIELD, published_filename, published_key, published_revision
from podcast_downloader import (
    EpisodeMeta,
    download_episode,
    episode_id_from_guid,
    fetch_feed_xml,
    is_apple_podcasts_url,
    parse_channel_thumbnail,
    parse_episodes,
    resolve_feed_url,
    search_feed_url_by_name,
)
from rss_generator import ITUNES_NS, format_duration, serialize_feed, xml_safe
from s3_manager import ManifestUnavailableError, S3Manager
from utils import podcast_slug

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# CDN/SSAI detection — regex table matched against the episode download URL.
# Order matters: first match wins. SSAI (server-side ad-insertion) CDNs
# dynamically stitch per-request audio, which occasionally produces a
# corrupt/truncated fetch that crashes ffmpeg during splicing (confirmed for
# Megaphone and Acast in production). Known-flaky CDNs get extra splice
# retry attempts by default; unknown/direct-hosted sources use the plain
# SPLICE_MAX_ATTEMPTS_PER_RUN default.
_CDN_PATTERNS: list[tuple[str, str]] = [
    (r"megaphone\.fm|podtrac\.com", "megaphone"),
    (r"acast\.com", "acast"),
    (r"art19\.com", "art19"),
    (r"anchor\.fm|simplecastaudio\.com|simplecast\.com", "anchor"),
    (r"cloudfront\.net", "cloudfront"),
    (r"libsyn\.com", "libsyn"),
]

# Per-CDN splice-attempt overrides (fresh-download retries within a single run).
# Falls back to SPLICE_MAX_ATTEMPTS_PER_RUN (env, default 2) when the CDN is
# unknown or not listed here.
CDN_RETRY_OVERRIDES: dict[str, int] = {
    "megaphone": 3,
    "acast": 3,
}


def detect_cdn(url: str) -> str:
    """Best-effort CDN/SSAI provider tag derived from an episode download URL.

    Args:
        url: Episode enclosure URL (may be a redirect-tracking URL that
             embeds the true CDN host, e.g. ``podtrac.com/.../megaphone.fm/...``).

    Returns:
        A short lowercase tag (e.g. ``"megaphone"``, ``"acast"``) or
        ``"unknown"`` if no pattern matches.
    """
    if not url:
        return "unknown"
    for pattern, tag in _CDN_PATTERNS:
        if re.search(pattern, url, re.IGNORECASE):
            return tag
    return "unknown"


def _reason_code(reason: str) -> str | None:
    head = reason.split(":", 1)[0].strip()
    return head if re.fullmatch(r"[A-Z][A-Z0-9_]+", head) else None


def _episode_outcome(result: dict) -> dict:
    """Map one ``_process_episode`` result onto the ``episode`` run event's outcome fields."""
    reason = str(result.get("fail_reason") or "")
    if not result.get("ok"):
        exc = result.get("error")
        return {
            "outcome": "failed",
            "error_code": type(exc).__name__ if exc is not None else "UNKNOWN",
            "error": str(exc)[:300],
        }
    code: str | None
    if result.get("held_for_ffmpeg"):
        outcome, code = "held", FFMPEG_CRASHED
    elif result.get("repair_failed"):
        outcome, code = "repair_failed", "REPAIR_FAILED"
    elif result.get("download_validation_failed"):
        outcome, code = "failed", "DOWNLOAD_INVALID"
    elif result.get("splice_failed"):
        outcome, code = "failed", "SPLICE_FAILED"
    elif result.get("uploaded", True):
        outcome = "uploaded"
        code = (_reason_code(reason) or "AD_REMOVAL_FAILED") if result.get("ad_removal_failed") else None
    else:
        outcome, code = "failed", "NOT_UPLOADED"
    fields: dict = {"outcome": outcome, "error_code": code}
    for key in ("ads_removed", "ad_removal_checked", "ad_removal_failed", "file_size"):
        if key in result:
            fields[key] = result[key]
    if reason:
        fields["error"] = reason[:300]
    return fields


def _rejected_as_too_long(entry: object) -> bool:
    """A Transcribe length rejection repeats on every retry while the limit still applies."""
    if not isinstance(entry, dict) or not whole_file_length_limit_applies(entry.get("duration")):
        return False
    return any(
        str(entry.get(field) or "").startswith(TOO_LONG_FOR_TRANSCRIBE)
        for field in ("ad_removal_fail_reason", "repair_last_attempt_result")
    )


def _record_episode(slug: str, ep_id: str, cdn: str, work) -> dict:
    """Run *work* with the episode's tags on every nested run event, then emit its ``episode`` outcome."""
    started = time.monotonic()
    with run_events.scope(feed=slug, episode=ep_id, cdn=cdn):
        result = work()
        run_events.emit(
            "episode", source="rss", duration_secs=round(time.monotonic() - started, 3), **_episode_outcome(result)
        )
    return result


def _splice_attempts_for_cdn(cdn: str) -> int:
    """Resolve the max fresh-download splice-retry attempts for a CDN tag.

    At least 1: the first attempt is also the only download, so 0 would leave
    the episode with no audio file at all.
    """
    if cdn in CDN_RETRY_OVERRIDES:
        return max(1, CDN_RETRY_OVERRIDES[cdn])
    return max(1, settings.get("SPLICE_MAX_ATTEMPTS_PER_RUN"))


def _rotation_match_key(title: str, pub_date: datetime | str) -> tuple[str, str] | None:
    """Build the (title, publication-day) identity used to re-find a rotated GUID.

    Some hosts (confirmed for Acast) silently mint new GUIDs for episodes that
    are already in the feed, keeping the title and publication date identical.
    Matching on that pair is what lets pending work survive the rotation.
    Returns ``None`` when either half is missing, so an incomplete manifest row
    can never match anything.
    """
    if isinstance(pub_date, str):
        try:
            parsed = datetime.fromisoformat(pub_date)
        except ValueError:
            return None
    else:
        parsed = pub_date
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    normalized = re.sub(r"\s+", " ", (title or "")).strip().casefold()
    if not normalized:
        return None
    return (normalized, parsed.astimezone(UTC).date().isoformat())


def _reconcile_rotated_splice_retries(
    manifest: dict,
    all_feed_episodes: list[EpisodeMeta],
    splice_retry_ids: set[str],
    existing_ids: set[str],
    podcast_name: str,
) -> set[str]:
    """Follow splice-retry episodes whose GUID was rotated by the host.

    A splice-failed episode is pending work tracked by its episode ID.  When
    the host re-issues a new GUID for the same episode (same title, same
    publication day), the old manifest row becomes unmatchable: the retry logic
    looks for an ID the feed no longer contains, so the re-admission path finds
    nothing and the episode is stranded forever, while the new GUID looks like
    a brand-new episode and is usually filtered out by the age window.

    This migrates the pending row onto the new ID -- carrying the lifetime
    ``splice_failed_count`` so retries stay bounded -- and drops the dead one.
    Mutates ``manifest`` and returns the updated retry-ID set.
    """
    if not splice_retry_ids:
        return splice_retry_ids

    feed_ids = {episode_id_from_guid(ep.guid) for ep in all_feed_episodes}
    stale_ids = sorted(splice_retry_ids - feed_ids)
    if not stale_ids:
        return splice_retry_ids

    # Only episodes the feed presents as unseen can be the rotated successor:
    # an ID already in the manifest or in S3 is a different episode.
    candidates: dict[tuple[str, str], list[EpisodeMeta]] = {}
    for ep in all_feed_episodes:
        ep_id = episode_id_from_guid(ep.guid)
        if ep_id in existing_ids or ep_id in manifest:
            continue
        key = _rotation_match_key(ep.title, ep.pub_date)
        if key is not None:
            candidates.setdefault(key, []).append(ep)

    updated = set(splice_retry_ids)
    for old_id in stale_ids:
        entry = manifest.get(old_id)
        if not isinstance(entry, dict):
            continue
        key = _rotation_match_key(entry.get("title", ""), entry.get("pub_date", ""))
        if key is None:
            continue
        matches = candidates.get(key, [])
        if len(matches) != 1:
            if len(matches) > 1:
                logger.warning(
                    "[PodcastSync] Splice-retry episode %s is gone from '%s' and %d feed episodes "
                    "share its title and date -- not guessing which GUID replaced it",
                    old_id,
                    podcast_name,
                    len(matches),
                )
            continue
        new_id = episode_id_from_guid(matches[0].guid)
        manifest[new_id] = {**entry, "guid": matches[0].guid}
        del manifest[old_id]
        updated.discard(old_id)
        updated.add(new_id)
        # Stop the successor from also being treated as an unseen episode if a
        # second stale row happens to carry the same title and date.
        candidates[key] = []
        logger.warning(
            "[PodcastSync] '%s' re-issued the GUID for %r -- carrying %d splice failure(s) "
            "from retired episode ID %s onto %s",
            podcast_name,
            entry.get("title", ""),
            entry.get("splice_failed_count", 0),
            old_id,
            new_id,
        )
    return updated


def _build_podcast_feed_xml(
    podcast: PodcastConfig,
    episodes: list[EpisodeMeta],
    episode_ids: list[str],
    cloudfront_base: str,
    slug: str,
    ep_sizes: dict[str, int] | None = None,
    channel_thumbnail: str = "",
    language: str = "en",
    manifest: dict | None = None,
    omitted_ids: list[str] | None = None,
) -> str:
    """Generate a minimal RSS 2.0 feed for *podcast* from cleaned episode list.

    Args:
        podcast:           Podcast configuration (name, url).
        episodes:          EpisodeMeta objects for episodes in the feed.
        episode_ids:       Parallel list of stable S3 episode IDs.
        cloudfront_base:   CloudFront distribution base URL (no trailing slash).
        slug:              S3 folder slug for this podcast.
        ep_sizes:          Optional dict mapping episode_id → file size in bytes
                           for accurate ``<enclosure length>`` values.
        channel_thumbnail: Artwork URL for the channel-level ``<itunes:image>``
                           and RSS ``<image>`` elements.  Falls back to the first
                           episode's thumbnail when empty.
        manifest:          Optional episode manifest dict for summary lookup.
        omitted_ids:       Optional list the caller passes in to collect the
                           episode ids dropped for lack of a usable size.  The
                           caller normally prefilters those, so anything landing
                           here is a disagreement worth reporting rather than a
                           silently shorter feed.

    Returns:
        Pretty-printed RSS XML string.
    """
    if manifest is None:
        manifest = {}

    if ep_sizes is None:
        ep_sizes = {}

    # Resolve best artwork: explicit channel thumbnail → first episode thumbnail
    artwork_url = channel_thumbnail or (episodes[0].thumbnail if episodes else "")

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")

    suffix = settings.get("FEED_TITLE_SUFFIX")
    ET.SubElement(channel, "title").text = xml_safe(podcast.name + suffix)
    ET.SubElement(channel, "link").text = xml_safe(podcast.url)
    ET.SubElement(channel, "description").text = xml_safe(podcast.description or podcast.name)
    ET.SubElement(channel, f"{{{ITUNES_NS}}}summary").text = xml_safe(podcast.description or podcast.name)
    ET.SubElement(channel, "language").text = xml_safe(language)
    ET.SubElement(channel, "generator").text = "PodcastDrive"
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(datetime.now(UTC))

    # Standard RSS 2.0 <image> block (required by many non-iTunes podcast apps)
    if artwork_url:
        rss_image = ET.SubElement(channel, "image")
        ET.SubElement(rss_image, "url").text = xml_safe(artwork_url)
        ET.SubElement(rss_image, "title").text = xml_safe(podcast.name + suffix)
        ET.SubElement(rss_image, "link").text = xml_safe(podcast.url)

    ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = xml_safe(podcast.name)
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "no"

    subtitle = settings.get("FEED_SUBTITLE")
    if subtitle:
        ET.SubElement(channel, f"{{{ITUNES_NS}}}subtitle").text = xml_safe(subtitle)

    # iTunes channel artwork
    if artwork_url:
        img_el = ET.SubElement(channel, f"{{{ITUNES_NS}}}image")
        img_el.set("href", xml_safe(artwork_url))

    ep_ad_suffix = " ✂️"

    for ep, ep_id in zip(episodes, episode_ids, strict=True):
        size = ep_sizes.get(ep_id)
        if not isinstance(size, int) or size <= 0:
            # <enclosure length="0"> makes players abort or mis-seek the
            # download, so an episode with no trustworthy size is left out of
            # this build instead.  The caller reports the omission and the next
            # run republishes it once the size is known.
            logger.error(
                "[PodcastSync] Omitting %s from feed.xml — no usable enclosure size (%r)",
                ep_id,
                size,
            )
            if omitted_ids is not None:
                omitted_ids.append(ep_id)
            continue

        item = ET.SubElement(channel, "item")
        title = ep.title
        if manifest.get(ep_id, {}).get("ads_removed"):
            title += ep_ad_suffix
        ET.SubElement(item, "title").text = xml_safe(title)

        guid_el = ET.SubElement(item, "guid")
        guid_el.set("isPermaLink", "false")
        guid_el.text = xml_safe(ep.guid)

        cf_url = f"{cloudfront_base}/{slug}/episodes/{published_filename(ep_id, manifest)}"
        enc = ET.SubElement(item, "enclosure")
        enc.set("url", cf_url)
        enc.set("length", str(size))
        enc.set("type", "audio/mpeg")

        ET.SubElement(item, "pubDate").text = format_datetime(ep.pub_date)
        ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = format_duration(ep.duration)
        ET.SubElement(item, f"{{{ITUNES_NS}}}explicit").text = "no"

        # Episode description: prefer AI summary from manifest
        desc = manifest.get(ep_id, {}).get("summary") or ep.title
        ET.SubElement(item, "description").text = xml_safe(desc)

        # Per-episode artwork (falls back to channel artwork if episode has none)
        ep_thumbnail = ep.thumbnail or artwork_url
        if ep_thumbnail:
            ep_img = ET.SubElement(item, f"{{{ITUNES_NS}}}image")
            ep_img.set("href", xml_safe(ep_thumbnail))

    return serialize_feed(rss)


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------


def process_podcast_feed(
    podcast: PodcastConfig,
    provider=None,
    dry_run: bool = False,
) -> dict:
    """Process a single RSS podcast: download new episodes, remove ads, upload, generate feed.

    Steps:
      1. If the URL is an Apple Podcasts link, resolve it to the real RSS feed URL
         and write it back to Notion (via *provider*) so subsequent runs skip lookup.
      2. Fetch and parse the RSS feed, filtering by ``max_age_days``.
      3. Diff against existing S3 episodes (by episode ID).
      4. For each new episode: download MP3 → remove ads → upload to S3.
      5. Rebuild and upload ``feed.xml``.
      6. Update Notion status / last-run.

    Args:
        podcast:  Podcast configuration (source must be ``"Podcast"``).
        provider: Config provider instance; used for Notion write-back.
                  Must expose ``update_url(podcast, url)`` if URL resolution
                  is needed.  ``None`` disables all write-back.
        dry_run:  When ``True``, perform all read-only steps and log what
                  *would* happen but skip downloads, S3 writes, and Notion updates.

    Returns:
        dict with keys ``slug``, ``new_episodes``, ``skipped`` and ``failed``,
        plus the publication state the orchestrator and notifier read:
        ``failed`` counts episode failures *and* a publication fault (feed not
        uploaded, manifest not saved, episode omitted for lack of a size), so a
        run whose output never reached listeners is never reported as healthy.
        ``splice_failed`` covers this run's splice failures plus the episodes
        that have exhausted their retries and remain unpublished;
        ``splice_exhausted_reasons`` carries their last failure reason.
    """
    bucket = settings.get("S3_BUCKET")
    if not bucket:
        raise ValueError("S3_BUCKET environment variable must be set")
    cloudfront_base = settings.get("CLOUDFRONT_BASE")
    if not cloudfront_base:
        raise ValueError("CLOUDFRONT_BASE environment variable must be set")

    max_age_days = podcast.max_age_days
    if max_age_days is None:
        max_age_days = settings.get("MAX_AGE_DAYS", default=0) or None

    max_episodes = podcast.max_downloads
    if max_episodes is None:
        max_episodes = settings.get("PODCAST_MAX_EPISODES")

    slug = podcast_slug(podcast.name)
    tmp_dir = tempfile.mkdtemp(prefix=f"podcast-{slug}-")
    _run_start = time.monotonic()

    logger.info(
        "[PodcastSync] Starting '%s' (slug=%s, max_episodes=%s, max_age_days=%s, dry_run=%s)",
        podcast.name,
        slug,
        max_episodes,
        max_age_days,
        dry_run,
    )

    try:
        # ------------------------------------------------------------------
        # Step 1: Resolve feed URL
        #   1a. No URL → search iTunes by podcast name
        #   1b. Apple Podcasts / iTunes URL → resolve to real RSS feed via lookup
        # ------------------------------------------------------------------
        feed_url = podcast.url

        if not feed_url:
            # No URL configured — search iTunes by podcast name
            logger.info("[PodcastSync] No URL for '%s' — searching iTunes by name", podcast.name)
            discovered = search_feed_url_by_name(podcast.name)
            if not discovered:
                logger.error(
                    "[PodcastSync] Could not discover RSS feed for '%s' — skipping",
                    podcast.name,
                )
                return {"slug": slug, "new_episodes": 0, "skipped": 0, "failed": 0}
            feed_url = discovered
            # Write the discovered URL back to Notion so future runs skip search
            if not dry_run and provider and hasattr(provider, "update_url") and podcast.url != feed_url:
                provider.update_url(podcast, feed_url)
                podcast.url = feed_url
            logger.info("[PodcastSync] Discovered feed URL: %s", feed_url)

        elif is_apple_podcasts_url(feed_url):
            resolved = resolve_feed_url(feed_url)
            if resolved != feed_url:
                logger.info("[PodcastSync] Resolved Apple Podcasts URL → %s", resolved)
                if not dry_run and provider and hasattr(provider, "update_url"):
                    provider.update_url(podcast, resolved)
                    podcast.url = resolved  # update in-memory for this run
                feed_url = resolved

        # ------------------------------------------------------------------
        # Step 2: Fetch and parse RSS feed (parse once, filter in Python)
        # ------------------------------------------------------------------
        logger.info("[PodcastSync] Fetching RSS feed: %s", feed_url)
        feed_xml = fetch_feed_xml(feed_url)
        all_feed_episodes = parse_episodes(feed_xml, max_age_days=None)
        if max_age_days is not None:
            from datetime import timedelta

            cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
            episodes = [ep for ep in all_feed_episodes if ep.pub_date >= cutoff]
        else:
            episodes = all_feed_episodes
        logger.info(
            "[PodcastSync] Feed has %d episodes (after age filter, %d total)", len(episodes), len(all_feed_episodes)
        )

        if not episodes:
            logger.info("[PodcastSync] No episodes to process for '%s'", podcast.name)
            return {"slug": slug, "new_episodes": 0, "skipped": 0, "failed": 0}

        # ------------------------------------------------------------------
        # Step 3: Diff against S3
        # ------------------------------------------------------------------
        s3 = S3Manager(bucket=bucket, playlist_id=slug)
        existing_ids = s3.list_existing_episodes()
        logger.info("[PodcastSync] S3 has %d existing episodes", len(existing_ids))

        # Load manifest to check for splice failures that need reprocessing.
        # Retries are capped at MAX_SPLICE_RETRIES (default 3) to avoid downloading
        # and transcribing a persistently-broken episode on every run indefinitely.
        # An unreadable manifest is fail-closed: the splice counters and sizes it
        # holds are the only record of what has already been published, so
        # continuing would re-download exhausted episodes and then overwrite the
        # real manifest with a blank one.  Already-published episodes and
        # feed.xml are left untouched, and the orchestrator keeps the remaining
        # sources running.
        try:
            manifest = s3.load_manifest()
        except ManifestUnavailableError as exc:
            logger.error(
                "[PodcastSync] Manifest unreadable for '%s': %s — aborting this podcast "
                "without touching S3; already-published episodes and feed.xml stay as they are",
                podcast.name,
                exc,
            )
            if provider:
                with contextlib.suppress(Exception):
                    provider.update_status(podcast, "Failed")
            return {
                "slug": slug,
                "new_episodes": 0,
                "skipped": 0,
                "failed": 1,
                "splice_failed": 0,
                "manifest_failed": True,
                "manifest_error": str(exc),
            }

        _max_splice_retries = settings.get("MAX_SPLICE_RETRIES")

        # One-shot recovery: once the root cause of a splice crash is fixed (e.g.
        # a stable FFMPEG_BIN is pinned), operators set SPLICE_RESET_EXHAUSTED=true
        # for a single run to clear the lifetime counter on abandoned episodes so
        # they are re-queued instead of staying permanently unpublished.
        if settings.get("SPLICE_RESET_EXHAUSTED"):
            _reset_ids = [
                k
                for k, v in manifest.items()
                if isinstance(v, dict)
                and v.get("splice_failed")
                and v.get("splice_failed_count", 0) >= _max_splice_retries
            ]
            if _reset_ids:
                for k in _reset_ids:
                    manifest[k]["splice_failed_count"] = 0
                logger.warning(
                    "[PodcastSync] SPLICE_RESET_EXHAUSTED is set — reset splice_failed_count "
                    "for %d exhausted episode(s) in '%s' so they will be retried: %s",
                    len(_reset_ids),
                    podcast.name,
                    sorted(_reset_ids),
                )

        splice_retry_ids = {
            k
            for k, v in manifest.items()
            if isinstance(v, dict) and v.get("splice_failed") and v.get("splice_failed_count", 0) < _max_splice_retries
        }
        _splice_exhausted = {
            k
            for k, v in manifest.items()
            if isinstance(v, dict) and v.get("splice_failed") and v.get("splice_failed_count", 0) >= _max_splice_retries
        }
        splice_retry_ids = _reconcile_rotated_splice_retries(
            manifest, all_feed_episodes, splice_retry_ids, existing_ids, podcast.name
        )
        if splice_retry_ids:
            logger.info(
                "[PodcastSync] %d episode(s) marked for splice retry: %s",
                len(splice_retry_ids),
                splice_retry_ids,
            )
        # Exhausted episodes stay unpublished by design (never ship an
        # ad-bearing original).  They must therefore keep being reported every
        # run, with the reason of the last failure, until someone intervenes --
        # the counters are read here, never reset (except by SPLICE_RESET_EXHAUSTED).
        splice_exhausted_reasons = {
            eid: manifest.get(eid, {}).get("fail_reason", "") or "unknown" for eid in sorted(_splice_exhausted)
        }
        if _splice_exhausted:
            # Collapse what used to be one ERROR line per exhausted episode (hundreds
            # per run for a large backlog, drowning genuinely new failures) into a
            # single actionable ERROR summary — distinct failure reasons are listed
            # once, with full per-episode detail available at DEBUG.
            _distinct_reasons = sorted(set(splice_exhausted_reasons.values()))
            logger.error(
                "[PodcastSync] %d episode(s) have exhausted splice retries (%d/%d) in '%s' and stay "
                "unpublished — set SPLICE_RESET_EXHAUSTED=true after fixing ffmpeg to retry them. "
                "Reasons: %s. IDs: %s",
                len(_splice_exhausted),
                _max_splice_retries,
                _max_splice_retries,
                podcast.name,
                "; ".join(_distinct_reasons),
                sorted(_splice_exhausted),
            )
            for eid, reason in splice_exhausted_reasons.items():
                logger.debug(
                    "[PodcastSync] %s exhausted splice retries (%d/%d, cdn=%s) — last failure: %s",
                    eid,
                    manifest.get(eid, {}).get("splice_failed_count", 0),
                    _max_splice_retries,
                    manifest.get(eid, {}).get("cdn", "unknown"),
                    reason,
                )

        # Splice-retry episodes may have aged out of the feed window while the
        # splice step was broken (e.g. a crashing ffmpeg).  They are known pending
        # work -- within the age window when first queued -- so re-admit them from
        # the full feed regardless of age.  Otherwise they are stranded forever:
        # splice_failed in the manifest, but stripped out by the age filter above
        # before the retry logic can ever re-attempt them.
        if splice_retry_ids:
            _present = {episode_id_from_guid(ep.guid) for ep in episodes}
            _readmit = [
                ep
                for ep in all_feed_episodes
                if episode_id_from_guid(ep.guid) in splice_retry_ids and episode_id_from_guid(ep.guid) not in _present
            ]
            if _readmit:
                logger.info(
                    "[PodcastSync] Re-admitting %d aged-out splice-retry episode(s) past the %s-day age filter: %s",
                    len(_readmit),
                    max_age_days,
                    sorted(episode_id_from_guid(ep.guid) for ep in _readmit),
                )
                episodes = list(episodes) + _readmit

        # Re-check only the newest two published episodes per podcast. A stored
        # successful no-ads check is complete too; failures remain retryable.
        retry_enabled = settings.get("REMOVE_ADS") and not settings.get("REMOVE_ADS_DRY_RUN")
        recent_repair_ids: set[str] = set()
        if retry_enabled and not dry_run:
            recent_existing = sorted(
                (ep for ep in all_feed_episodes if episode_id_from_guid(ep.guid) in existing_ids),
                key=lambda ep: (ep.pub_date, episode_id_from_guid(ep.guid)),
                reverse=True,
            )
            unchecked_ids = [
                episode_id_from_guid(ep.guid)
                for ep in recent_existing
                if episode_id_from_guid(ep.guid) not in splice_retry_ids
                and not _rejected_as_too_long(manifest.get(episode_id_from_guid(ep.guid)))
                and not (
                    isinstance(manifest.get(episode_id_from_guid(ep.guid)), dict)
                    and (
                        manifest[episode_id_from_guid(ep.guid)].get("ads_removed") is True
                        or (
                            manifest[episode_id_from_guid(ep.guid)].get("ad_removal_checked") is True
                            # Older runs marked fallback-published originals as
                            # checked; their ads are still in the published audio.
                            and manifest[episode_id_from_guid(ep.guid)].get("ad_removal_failed") is not True
                        )
                    )
                )
            ]
            # Limit unchecked published episodes to the latest two; splice-failed
            # episodes continue through their existing bounded retry mechanism.
            recent_repair_ids = set(unchecked_ids[:2])
            if recent_repair_ids:
                logger.info("[PodcastSync] Recent episodes queued for ad-removal retry: %s", sorted(recent_repair_ids))

        # Build (episode, episode_id) pairs for candidates. The new-episode cap
        # remains separate from bounded retries of already-published episodes.
        candidates: list[tuple[EpisodeMeta, str]] = []
        skipped = 0
        new_count = 0
        for ep in episodes:
            ep_id = episode_id_from_guid(ep.guid)
            if ep_id in _splice_exhausted and ep_id not in recent_repair_ids:
                logger.warning(
                    "[PodcastSync] Skipping %s permanently — splice failed %d time(s), "
                    "reached MAX_SPLICE_RETRIES=%d; manual intervention required",
                    ep_id,
                    manifest.get(ep_id, {}).get("splice_failed_count", 0),
                    _max_splice_retries,
                )
                skipped += 1
                continue

            is_retry = ep_id in splice_retry_ids or ep_id in recent_repair_ids
            if ep_id in existing_ids and not is_retry:
                skipped += 1
                logger.debug("[PodcastSync] Already in S3, skipping: %s", ep_id)
                continue
            if not is_retry and new_count >= max_episodes:
                skipped += 1
                continue
            if is_retry:
                logger.info("[PodcastSync] Re-queuing %s for ad-removal retry", ep_id)
            else:
                new_count += 1
            candidates.append((ep, ep_id))

        logger.info(
            "[PodcastSync] %d new candidates (skipped %d already in S3)",
            len(candidates),
            skipped,
        )

        if dry_run:
            for ep, ep_id in candidates:
                logger.info("[DRY-RUN] Would download + upload: %s (%s)", ep.title, ep_id)
            return {
                "slug": slug,
                "new_episodes": len(candidates),
                "skipped": skipped,
                "failed": 0,
                "splice_failed": len(_splice_exhausted),
                "splice_failed_this_run": 0,
                "splice_exhausted": len(_splice_exhausted),
                "splice_exhausted_ids": sorted(_splice_exhausted),
                "splice_exhausted_reasons": splice_exhausted_reasons,
            }

        # ------------------------------------------------------------------
        # Step 4: Download → remove ads → upload
        # Episodes are processed in a thread pool (PODCAST_EPISODE_WORKERS).
        # Workers are IO-bound (download, Transcribe, Bedrock) so even workers=3
        # yields significant throughput gains with minimal resource cost.
        # Manifest updates are serialised with a lock.
        # ------------------------------------------------------------------
        manifest_lock = threading.Lock()

        new_count = 0
        failed_count = 0
        uploaded_pairs: list[tuple[EpisodeMeta, str]] = []

        age_days = max_age_days if max_age_days else 30

        def _held_for_ffmpeg(ep: EpisodeMeta, ep_id: str, cdn: str, reason: str) -> dict:
            return {
                "ok": True,
                "ep": ep,
                "ep_id": ep_id,
                "uploaded": False,
                "held_for_ffmpeg": True,
                "fail_reason": f"{FFMPEG_CRASHED}: {reason}",
                "cdn": cdn,
            }

        def _process_episode(ep: EpisodeMeta, ep_id: str) -> dict:
            """Download, clean, and upload one episode.  Returns a result dict."""
            thread_s3 = S3Manager(bucket=bucket, playlist_id=slug)
            # Each attempt re-downloads from the CDN so a transiently corrupt
            # SSAI-stitched file (different bytes per request) doesn't block
            # the episode permanently.  Both the transcript AND ad-segment
            # caches (keyed by ep_id, independent of file bytes) are left
            # intact across attempts -- a retry only re-pays download +
            # ffprobe-validate + splice cost.  Transcribe + Bedrock detection
            # run at most once per episode, even across separate cron runs
            # (remove_ads() itself checks the ad-segment cache and skips
            # straight to splicing when present) -- this is what decouples
            # splice reliability from the expensive detection pipeline.
            cdn = detect_cdn(ep.url)
            _splice_max_attempts = _splice_attempts_for_cdn(cdn)

            crash_reason = ad_remover.ffmpeg_crash_reason()
            if crash_reason:
                return _held_for_ffmpeg(ep, ep_id, cdn, crash_reason)

            original_path: str | None = None
            cleaned_path: str | None = None
            ad_segments: list = []
            summary = ""
            splice_failed = False
            download_validation_failed = False
            fail_reason = ""
            ad_removal_failed = False
            ffmpeg_crashed = False

            try:
                for attempt in range(1, _splice_max_attempts + 1):
                    download_validation_failed = False
                    splice_failed = False
                    ad_removal_failed = False
                    fail_reason = ""
                    if attempt > 1:
                        logger.info(
                            "[PodcastSync] Retrying with fresh download for %s (attempt %d/%d, cdn=%s)",
                            ep_id,
                            attempt,
                            _splice_max_attempts,
                            cdn,
                        )
                        if original_path and os.path.exists(original_path):
                            with contextlib.suppress(OSError):
                                os.remove(original_path)

                    original_path = download_episode(ep.url, ep_id, tmp_dir)

                    # ffprobe pre-flight: catch a corrupt/truncated SSAI-stitched
                    # fetch before paying for Transcribe + Bedrock.
                    is_valid, invalid_reason = validate_audio_file(original_path)
                    if not is_valid:
                        download_validation_failed = True
                        fail_reason = f"download validation failed: {invalid_reason}"
                        logger.warning(
                            "[PodcastSync] Downloaded file failed ffprobe validation for %s "
                            "on attempt %d/%d (cdn=%s): %s%s",
                            ep_id,
                            attempt,
                            _splice_max_attempts,
                            cdn,
                            invalid_reason,
                            " — will retry with fresh download"
                            if attempt < _splice_max_attempts
                            else " — all attempts exhausted",
                        )
                        continue  # skip Transcribe/Bedrock entirely — retry download

                    logger.info(
                        "[PodcastSync] Running ad removal for %s (attempt %d/%d, cdn=%s)",
                        ep_id,
                        attempt,
                        _splice_max_attempts,
                        cdn,
                    )
                    try:
                        cleaned_path, ad_segments, summary = remove_ads(
                            original_path,
                            ep_id,
                            tmp_dir,
                            ad_hints=podcast.ad_hints,
                            trim_music_intro=podcast.trim_music_intro,
                            trim_music_outro=podcast.trim_music_outro,
                            min_music_intro_secs=podcast.min_music_intro_secs,
                            min_music_outro_secs=podcast.min_music_outro_secs,
                            episode_title=ep.title,
                            duration_secs=ep.duration,
                            cache_namespace=slug,
                        )
                    except Exception as exc:
                        if not os.path.isfile(original_path) or os.path.getsize(original_path) <= 0:
                            raise
                        cleaned_path = original_path
                        ad_segments = []
                        summary = ""
                        error_code = "REMOVE_ADS_EXCEPTION"
                        fail_reason = f"{error_code}: {type(exc).__name__}: {exc}"
                        if attempt < _splice_max_attempts:
                            logger.warning(
                                "[PodcastSync] Ad removal raised for %s on attempt %d/%d (%s) — retrying",
                                ep_id,
                                attempt,
                                _splice_max_attempts,
                                fail_reason,
                            )
                            continue
                        ad_removal_failed = True
                        logger.exception(
                            "[PodcastSync] Ad removal raised for %s after %d attempt(s); "
                            "publishing validated original without the ad-removed suffix",
                            ep_id,
                            attempt,
                        )
                        break

                    splice_failed = bool(ad_segments) and cleaned_path == original_path
                    error_code = summary if summary in REMOVE_ADS_ERROR_CODES else ""
                    if error_code == FFMPEG_CRASHED and cleaned_path == original_path:
                        # Host fault: fresh downloads cannot help and publishing
                        # the original would ship its ads.
                        ffmpeg_crashed = True
                        break
                    if cleaned_path != original_path and error_code:
                        # Do not discard a valid cleaned output merely because
                        # summary generation failed afterwards.
                        logger.warning(
                            "[PodcastSync] Ad-removal stage returned %s after producing cleaned output for %s; "
                            "publishing the cleaned output",
                            error_code,
                            ep_id,
                        )
                        summary = ""
                        error_code = ""
                    if splice_failed or error_code:
                        fail_reason = (
                            f"{error_code}: {len(ad_segments)} ad segment(s) detected"
                            if error_code
                            else f"splice failed ({len(ad_segments)} ads detected; original returned)"
                        )
                        if splice_failed and attempt < _splice_max_attempts:
                            logger.warning(
                                "[PodcastSync] Splice failed for %s on attempt %d/%d (cdn=%s, reason=%s) "
                                "— retrying with a fresh download",
                                ep_id,
                                attempt,
                                _splice_max_attempts,
                                cdn,
                                fail_reason,
                            )
                            continue

                        # The original passed validation before ad removal. Keep it
                        # as the safe publication fallback after the final retry.
                        ad_removal_failed = True
                        cleaned_path = original_path
                        logger.error(
                            "[PodcastSync] Ad removal failed for %s after %d attempt(s) (cdn=%s, reason=%s) "
                            "— publishing the validated original without the ad-removed suffix",
                            ep_id,
                            attempt,
                            cdn,
                            fail_reason,
                        )
                        break

                    break  # success — exit retry loop

                if ffmpeg_crashed:
                    for path in (original_path, cleaned_path):
                        if path and os.path.exists(path):
                            with contextlib.suppress(OSError):
                                os.remove(path)
                    return _held_for_ffmpeg(
                        ep, ep_id, cdn, ad_remover.ffmpeg_crash_reason() or "ffmpeg crashed during splice"
                    )

                if download_validation_failed:
                    ad_removal_failed = False
                    splice_failed = False
                if download_validation_failed and not ad_removal_failed:
                    # Exhausted download validation retries have no safe original
                    # to publish, so do not upload their last invalid bytes.
                    if original_path and os.path.exists(original_path):
                        with contextlib.suppress(OSError):
                            os.remove(original_path)
                    return {
                        "ok": True,
                        "ep": ep,
                        "ep_id": ep_id,
                        "uploaded": False,
                        "download_validation_failed": True,
                        "ads_detected": len(ad_segments),
                        "cdn": cdn,
                        "fail_reason": fail_reason,
                    }

                # A repair must never downgrade an already-published episode.
                # If this retry did not actually splice detected ads, retain the
                # current S3 object and its manifest state unchanged.
                is_repair = ep_id in existing_ids
                retry_proved_clean = bool(ad_segments) and cleaned_path != original_path and not ad_removal_failed
                repair_failed = ep_id in recent_repair_ids and (
                    ad_removal_failed or (bool(ad_segments) and not retry_proved_clean)
                )
                if is_repair and repair_failed:
                    # A failed detection/removal pass must never downgrade an
                    # already-published episode. Keep it for retry next run.
                    fail_reason = fail_reason or "ad removal failed"
                    logger.warning(
                        "[PodcastSync] Repair of %s did not prove ads removed; preserving the published object",
                        ep_id,
                    )
                    for path in (original_path, cleaned_path):
                        if path and os.path.exists(path):
                            with contextlib.suppress(OSError):
                                os.remove(path)
                    return {
                        "ok": True,
                        "ep": ep,
                        "ep_id": ep_id,
                        "uploaded": False,
                        "repair_failed": True,
                        "fail_reason": fail_reason,
                        "cdn": cdn,
                    }

                if cleaned_path is None:
                    raise RuntimeError(f"No audio file was produced for {ep_id}")

                # Evaluate ad removal quality on the cleaned file (opt-in via env var)
                if cleaned_path != original_path:
                    try:
                        from ad_evaluator import evaluate_ad_removal

                        evaluate_ad_removal(
                            cleaned_mp3=cleaned_path,
                            episode_id=ep_id,
                            slug=slug,
                            original_ad_segments=ad_segments,
                        )
                    except Exception as eval_exc:
                        logger.warning("[PodcastSync] Ad evaluation failed for %s: %s", ep_id, eval_exc)

                # Clean up the original if ad removal produced a separate file
                if cleaned_path != original_path and original_path and os.path.exists(original_path):
                    os.remove(original_path)

                # Record the exact positive byte length before upload.  Publishing
                # first and discovering an unreadable/empty local file afterwards
                # would leave an S3 object with an unusable feed entry.
                file_size = os.path.getsize(cleaned_path)
                if file_size <= 0:
                    raise OSError(f"{cleaned_path} is empty — refusing to publish it")

                # Repaired audio goes to a new object name rather than over the
                # published one: the CDN keeps serving a path whose bytes never
                # change, and the feed points listeners at the new path.
                revision = published_revision(manifest, ep_id) + 1 if is_repair else 0
                logger.info("[PodcastSync] Uploading %s to S3", ep_id)
                thread_s3.upload_episode(cleaned_path, ep_id, age_days, revision=revision)

                if cleaned_path and os.path.exists(cleaned_path):
                    os.remove(cleaned_path)

                logger.info("[PodcastSync] Done: %s", ep_id)
                ads_removed = bool(ad_segments) and cleaned_path != original_path and not ad_removal_failed
                ad_removal_checked = not repair_failed and not ad_removal_failed
                return {
                    "ok": True,
                    "ep": ep,
                    "ep_id": ep_id,
                    "uploaded": True,
                    "file_size": file_size,
                    "revision": revision,
                    "summary": summary,
                    "ads_removed": ads_removed,
                    "ad_removal_checked": ad_removal_checked,
                    "splice_failed": False,
                    "ad_removal_failed": ad_removal_failed,
                    "fail_reason": fail_reason,
                    "cdn": cdn,
                }

            except Exception as exc:
                logger.error("[PodcastSync] Failed %s: %s", ep_id, exc)
                for p in (original_path, cleaned_path):
                    if p and os.path.exists(p):
                        with contextlib.suppress(OSError):
                            os.remove(p)
                return {"ok": False, "ep_id": ep_id, "error": exc}

        workers = settings.get("PODCAST_EPISODE_WORKERS")
        workers = max(1, min(workers, len(candidates)))  # clamp to [1, n_candidates]
        logger.info("[PodcastSync] Processing %d candidate(s) with %d worker(s)", len(candidates), workers)

        splice_failed_this_run = 0
        ad_removal_failed_this_run = 0
        repairs_succeeded = 0
        repairs_failed = 0

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                # carry_scope: worker threads do not inherit the caller's
                # thread-local tags, so episode events had podcast=null.
                pool.submit(
                    run_events.carry_scope(_record_episode),
                    slug,
                    ep_id,
                    detect_cdn(ep.url),
                    lambda e=ep, i=ep_id: _process_episode(e, i),
                ): (ep, ep_id)
                for ep, ep_id in candidates
            }
            for future in as_completed(futures):
                result = future.result()
                if result["ok"] and result.get("uploaded", True):
                    # Episode successfully cleaned and uploaded
                    with manifest_lock:
                        ep, ep_id = result["ep"], result["ep_id"]
                        _prev_entry = manifest.get(ep_id, {})
                        _prev_fail_count = _prev_entry.get("splice_failed_count", 0)
                        if ep_id in recent_repair_ids:
                            repairs_succeeded += 1
                        manifest[ep_id] = {
                            **{
                                k: v
                                for k, v in _prev_entry.items()
                                if k
                                not in {
                                    "size",
                                    "title",
                                    "guid",
                                    "pub_date",
                                    "duration",
                                    "ads_removed",
                                    "ad_removal_checked",
                                    "splice_failed",
                                    "ad_removal_failed",
                                    "splice_failed_count",
                                    "cdn",
                                    "ad_removal_fail_reason",
                                    REVISION_FIELD,
                                }
                            },
                            "size": result["file_size"],
                            "title": ep.title,
                            "guid": ep.guid,
                            "pub_date": ep.pub_date.isoformat(),
                            "duration": ep.duration,
                            "ads_removed": result.get("ads_removed", False),
                            "ad_removal_checked": result.get("ad_removal_checked", False),
                            "splice_failed": False,
                            "ad_removal_failed": bool(result.get("ad_removal_failed", False)),
                            # Preserve historical count so the exhaustion cap still works
                            "splice_failed_count": _prev_fail_count,
                            "cdn": result.get("cdn", "unknown"),
                            REVISION_FIELD: result.get("revision", 0),
                        }
                        if result.get("ad_removal_failed"):
                            manifest[ep_id]["ad_removal_fail_reason"] = result.get("fail_reason", "")
                            ad_removal_failed_this_run += 1
                        else:
                            manifest[ep_id].pop("ad_removal_fail_reason", None)
                        if result.get("summary") and result["summary"] not in REMOVE_ADS_ERROR_CODES:
                            manifest[ep_id]["summary"] = result["summary"]
                        new_count += 1
                        uploaded_pairs.append((ep, ep_id))
                elif result.get("repair_failed"):
                    with manifest_lock:
                        repairs_failed += 1
                        ep_id = result["ep_id"]
                        # Keep the published manifest data intact, including the
                        # last-attempt diagnostics for the next bounded retry.
                        repair_entry = manifest.setdefault(ep_id, {})
                        repair_entry.update(
                            {
                                "repair_last_attempt_at": datetime.now(UTC).isoformat(),
                                "repair_last_attempt_result": result.get("fail_reason", "ad removal failed"),
                            }
                        )
                        repair_entry.setdefault("ads_removed", False)
                        repair_entry["ad_removal_checked"] = False
                        logger.warning(
                            "[PodcastSync] Repair failed for %s; existing publication remains unchanged: %s",
                            ep_id,
                            result.get("fail_reason", "ad removal not confirmed"),
                        )
                elif result["ok"] and result.get("held_for_ffmpeg"):
                    # Not published and not counted toward the lifetime splice
                    # cap: the episode is absent from S3 (or keeps its current
                    # object), so a run on a healthy ffmpeg picks it up again.
                    with manifest_lock:
                        failed_count += 1
                        logger.error(
                            "[PodcastSync] Holding %s unpublished — %s",
                            result["ep_id"],
                            result.get("fail_reason", FFMPEG_CRASHED),
                        )
                elif result["ok"] and result.get("download_validation_failed"):
                    # The downloaded bytes remained invalid after fresh-download
                    # retries, so there is no safe original to publish. Preserve
                    # any prior published manifest metadata without marking a
                    # splice failure or clearing its historical size/ad state.
                    with manifest_lock:
                        failed_count += 1
                        logger.error(
                            "[PodcastSync] Not publishing %s: %s",
                            result["ep_id"],
                            result.get("fail_reason", "download validation failed"),
                        )
                elif result["ok"] and result.get("splice_failed"):
                    # Legacy/unexpected splice failure without an original fallback.
                    # Write attempt count to manifest so the cross-run cap is enforced.
                    # Episode is absent from S3, so the next run naturally re-queues it.
                    with manifest_lock:
                        ep, ep_id = result["ep"], result["ep_id"]
                        _prev_fail_count = manifest.get(ep_id, {}).get("splice_failed_count", 0)
                        manifest[ep_id] = {
                            **{
                                k: v
                                for k, v in manifest.get(ep_id, {}).items()
                                if k not in ("size", "ads_removed", "splice_failed", "splice_failed_count")
                            },
                            "title": ep.title,
                            "guid": ep.guid,
                            "pub_date": ep.pub_date.isoformat(),
                            "duration": ep.duration,
                            "splice_failed": True,
                            "splice_failed_count": _prev_fail_count + 1,
                            "cdn": result.get("cdn", "unknown"),
                            "fail_reason": result.get("fail_reason", ""),
                        }
                        splice_failed_this_run += 1
                else:
                    with manifest_lock:
                        failed_count += 1

        # Persist manifest whenever something changed — uploads or splice-fail count updates
        manifest_save_failed = False
        if (
            new_count > 0 or splice_failed_this_run > 0 or repairs_succeeded > 0 or repairs_failed > 0
        ) and not s3.save_manifest(manifest):
            # The episodes are in S3 but their sizes and splice counters are
            # not, so the run is not healthy: a later feed build would see no
            # size for them and the retry cap would be computed from stale data.
            manifest_save_failed = True
            logger.error(
                "[PodcastSync] Manifest save failed for '%s' — %d uploaded episode(s) are not recorded",
                podcast.name,
                new_count,
            )

        # ------------------------------------------------------------------
        # Step 5: Rebuild feed.xml
        # ------------------------------------------------------------------
        feed_failed = False
        feed_omitted_ids: list[str] = []
        # Rebuild on failures too: a run where every episode failed still has to
        # republish feed.xml, because a previous run may have uploaded episodes
        # and then failed to publish the feed that lists them.
        if (
            new_count > 0
            or skipped > 0
            or failed_count > 0
            or splice_failed_this_run > 0
            or repairs_succeeded > 0
            or repairs_failed > 0
        ):
            # Collect all episodes currently in S3 for the feed
            all_existing_ids = s3.list_existing_episodes()

            # Build id→EpisodeMeta from the FULL (unfiltered) feed (already parsed above)
            id_to_ep: dict[str, EpisodeMeta] = {}
            for ep in all_feed_episodes:
                eid = episode_id_from_guid(ep.guid)
                id_to_ep[eid] = ep

            feed_episodes: list[EpisodeMeta] = []
            feed_ep_ids: list[str] = []
            for eid in sorted(all_existing_ids):
                if eid in id_to_ep:
                    feed_episodes.append(id_to_ep[eid])
                    feed_ep_ids.append(eid)

            # Sort newest-first by pub_date
            pairs = sorted(
                zip(feed_episodes, feed_ep_ids, strict=True),
                key=lambda x: x[0].pub_date,
                reverse=True,
            )
            feed_episodes = [ep for ep, _ in pairs]
            feed_ep_ids = [eid for _, eid in pairs]

            # Use manifest for file sizes (avoids N head_object calls).
            # Fall back to head_object only for episodes missing from manifest.
            ep_sizes: dict[str, int] = {}
            missing_from_manifest: list[str] = []
            for eid in feed_ep_ids:
                cached = manifest.get(eid, {}).get("size") if isinstance(manifest.get(eid), dict) else None
                if isinstance(cached, int) and cached > 0:
                    ep_sizes[eid] = cached
                else:
                    missing_from_manifest.append(eid)

            if missing_from_manifest:
                logger.info(
                    "[PodcastSync] metadata backfill for %d episodes not in manifest",
                    len(missing_from_manifest),
                )
                for eid in missing_from_manifest:
                    s3_key = published_key(slug, eid, manifest)
                    entry: dict = manifest.setdefault(eid, {})

                    # Backfill size via head_object.  A failure must not become
                    # <enclosure length="0">: an episode with no trustworthy size
                    # is omitted from this build and reported as degraded.
                    try:
                        size = s3.get_object_size(s3_key)
                    except Exception as exc:
                        logger.error(
                            "[PodcastSync] Could not read size of %s: %s — omitting from feed.xml",
                            s3_key,
                            exc,
                        )
                        feed_omitted_ids.append(eid)
                    else:
                        if isinstance(size, int) and size > 0:
                            ep_sizes[eid] = size
                            entry["size"] = size
                        else:
                            logger.error(
                                "[PodcastSync] %s reports a non-positive size (%r) — omitting from feed.xml",
                                s3_key,
                                size,
                            )
                            feed_omitted_ids.append(eid)

                    # Backfill episode metadata from the RSS feed (if available)
                    if eid in id_to_ep and not entry.get("title"):
                        ep_meta = id_to_ep[eid]
                        entry.update(
                            {
                                "title": ep_meta.title,
                                "guid": ep_meta.guid,
                                "pub_date": ep_meta.pub_date.isoformat(),
                                "duration": ep_meta.duration,
                            }
                        )
                        logger.debug(
                            "[PodcastSync] Backfilled metadata for %s: %s",
                            eid,
                            ep_meta.title,
                        )

                # Persist the backfilled manifest entries
                if not s3.save_manifest(manifest):
                    manifest_save_failed = True

            if feed_omitted_ids:
                omitted = set(feed_omitted_ids)
                kept = [(ep, eid) for ep, eid in zip(feed_episodes, feed_ep_ids, strict=True) if eid not in omitted]
                feed_episodes = [ep for ep, _ in kept]
                feed_ep_ids = [eid for _, eid in kept]
                logger.error(
                    "[PodcastSync] %d episode(s) omitted from feed.xml for lack of a usable size: %s",
                    len(omitted),
                    sorted(omitted),
                )

            logger.info("[PodcastSync] Generating feed.xml with %d episodes", len(feed_episodes))
            # The episodes and manifest are already uploaded at this point, so a
            # feed-build fault must not propagate: it would abort the run, skip
            # the Notion write-back, and discard the record of everything this
            # run paid Transcribe and Bedrock for.  The next run rebuilds the
            # feed from S3, so degrading to a warning is recoverable.
            try:
                channel_thumbnail = parse_channel_thumbnail(feed_xml)
                builder_omitted: list[str] = []
                xml_content = _build_podcast_feed_xml(
                    podcast,
                    feed_episodes,
                    feed_ep_ids,
                    cloudfront_base,
                    slug,
                    ep_sizes,
                    channel_thumbnail=channel_thumbnail,
                    language=podcast.language,
                    manifest=manifest,
                    omitted_ids=builder_omitted,
                )
                if builder_omitted:
                    # The sizes were prefiltered above, so the builder dropping an
                    # episode means the two disagree: report it instead of
                    # publishing a quietly shorter feed.  Recorded before the
                    # upload so a failed upload cannot also lose the omission.
                    logger.error(
                        "[PodcastSync] feed.xml built without %d prefiltered episode(s) the builder could not size: %s",
                        len(builder_omitted),
                        sorted(builder_omitted),
                    )
                    feed_omitted_ids.extend(builder_omitted)

                s3.upload_feed(xml_content)
                logger.info("[PodcastSync] feed.xml uploaded")
            except Exception as exc:
                feed_failed = True
                logger.error(
                    "[PodcastSync] feed.xml generation failed for '%s': %s — "
                    "%d episode(s) are uploaded and will appear once the feed rebuilds next run",
                    podcast.name,
                    exc,
                    new_count,
                    exc_info=True,
                )

        # A publication fault (feed not uploaded, manifest not recorded, or an
        # episode dropped from the feed for lack of a size) means listeners do
        # not see what this run produced, so it is counted as a failure rather
        # than reported as a healthy run.
        publication_failed = feed_failed or manifest_save_failed or bool(feed_omitted_ids)
        reported_failed = failed_count + (1 if publication_failed else 0)
        # Exhausted episodes are still unpublished, so they keep the source
        # visibly in a splice-failed state until someone intervenes.
        reported_splice_failed = splice_failed_this_run + len(_splice_exhausted)

        # Update Notion status based on this run's outcomes.
        # splice_failed_this_run (not the historical manifest total) decides
        # between Done and Splice Failed so a podcast that previously had a
        # splice failure but succeeded today is not stuck on a stale status.
        if provider:
            if publication_failed or failed_count > 0:
                status = "Failed"
            elif reported_splice_failed > 0:
                status = "Splice Failed"
            elif ad_removal_failed_this_run > 0 or repairs_failed > 0:
                status = "Ad Removal Warning"
            elif repairs_succeeded > 0:
                status = "Repair Succeeded"
            elif new_count > 0:
                status = "Done"
            else:
                status = None
            if status:
                try:
                    provider.update_status(podcast, status)
                except Exception as exc:
                    logger.warning("[PodcastSync] Failed to update Notion status: %s", exc)

        elapsed = time.monotonic() - _run_start
        logger.info(
            "=== PODCAST SUMMARY === slug=%s new=%d skipped=%d failed=%d ad_removal_failed=%d splice_failed=%d "
            "splice_exhausted=%d repairs_succeeded=%d repairs_failed=%d feed_failed=%s "
            "manifest_save_failed=%s feed_omitted=%d elapsed=%.1fs",
            slug,
            new_count,
            skipped,
            reported_failed,
            ad_removal_failed_this_run,
            splice_failed_this_run,
            len(_splice_exhausted),
            repairs_succeeded,
            repairs_failed,
            feed_failed,
            manifest_save_failed,
            len(feed_omitted_ids),
            elapsed,
        )
        return {
            "slug": slug,
            "new_episodes": new_count,
            "skipped": skipped,
            "failed": reported_failed,
            "episodes_failed": failed_count,
            "ad_removal_failed": ad_removal_failed_this_run,
            "repairs_succeeded": repairs_succeeded,
            "repairs_failed": repairs_failed,
            "splice_failed": reported_splice_failed,
            "splice_failed_this_run": splice_failed_this_run,
            "splice_exhausted": len(_splice_exhausted),
            "splice_exhausted_ids": sorted(_splice_exhausted),
            "splice_exhausted_reasons": splice_exhausted_reasons,
            "feed_failed": feed_failed,
            "feed_omitted_ids": sorted(feed_omitted_ids),
            "manifest_failed": manifest_save_failed,
            "elapsed_seconds": round(elapsed, 1),
        }

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.debug("[PodcastSync] Cleaned up tmp dir %s", tmp_dir)
