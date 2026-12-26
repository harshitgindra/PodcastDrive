"""YouTube Playlist to Podcast sync engine.

Orchestrates the full pipeline: extract playlist metadata, diff against
existing S3 state, download new episodes, generate RSS feed, and reconcile.
"""

import logging
import os
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from typing import TypedDict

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
from downloader import MediaForbiddenError, download_and_convert
from episode_object import REVISION_FIELD, published_revision
from extractor import BotDetectedError, ExtractionError, extract_playlist, extract_video_metadata
from models import PlaylistMeta
from rss_generator import build_episode_metadata, generate_rss
from s3_manager import ManifestUnavailableError, S3Manager
from utils import extract_playlist_id, parse_upload_date

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


class ReconcileReport(TypedDict):
    manifest_saved: bool
    feed_failed: bool
    omitted_ids: list[str]


def _title_key(title: str | None) -> str:
    """The normalised title ``build_episode_metadata`` deduplicates the feed on."""
    return (title or "").strip().lower()


def _too_long_to_repair(video, entry: dict | None) -> bool:
    """True when a repair could only repeat a Transcribe rejection for length.

    Whole-file transcription refuses audio over ``TRANSCRIBE_MAX_AUDIO_SECS``,
    so re-downloading such an episode to retry ad removal is pure waste.
    Windowed transcription sends short clips and stays retryable, as does
    everything once the limit is 0. While the limit applies, a recorded
    ``TOO_LONG_FOR_TRANSCRIBE`` failure counts even without a known duration.
    """
    if not whole_file_length_limit_applies(video.duration):
        return False
    entry = entry if isinstance(entry, dict) else {}
    for field in ("ad_removal_fail_reason", "repair_last_attempt_result"):
        if str(entry.get(field) or "").startswith(TOO_LONG_FOR_TRANSCRIBE):
            return True
    return bool(video.duration) and video.duration > settings.get("TRANSCRIBE_MAX_AUDIO_SECS")


def process_playlist(
    playlist_url: str,
    max_downloads: int | None = None,
    max_age_days: int | None = None,
    sleep_between: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Process a single playlist: download new episodes, upload to S3, generate RSS.

    When *dry_run* is ``True`` the function performs all read-only steps
    (playlist extraction, S3 listing, candidate selection) and logs what
    *would* happen, but skips all write operations (download, S3 upload,
    feed generation, reconciliation).  The returned counters reflect the
    planned actions rather than completed ones.

    Args:
        playlist_url: Full YouTube playlist URL.
        max_downloads: Override for max downloads per run (None = use env/default).
        max_age_days: Override for max episode age in days (None = use env/default).
        sleep_between: Override for sleep between downloads (None = use env/default).
        dry_run: If ``True``, no files are downloaded or uploaded and S3 is
                 not modified.

    Returns:
        dict with playlist_id, new_episodes, skipped_old, failed, total_episodes.
    """
    # --- Configuration: per-podcast overrides > env vars > defaults ---
    bucket = settings.get("S3_BUCKET")
    if not bucket:
        raise ValueError("S3_BUCKET environment variable must be set")
    cloudfront_base = settings.get("CLOUDFRONT_BASE")
    if not cloudfront_base:
        raise ValueError("CLOUDFRONT_BASE environment variable must be set")
    if max_downloads is None:
        max_downloads = settings.get("MAX_DOWNLOADS_PER_RUN")
    if max_age_days is None:
        max_age_days = settings.get("MAX_AGE_DAYS")
    if sleep_between is None:
        sleep_between = settings.get("SLEEP_BETWEEN_DOWNLOADS")

    # Ensure int types (Notion returns floats for numbers)
    max_downloads = int(max_downloads)
    max_age_days = int(max_age_days)
    sleep_between = int(sleep_between)

    if sleep_between < 0:
        raise ValueError(
            f"sleep_between must be >= 0, got {sleep_between}. Set SLEEP_BETWEEN_DOWNLOADS=0 to disable sleeping."
        )

    if dry_run:
        logger.info("[DRY-RUN] No files will be downloaded or uploaded.")

    logger.info(
        "[Config] max_downloads=%d  max_age_days=%d  sleep_between=%ds  dry_run=%s",
        max_downloads,
        max_age_days,
        sleep_between,
        dry_run,
    )

    playlist_id = extract_playlist_id(playlist_url)
    s3 = S3Manager(bucket=bucket, playlist_id=playlist_id)
    tmp_dir = tempfile.mkdtemp(prefix=f"podcast-{playlist_id}-")
    _run_start = time.monotonic()

    # An unreadable manifest is fail-closed: it is the only record of the sizes
    # and ad state of what is already published, so this playlist is abandoned
    # before anything is written to S3 instead of being rebuilt from a blank
    # slate.  Reported as a failed result rather than raised, so the caller gets
    # the same shape as every other outcome and the temp dir is cleaned up here.
    try:
        manifest = s3.load_manifest()
    except ManifestUnavailableError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.error(
            "Manifest unreadable for %s: %s — aborting this playlist without touching S3; "
            "already-published episodes and feed.xml stay as they are",
            playlist_id,
            exc,
        )
        return {
            "playlist_id": playlist_id,
            "new_episodes": 0,
            "skipped_old": 0,
            "unavailable": 0,
            "failed": 1,
            "episodes_failed": 0,
            "manifest_failed": True,
            "feed_failed": False,
            "feed_omitted_ids": [],
            "bot_detected": False,
            "total_episodes": 0,
            "elapsed_seconds": round(time.monotonic() - _run_start, 1),
        }

    try:
        # --- Step 1: Flat-extract playlist ---
        logger.info("[Step 1] Extracting playlist for %s", playlist_id)
        playlist_meta, video_entries = extract_playlist(playlist_url)
        logger.info("[Step 1] Playlist has %d videos", len(video_entries))

        # --- Step 2: List existing episodes in S3 ---
        existing_keys = s3.list_existing_episodes()
        logger.info("[Step 2] Found %d existing episodes in S3", len(existing_keys))

        # --- Step 3: Build download and recent-repair candidates ---
        cutoff = datetime.now(UTC) - timedelta(days=max_age_days)
        candidates = []
        new_candidate_count = 0
        skipped_existing = 0
        skipped_no_duration = 0
        skipped_upcoming = 0

        # The feed keeps one episode per normalised title: the highest
        # (upload_date, video_id). A copy that loses that comparison is dropped
        # from the feed, so downloading or repairing it is wasted work.
        feed_title_winner: dict[str, tuple[str, str]] = {}

        def _manifest_date(video_id: str) -> str:
            entry = manifest.get(video_id)
            return str(entry.get("upload_date") or "") if isinstance(entry, dict) else ""

        def _claim_title(video, upload_date: str) -> None:
            key = _title_key(video.title)
            if key:
                rank = (upload_date or "", video.video_id)
                feed_title_winner[key] = max(feed_title_winner.get(key, rank), rank)

        def _feed_drops(video, upload_date: str) -> bool:
            key = _title_key(video.title)
            return bool(key) and feed_title_winner.get(key, ("", "")) > (upload_date or "", video.video_id)

        for v in video_entries:
            if v.video_id in existing_keys:
                _claim_title(v, v.upload_date or _manifest_date(v.video_id))

        _SKIP_STATUSES = {"is_upcoming", "is_live"}
        eligible_entries = []
        for v in video_entries:
            if v.live_status in _SKIP_STATUSES:
                skipped_upcoming += 1
                logger.debug("[Step 3] Skipping %s — live_status=%r", v.video_id, v.live_status)
                continue
            if not v.duration or v.duration <= 0:
                skipped_no_duration += 1
                logger.debug("[Step 3] Skipping %s — no duration (live stream)", v.video_id)
                continue
            eligible_entries.append(v)

        # Re-check at most two latest published episodes that have never had a
        # successful ad-removal check. Failed attempts stay eligible next run.
        retry_enabled = settings.get("REMOVE_ADS") and not settings.get("REMOVE_ADS_DRY_RUN") and not dry_run
        recent_repair_ids = set()
        if retry_enabled:
            manifest = s3.load_manifest()
            published_in_playlist = [v for v in eligible_entries if v.video_id in existing_keys]
            # Flat extraction is newest-first. Stable sorting preserves playlist
            # order when dates are missing or identical.
            recent_published = sorted(
                published_in_playlist,
                key=lambda v: v.upload_date or "",
                reverse=True,
            )
            unchecked_ids = [
                v.video_id
                for v in recent_published
                if not (
                    isinstance(manifest.get(v.video_id), dict)
                    and (
                        manifest[v.video_id].get("ads_removed") is True
                        or (
                            manifest[v.video_id].get("ad_removal_checked") is True
                            and manifest[v.video_id].get("ad_removal_failed") is not True
                        )
                    )
                )
            ]
            too_long = [
                v
                for v in recent_published
                if v.video_id in unchecked_ids and _too_long_to_repair(v, manifest.get(v.video_id))
            ]
            if too_long:
                logger.info(
                    "[Step 3] Not retrying ad removal for %d episode(s) over the %ss Transcribe limit: %s",
                    len(too_long),
                    settings.get("TRANSCRIBE_MAX_AUDIO_SECS"),
                    ", ".join(f"{v.video_id} ({int(v.duration or 0)}s)" for v in too_long),
                )
            feed_dropped = [
                v
                for v in recent_published
                if v.video_id in unchecked_ids and _feed_drops(v, v.upload_date or _manifest_date(v.video_id))
            ]
            if feed_dropped:
                logger.info(
                    "[Step 3] Not retrying ad removal for %d episode(s) the feed drops as duplicate titles: %s",
                    len(feed_dropped),
                    ", ".join(v.video_id for v in feed_dropped),
                )
            excluded = {v.video_id for v in too_long + feed_dropped}
            unchecked_ids = [vid for vid in unchecked_ids if vid not in excluded]
            recent_repair_ids = set(unchecked_ids[:2])
            if recent_repair_ids:
                logger.info("[Step 3] Recent episodes queued for ad-removal retry: %s", sorted(recent_repair_ids))

        # Over-quota new episodes wait here; one takes the slot of a candidate
        # that Step 4 finds is a duplicate title once its metadata arrives.
        spare_candidates = []
        skipped_duplicate = 0
        for v in eligible_entries:
            is_recent_repair = v.video_id in recent_repair_ids
            if v.video_id in existing_keys and not is_recent_repair:
                skipped_existing += 1
                continue
            if not is_recent_repair and v.upload_date and _feed_drops(v, v.upload_date):
                skipped_duplicate += 1
                logger.info(
                    "[Step 3] Skipping %s — a newer episode titled %r is already in the feed, which would drop this copy",
                    v.video_id,
                    v.title,
                )
                run_events.push_scope(feed=playlist_id, episode=v.video_id, cdn="youtube")
                try:
                    run_events.emit(
                        "episode", source="youtube", duration_secs=0.0, outcome="skipped", error_code="DUPLICATE_TITLE"
                    )
                finally:
                    run_events.pop_scope()
                continue
            if not is_recent_repair and new_candidate_count >= max_downloads:
                spare_candidates.append(v)
                continue
            candidates.append(v)
            if not is_recent_repair:
                new_candidate_count += 1

        logger.info(
            "[Step 3] %d candidates to download (skipped %d existing, %d live streams, %d upcoming, "
            "%d duplicate titles)",
            len(candidates),
            skipped_existing,
            skipped_no_duration,
            skipped_upcoming,
            skipped_duplicate,
        )
        for i, c in enumerate(candidates):
            logger.info("[Step 3]   %d. %s (duration=%ss)", i + 1, c.video_id, int(c.duration or 0))

        # --- Step 4: Download, upload, update feed after each ---
        new_count = 0
        skipped_old = 0
        skipped_unavailable = 0
        failed_count = 0
        forbidden_count = 0
        ad_removal_failed_count = 0
        bot_detected = False
        repairs_succeeded = 0
        repairs_failed = 0

        for i, video in enumerate(candidates):
            logger.info(
                "[Step 4] --- Processing %d/%d: %s ---",
                i + 1,
                len(candidates),
                video.video_id,
            )

            ep_outcome: dict = {"outcome": "failed", "error_code": "UNKNOWN"}
            ep_started = time.monotonic()
            run_events.push_scope(feed=playlist_id, episode=video.video_id, cdn="youtube")
            try:
                # Extract full metadata
                logger.info("[Step 4] Extracting metadata for %s", video.video_id)
                meta = extract_video_metadata(video.webpage_url)

                if meta is None:
                    skipped_unavailable += 1
                    ep_outcome = {"outcome": "skipped", "error_code": "UNAVAILABLE"}
                    logger.info(
                        "[Step 4] Skipping %s — video unavailable (deleted/private/region-blocked)",
                        video.video_id,
                    )
                    continue

                if meta:
                    video.upload_date = meta["upload_date"]
                    video.description = meta["description"]
                    video.title = meta.get("title") or video.title
                    if meta.get("thumbnail"):
                        video.thumbnail = meta["thumbnail"]
                    if meta.get("duration"):
                        video.duration = meta["duration"]
                    video.chapters = meta.get("chapters", [])

                    # Skip if video is a future premiere or currently live
                    meta_live_status = meta.get("live_status")
                    if meta_live_status in _SKIP_STATUSES:
                        skipped_upcoming += 1
                        ep_outcome = {"outcome": "skipped", "error_code": "UPCOMING"}
                        logger.info(
                            "[Step 4] Skipping %s — not yet available (live_status=%r)",
                            video.video_id,
                            meta_live_status,
                        )
                        continue

                    # Skip if older than max_age_days
                    pub_date = parse_upload_date(video.upload_date)
                    if pub_date < cutoff:
                        skipped_old += 1
                        ep_outcome = {"outcome": "skipped", "error_code": "TOO_OLD"}
                        logger.info(
                            "[Step 4] Skipping %s — published %s, older than %d days",
                            video.video_id,
                            video.upload_date,
                            max_age_days,
                        )
                        continue

                is_recent_repair = video.video_id in recent_repair_ids
                if not is_recent_repair and _feed_drops(video, video.upload_date):
                    ep_outcome = {"outcome": "skipped", "error_code": "DUPLICATE_TITLE"}
                    logger.info(
                        "[Step 4] Skipping %s — a newer episode titled %r is already in the feed, "
                        "which would drop this copy",
                        video.video_id,
                        video.title,
                    )
                    if spare_candidates:
                        replacement = spare_candidates.pop(0)
                        candidates.append(replacement)
                        logger.info("[Step 4] Giving its download slot to %s", replacement.video_id)
                    continue

                if dry_run:
                    logger.info(
                        "[DRY-RUN] Would download, remove ads, and upload %s: %s",
                        video.video_id,
                        video.title,
                    )
                    new_count += 1
                    ep_outcome = {"outcome": "dry_run", "error_code": None}
                    continue

                crash_reason = ad_remover.ffmpeg_crash_reason()
                if crash_reason:
                    failed_count += 1
                    ep_outcome = {"outcome": "held", "error_code": FFMPEG_CRASHED}
                    logger.error(
                        "[Step 4] Holding %s unpublished — %s: %s", video.video_id, FFMPEG_CRASHED, crash_reason
                    )
                    continue

                # Download audio
                logger.info("[Step 4] Downloading %s: %s", video.video_id, video.title)
                mp3_path = download_and_convert(
                    video.webpage_url,
                    video.video_id,
                    tmp_dir,
                )

                original_mp3 = mp3_path
                # Validate the downloaded original before using it as any fallback.
                # A failed probe means we cannot safely claim it is playable.
                valid_audio, invalid_reason = validate_audio_file(mp3_path)
                if not valid_audio:
                    raise RuntimeError(f"downloaded audio failed validation: {invalid_reason}")

                # Remove ads. If a processing stage returns an error sentinel and
                # keeps the original path, publish that validated original instead.
                logger.info("[Step 4] Running ad removal for %s", video.video_id)
                try:
                    mp3_path, ad_segments, episode_summary = remove_ads(
                        mp3_path,
                        video.video_id,
                        tmp_dir,
                        episode_title=video.title,
                        duration_secs=video.duration,
                        # No cache_namespace: YouTube video ids are already globally
                        # unique, so the flat cache layout cannot collide here.
                    )
                except Exception as exc:
                    if os.path.getsize(original_mp3) <= 0:
                        raise
                    mp3_path = original_mp3
                    ad_segments = []
                    episode_summary = f"REMOVE_ADS_EXCEPTION:{type(exc).__name__}"

                if episode_summary == FFMPEG_CRASHED and mp3_path == original_mp3:
                    # Host fault, not an episode fault: keep the episode out of
                    # S3 (or keep its current object) so a healthy run retries it.
                    failed_count += 1
                    ep_outcome = {"outcome": "held", "error_code": FFMPEG_CRASHED}
                    logger.error("[Step 4] Holding %s unpublished — ffmpeg crashed during splice", video.video_id)
                    if os.path.exists(original_mp3):
                        os.remove(original_mp3)
                    continue

                # A processing sentinel with the original still selected means
                # detection/removal failed. Upload the validated original with no
                # ad-removed title marker; preserve the failure reason in manifest.
                ad_removal_failed = (
                    episode_summary in REMOVE_ADS_ERROR_CODES or episode_summary.startswith("REMOVE_ADS_EXCEPTION:")
                ) and mp3_path == original_mp3
                if ad_removal_failed:
                    logger.error(
                        "[Step 4] Ad removal failed for %s (%s); publishing validated original without suffix",
                        video.video_id,
                        episode_summary,
                    )
                ads_were_removed = bool(ad_segments) and mp3_path != original_mp3 and not ad_removal_failed
                repair_failed = ad_removal_failed or (bool(ad_segments) and mp3_path == original_mp3)
                if is_recent_repair and repair_failed:
                    repairs_failed += 1
                    ep_outcome = {
                        "outcome": "repair_failed",
                        "error_code": "REPAIR_FAILED",
                        "error": (episode_summary if ad_removal_failed else "ads detected but not spliced")[:300],
                    }
                    video_manifest = manifest.setdefault(video.video_id, {})
                    video_manifest["repair_last_attempt_at"] = datetime.now(UTC).isoformat()
                    video_manifest["repair_last_attempt_result"] = episode_summary or "ad removal/splice failed"
                    video_manifest["ad_removal_checked"] = False
                    video_manifest["ad_removal_failed"] = ad_removal_failed
                    if ad_removal_failed:
                        video_manifest["ad_removal_fail_reason"] = episode_summary
                    logger.warning(
                        "[Step 4] Repair of %s failed; keeping current S3 object",
                        video.video_id,
                    )
                    if mp3_path and os.path.exists(mp3_path):
                        os.remove(mp3_path)
                    if original_mp3 != mp3_path and os.path.exists(original_mp3):
                        os.remove(original_mp3)
                    continue
                video_manifest = manifest.setdefault(video.video_id, {})
                video_manifest["ads_removed"] = ads_were_removed
                video_manifest["ad_removal_checked"] = not repair_failed
                video_manifest["ad_removal_failed"] = ad_removal_failed
                video_manifest["splice_failed"] = (
                    bool(ad_segments) and mp3_path == original_mp3 and not ad_removal_failed
                )
                video_manifest["upload_date"] = video.upload_date
                if ad_removal_failed:
                    video_manifest["ad_removal_fail_reason"] = episode_summary
                else:
                    video_manifest.pop("ad_removal_fail_reason", None)
                if episode_summary and episode_summary not in REMOVE_ADS_ERROR_CODES:
                    video_manifest["summary"] = episode_summary

                # Evaluate ad removal quality on the cleaned file (opt-in via env var)
                if mp3_path != original_mp3:
                    try:
                        from ad_evaluator import evaluate_ad_removal

                        evaluate_ad_removal(
                            cleaned_mp3=mp3_path,
                            episode_id=video.video_id,
                            slug=playlist_id,
                            original_ad_segments=ad_segments,
                        )
                    except Exception as eval_exc:
                        logger.warning("[Step 4] Ad evaluation failed for %s: %s", video.video_id, eval_exc)

                # Size is read from the file that is about to be uploaded, so the
                # manifest records exactly what listeners will download.  A stat
                # failure (or an empty file) raises into the per-episode handler
                # below: the episode fails rather than being published with
                # metadata the feed cannot trust.
                file_size = os.path.getsize(mp3_path)
                if file_size <= 0:
                    raise OSError(f"{mp3_path} is empty — refusing to publish it")

                # Repaired audio goes to a new object name rather than over the
                # published one, so the CDN never has to serve a path whose bytes
                # changed underneath it.
                revision = published_revision(manifest, video.video_id) + 1 if is_recent_repair else 0

                # Upload to S3 (lifecycle expiration is set automatically)
                logger.info("[Step 4] Uploading %s to S3", video.video_id)
                s3.upload_episode(mp3_path, video.video_id, max_age_days, revision=revision)
                os.remove(mp3_path)
                manifest[video.video_id]["size"] = file_size
                manifest[video.video_id][REVISION_FIELD] = revision
                if is_recent_repair:
                    # A no-ads result is a completed check; only the marker
                    # indicates an actual successful splice.
                    repairs_succeeded += 1
                if ad_removal_failed:
                    ad_removal_failed_count += 1
                new_count += 1
                _claim_title(video, video.upload_date)
                ep_outcome = {
                    "outcome": "uploaded",
                    "error_code": episode_summary.split(":", 1)[0] if ad_removal_failed else None,
                    "ads_removed": ads_were_removed,
                    "ad_removal_failed": ad_removal_failed,
                    "file_size": file_size,
                }

                logger.info("[Step 4] Done %s (%d downloaded so far)", video.video_id, new_count)

                if sleep_between > 0 and (i + 1) < len(candidates):
                    time.sleep(sleep_between)

            except MediaForbiddenError as exc:
                # YouTube served a media URL it then refused (403). Counted
                # separately from an ordinary failure so the status says why:
                # the format was bound to a GVS PO token no provider here can
                # mint, and no fallback player client could serve the audio.
                failed_count += 1
                forbidden_count += 1
                ep_outcome = {"outcome": "failed", "error_code": "MEDIA_FORBIDDEN", "error": str(exc)[:300]}
                logger.error(
                    "[Step 4] MEDIA FORBIDDEN (403) %s: %s. "
                    "The video exists; YouTube refused every available media URL. "
                    "Try widening YTDLP_FALLBACK_PLAYER_CLIENTS or installing a PO token provider.",
                    video.video_id,
                    exc,
                )

            except ExtractionError as exc:
                failed_count += 1
                ep_outcome = {"outcome": "failed", "error_code": "EXTRACTION_FAILED", "error": str(exc)[:300]}
                logger.error(
                    "[Step 4] EXTRACTION FAILED %s: %s. "
                    "This is an extraction fault, not a missing video — it will be retried next run.",
                    video.video_id,
                    exc,
                )

            except BotDetectedError as bde:
                bot_detected = True
                ep_outcome = {"outcome": "failed", "error_code": "BOT_DETECTED", "error": str(bde)[:300]}
                logger.error(
                    "[Step 4] BOT DETECTION: YouTube is blocking requests. "
                    "All remaining candidates will be skipped. Error: %s",
                    bde,
                )
                break

            except Exception as exc:
                failed_count += 1
                ep_outcome = {"outcome": "failed", "error_code": type(exc).__name__, "error": str(exc)[:300]}
                logger.error("[Step 4] FAILED %s: %s", video.video_id, exc, exc_info=True)

            finally:
                run_events.emit(
                    "episode", source="youtube", duration_secs=round(time.monotonic() - ep_started, 3), **ep_outcome
                )
                run_events.pop_scope()

        logger.info(
            "[Step 4] Download phase complete: %d new, %d skipped (old), %d unavailable, %d failed",
            new_count,
            skipped_old,
            skipped_unavailable,
            failed_count,
        )

        # Persist manifest with ads_removed metadata and published sizes
        manifest_save_failed = False
        if (
            new_count > 0 or repairs_succeeded > 0 or repairs_failed > 0 or (retry_enabled and recent_repair_ids)
        ) and not s3.save_manifest(manifest):
            # The MP3s are in S3 but nothing records their size, so the next feed
            # build has no fallback when a HEAD fails.  Not a healthy run.
            manifest_save_failed = True
            logger.error(
                "[Step 4] Manifest save failed for %s — %d uploaded episode(s) are not recorded",
                playlist_id,
                new_count,
            )

        # --- Step 5: Reconciliation ---
        feed_omitted_ids: list[str] = []
        feed_failed = False
        if dry_run:
            logger.info("[DRY-RUN] Skipping reconciliation and feed upload.")
            final_keys = existing_keys  # use pre-run S3 state for total count
        else:
            logger.info("[Step 5] Starting reconciliation...")
            reconcile_report = _reconcile(
                s3,
                video_entries,
                cloudfront_base,
                playlist_id,
                playlist_meta,
                manifest=manifest,
            )
            if not reconcile_report["manifest_saved"]:
                manifest_save_failed = True
            feed_omitted_ids = reconcile_report["omitted_ids"]
            feed_failed = reconcile_report["feed_failed"]
            final_keys = s3.list_existing_episodes()

        elapsed = time.monotonic() - _run_start
        # Unavailable episodes are silent no-ops, so escalate the summary's log
        # level: a spike there means extraction is degraded, not that the videos
        # actually vanished.
        if bot_detected:
            log_fn = logger.error
        elif skipped_unavailable:
            log_fn = logger.warning
        else:
            log_fn = logger.info
        # A publication fault (manifest not recorded, or an episode dropped from
        # the feed for lack of a size) means listeners do not see what this run
        # produced, so it is reported as a failure rather than as a healthy run.
        publication_failed = feed_failed or manifest_save_failed or bool(feed_omitted_ids)
        reported_failed = failed_count + (1 if publication_failed else 0)

        log_fn(
            "=== SYNC SUMMARY === playlist=%s new=%d skipped_old=%d unavailable=%d failed=%d forbidden=%d "
            "bot_detected=%s manifest_failed=%s feed_failed=%s feed_omitted=%d total_s3=%d elapsed=%.1fs",
            playlist_id,
            new_count,
            skipped_old,
            skipped_unavailable,
            reported_failed,
            forbidden_count,
            bot_detected,
            manifest_save_failed,
            feed_failed,
            len(feed_omitted_ids),
            len(final_keys),
            elapsed,
        )

        return {
            "playlist_id": playlist_id,
            "new_episodes": new_count,
            "skipped_old": skipped_old,
            "unavailable": skipped_unavailable,
            "failed": reported_failed,
            "episodes_failed": failed_count,
            "forbidden": forbidden_count,
            "manifest_failed": manifest_save_failed,
            "feed_failed": feed_failed,
            "feed_omitted_ids": sorted(feed_omitted_ids),
            "bot_detected": bot_detected,
            "ad_removal_failed": ad_removal_failed_count,
            "repairs_succeeded": repairs_succeeded,
            "repairs_failed": repairs_failed,
            "total_episodes": len(final_keys),
            "elapsed_seconds": round(elapsed, 1),
        }

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.info("Cleaned up %s", tmp_dir)


def _rebuild_feed(
    s3: "S3Manager",
    video_entries: list,
    cloudfront_base: str,
    playlist_id: str,
    playlist_meta: PlaylistMeta,
    manifest: dict | None = None,
    existing_keys: set | None = None,
    omitted_ids: list[str] | None = None,
) -> int:
    """Re-list S3, generate and upload feed.xml using metadata already in memory.

    Episodes whose size cannot be established are left out of the feed by
    :func:`build_episode_metadata` and collected in *omitted_ids*, so the caller
    can report the degradation instead of publishing an invalid enclosure.
    """
    final_keys = existing_keys if existing_keys is not None else s3.list_existing_episodes()
    # Build set of video_ids that had ads removed (from manifest)
    ads_removed_ids: set[str] = set()
    if manifest:
        ads_removed_ids = {k for k, v in manifest.items() if isinstance(v, dict) and v.get("ads_removed")}
    if omitted_ids is None:
        omitted_ids = []
    duplicate_ids: list[str] = []
    unlisted_ids: list[str] = []
    episodes = build_episode_metadata(
        video_entries,
        final_keys,
        cloudfront_base,
        playlist_id,
        s3,
        ads_removed_ids=ads_removed_ids,
        manifest=manifest,
        omitted_ids=omitted_ids,
        duplicate_ids=duplicate_ids,
        unlisted_ids=unlisted_ids,
    )
    xml = generate_rss(playlist_meta, episodes, cloudfront_base, playlist_id)
    s3.upload_feed(xml)

    if len(episodes) == 0 and len(final_keys) > 0:
        logger.error(
            "[Feed] EMPTY FEED generated but %d episodes exist in S3 — possible data loss. "
            "Check video_entries extraction and build_episode_metadata.",
            len(final_keys),
        )
    elif len(episodes) != len(final_keys):

        def _ids(ids: list[str]) -> str:
            return f"{len(ids)} [{', '.join(sorted(ids))}]" if ids else "0"

        logger.warning(
            "[Feed] MISMATCH: feed=%d, S3=%d (duplicate titles=%s, not in playlist=%s, no size=%s)",
            len(episodes),
            len(final_keys),
            _ids(duplicate_ids),
            _ids(unlisted_ids),
            _ids(omitted_ids),
        )

    return len(episodes)


def _orphan_deletion_is_safe(
    orphaned_files: set,
    s3_keys: set,
    video_entries: list,
) -> bool:
    """Return ``True`` when deleting *orphaned_files* is safe.

    ``extract_playlist`` runs with ``ignoreerrors=True`` (see
    :func:`extractor.extract_playlist`), so a throttled, bot-blocked, or
    partially-failed YouTube response produces a short — or empty — entry list
    without raising.  Reconciliation would then classify most of the published
    catalogue as orphaned and delete it.  Two guards prevent that:

    1. An empty playlist is never a licence to delete: a real playlist that
       genuinely lost every video is indistinguishable from a failed extraction,
       and keeping the files is the recoverable choice.
    2. When the playlist did return entries, a deletion batch that removes more
       than ``RECONCILE_MAX_ORPHAN_RATIO`` (default 0.5) of the catalogue is
       treated as suspicious — but only once at least
       ``RECONCILE_MIN_ORPHANS`` (default 3) files are involved, so ordinary
       churn in a small catalogue still reconciles normally.

    Args:
        orphaned_files: Episode IDs present in S3 but absent from the playlist.
        s3_keys:        All episode IDs currently in S3.
        video_entries:  Entries returned by playlist extraction.

    Returns:
        ``True`` to proceed with deletion, ``False`` to skip it this run.
    """
    if not video_entries:
        logger.error(
            "[Reconcile] Playlist extraction returned 0 videos but S3 has %d episode(s) — "
            "refusing to delete anything (likely throttling or bot detection, not an empty playlist). "
            "Feed will be rebuilt from existing S3 contents.",
            len(s3_keys),
        )
        return False

    min_orphans = settings.get("RECONCILE_MIN_ORPHANS")
    max_ratio = settings.get("RECONCILE_MAX_ORPHAN_RATIO")
    ratio = len(orphaned_files) / len(s3_keys) if s3_keys else 0.0

    if len(orphaned_files) >= min_orphans and ratio > max_ratio:
        logger.error(
            "[Reconcile] Refusing to delete %d of %d S3 episode(s) (%.0f%% > %.0f%% limit) — "
            "playlist extraction returned only %d video(s) and is likely degraded. "
            "Set RECONCILE_MAX_ORPHAN_RATIO higher to override.",
            len(orphaned_files),
            len(s3_keys),
            ratio * 100,
            max_ratio * 100,
            len(video_entries),
        )
        return False

    return True


def _reconcile(
    s3: "S3Manager",
    video_entries: list,
    cloudfront_base: str,
    playlist_id: str,
    playlist_meta: PlaylistMeta,
    manifest: dict | None = None,
) -> ReconcileReport:
    """Reconcile S3 files and RSS feed entries.

    Age-based expiration is handled automatically by the S3 lifecycle rule set
    during upload — this step only removes files that are no longer part of the
    playlist (orphans) and rebuilds the RSS feed.

    After this runs:
    - No feed entries without a corresponding S3 file
    - No S3 files without a corresponding feed entry
    - Entry count in feed == file count in S3

    Returns:
        ``manifest_saved`` (False when a pruned manifest could not be written),
        ``feed_failed`` (the feed could not be built or uploaded) and
        ``omitted_ids`` (episodes left out of the feed for lack of a usable
        size), so the caller can report a degraded run.
    """
    s3_keys = s3.list_existing_episodes()
    logger.info("[Reconcile] S3 has %d episodes", len(s3_keys))
    manifest_saved = True
    feed_failed = False

    playlist_ids = {v.video_id for v in video_entries}
    orphaned_files = s3_keys - playlist_ids

    if orphaned_files and not _orphan_deletion_is_safe(orphaned_files, s3_keys, video_entries):
        # Keep the files and rebuild the feed from whatever is actually in S3.
        orphaned_files = set()

    for vid in orphaned_files:
        logger.info("[Reconcile] Deleting orphaned S3 file: %s", vid)
        try:
            s3.delete_episode(vid)
        except Exception as exc:
            logger.error("[Reconcile] Failed to delete orphan %s: %s", vid, exc)

    if orphaned_files:
        logger.info("[Reconcile] Deleted %d orphaned files", len(orphaned_files))

    # Prune manifest entries that are neither in S3 nor in the current playlist.
    # Episodes recently uploaded will be in S3; episodes still in the playlist
    # might be re-downloaded on a future run. Only prune entries that are truly
    # orphaned from both sources.
    remaining_keys = s3_keys - orphaned_files
    if manifest:
        playlist_ids_set = {v.video_id for v in video_entries}
        stale_manifest_keys = set(manifest.keys()) - remaining_keys - playlist_ids_set
        if stale_manifest_keys:
            for k in stale_manifest_keys:
                del manifest[k]
            manifest_saved = s3.save_manifest(manifest)
            if manifest_saved:
                logger.info(
                    "[Reconcile] Pruned %d stale manifest entries (no longer in S3 or playlist)",
                    len(stale_manifest_keys),
                )
            else:
                logger.error(
                    "[Reconcile] Could not persist the pruned manifest for %s — S3 still holds the stale entries",
                    playlist_id,
                )

    # Pass remaining keys to avoid a redundant S3 list call inside _rebuild_feed
    omitted_ids: list[str] = []
    try:
        ep_count = _rebuild_feed(
            s3,
            video_entries,
            cloudfront_base,
            playlist_id,
            playlist_meta,
            manifest=manifest,
            existing_keys=remaining_keys,
            omitted_ids=omitted_ids,
        )
    except Exception as exc:
        feed_failed = True
        ep_count = 0
        logger.error("[Reconcile] Could not build or upload feed for %s: %s", playlist_id, exc, exc_info=True)
    logger.info("[Reconcile] Done. Feed has %d entries", ep_count)
    if omitted_ids:
        logger.error(
            "[Reconcile] %d episode(s) omitted from the feed for lack of a usable size: %s",
            len(omitted_ids),
            sorted(omitted_ids),
        )
    return {"manifest_saved": manifest_saved, "feed_failed": feed_failed, "omitted_ids": omitted_ids}
