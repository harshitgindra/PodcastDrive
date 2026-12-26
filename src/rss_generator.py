"""RSS 2.0 feed generator with iTunes namespace extensions.

Builds a podcast-compatible RSS feed from playlist metadata and episode
information, using CloudFront URLs for audio enclosures.
"""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import format_datetime
from xml.dom.minidom import parseString

import settings
from episode_object import published_filename, published_key
from models import EpisodeMeta, PlaylistMeta, VideoEntry
from s3_manager import S3Manager
from utils import parse_upload_date

logger = logging.getLogger(__name__)

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"

# Register the itunes namespace prefix so ElementTree uses it in output
ET.register_namespace("itunes", ITUNES_NS)

# Characters that are illegal in XML 1.0 documents regardless of escaping.
# ElementTree auto-escapes &, <, > but happily emits these control characters
# and unpaired surrogates verbatim, which then makes the resulting document
# not well-formed (expat raises "not well-formed (invalid token)"). We strip
# them defensively from all text that originates from external sources
# (YouTube titles/descriptions, AI summaries, etc.).
_INVALID_XML_CHARS = re.compile("[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def xml_safe(text: str | None) -> str:
    """Return *text* with characters illegal in XML 1.0 removed.

    ElementTree escapes markup characters (``&``, ``<``, ``>``) automatically,
    but does not remove control characters (e.g. ``\\x08``, ``\\x1a``) or
    unpaired surrogates. Left in place these produce a document that the XML
    parser rejects as *not well-formed*. This helper strips those characters
    so feed generation is robust against arbitrary upstream metadata.

    Args:
        text: Arbitrary text (may be ``None``).

    Returns:
        The sanitized string (empty string when *text* is falsy).
    """
    if not text:
        return ""
    return _INVALID_XML_CHARS.sub("", text)


def format_duration(seconds: int | None) -> str:
    """Format a duration in seconds as ``H:MM:SS`` or ``M:SS``.

    Args:
        seconds: Duration in seconds, or ``None``.

    Returns:
        Formatted duration string.  Returns ``"0:00"`` when *seconds* is
        ``None`` or non-positive.
    """
    if not seconds or seconds <= 0:
        return "0:00"

    seconds = int(seconds)
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60

    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _first_paragraph(text: str) -> str:
    """Return the first paragraph of *text* (split on double newline).

    Returns the full text if there is no double-newline separator.
    """
    if not text:
        return ""
    parts = text.split("\n\n", 1)
    return parts[0].strip()


def _validate_cloudfront_base(cloudfront_base: str) -> None:
    """Validate that *cloudfront_base* looks like a usable HTTPS URL.

    Raises:
        ValueError: If the URL is empty, not HTTPS, or has a trailing slash.
    """
    if not cloudfront_base:
        raise ValueError("cloudfront_base is empty — set the CLOUDFRONT_BASE environment variable")
    if not cloudfront_base.startswith("https://"):
        raise ValueError(f"cloudfront_base must start with 'https://' (got: {cloudfront_base!r})")
    if cloudfront_base.endswith("/"):
        raise ValueError(f"cloudfront_base must not have a trailing slash (got: {cloudfront_base!r})")


def generate_rss(
    playlist_meta: PlaylistMeta,
    episodes: list[EpisodeMeta],
    cloudfront_base: str,
    playlist_id: str,
    language: str = "en",
) -> str:
    """Generate a podcast RSS 2.0 XML string with iTunes extensions.

    Args:
        playlist_meta: Playlist-level metadata.
        episodes: List of episode metadata (should already be sorted
            newest-first).
        cloudfront_base: CloudFront distribution base URL (no trailing
            slash).
        playlist_id: Playlist ID for URL construction.

    Returns:
        Pretty-printed RSS XML string.

    Raises:
        ValueError: If *cloudfront_base* is malformed or an episode has no usable enclosure size.
    """
    _validate_cloudfront_base(cloudfront_base)
    # A caller that bypasses build_episode_metadata must not publish an item
    # without a usable enclosure length. Fail the entire build so the caller
    # reports a feed failure rather than silently advertising broken audio.
    for episode in episodes:
        if not isinstance(episode.file_size, int) or episode.file_size <= 0:
            raise ValueError(f"No usable enclosure size for {episode.video_id}: {episode.file_size!r}")

    rss = ET.Element("rss", version="2.0")
    # The xmlns:itunes attribute is added automatically by ET.register_namespace
    # when itunes-namespaced elements are serialized. No manual set needed.

    channel = ET.SubElement(rss, "channel")

    # --- Channel-level metadata ---
    _add_channel_metadata(channel, playlist_meta, episodes, cloudfront_base, playlist_id, language=language)

    # --- Item elements ---
    for episode in episodes:
        _add_item(channel, episode, cloudfront_base, playlist_id)

    return serialize_feed(rss)


def serialize_feed(rss: ET.Element) -> str:
    """Pretty-print an ``<rss>`` tree as a UTF-8 XML document string."""
    rough_string = ET.tostring(rss, encoding="unicode", xml_declaration=False)
    pretty = parseString(rough_string).toprettyxml(indent="  ", encoding=None)

    # minidom's declaration omits the encoding; replace it with an explicit one.
    lines = pretty.split("\n")
    if lines and lines[0].startswith("<?xml"):
        lines = lines[1:]
    xml_body = "\n".join(lines).strip()

    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'


def _add_channel_metadata(
    channel: ET.Element,
    meta: PlaylistMeta,
    episodes: list[EpisodeMeta],
    cloudfront_base: str,
    playlist_id: str,
    language: str = "en",
) -> None:
    """Populate channel-level RSS and iTunes ``<channel>`` child elements.

    Sets standard RSS fields (title, link, description, language, lastBuildDate)
    and iTunes-namespace extensions (author, summary, explicit, owner, image).

    Args:
        channel: The ``<channel>`` :class:`xml.etree.ElementTree.Element` to
                 populate.
        meta: Playlist-level metadata.
        episodes: Episode list — used to pick a channel thumbnail from the
                  first episode (if available).
        cloudfront_base: CloudFront base URL (unused here, kept for symmetry).
        playlist_id: Playlist ID (unused here, kept for symmetry).
    """
    channel_link = meta.webpage_url or meta.channel_url
    suffix = settings.get("FEED_TITLE_SUFFIX")

    channel_title = xml_safe(meta.title) + suffix
    channel_description = xml_safe(meta.description) or xml_safe(meta.title)
    channel_author = xml_safe(meta.uploader) or xml_safe(meta.title)

    ET.SubElement(channel, "title").text = channel_title
    ET.SubElement(channel, "link").text = xml_safe(channel_link)
    ET.SubElement(channel, "description").text = channel_description
    ET.SubElement(channel, "language").text = language
    ET.SubElement(channel, "generator").text = "PodcastDrive"

    now = datetime.now(UTC)
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(now)

    # Determine best artwork URL: prefer playlist-level thumbnail, fall back
    # to the first episode's thumbnail.
    artwork_url = xml_safe(meta.thumbnail or (episodes[0].thumbnail if episodes else ""))

    # Standard RSS 2.0 <image> block (required by many non-iTunes podcast apps)
    if artwork_url:
        rss_image = ET.SubElement(channel, "image")
        ET.SubElement(rss_image, "url").text = artwork_url
        ET.SubElement(rss_image, "title").text = channel_title
        ET.SubElement(rss_image, "link").text = xml_safe(channel_link)

    # iTunes tags
    ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = channel_author
    ET.SubElement(channel, f"{{{ITUNES_NS}}}summary").text = channel_description
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "no"

    subtitle = settings.get("FEED_SUBTITLE")
    if subtitle:
        ET.SubElement(channel, f"{{{ITUNES_NS}}}subtitle").text = xml_safe(subtitle)

    owner = ET.SubElement(channel, f"{{{ITUNES_NS}}}owner")
    ET.SubElement(owner, f"{{{ITUNES_NS}}}name").text = channel_author

    # iTunes <itunes:image> — uses same resolved artwork URL
    if artwork_url:
        img = ET.SubElement(channel, f"{{{ITUNES_NS}}}image")
        img.set("href", artwork_url)


def _add_item(
    channel: ET.Element,
    episode: EpisodeMeta,
    cloudfront_base: str,
    playlist_id: str,
) -> None:
    """Append a single RSS ``<item>`` element to *channel*.

    Populates standard RSS fields (title, guid, enclosure, pubDate,
    description) and iTunes extensions (duration, summary, explicit,
    image, episode number).

    Args:
        channel: The parent ``<channel>`` element to append to.
        episode: Episode metadata including file size and CloudFront URL.
        cloudfront_base: CloudFront base URL (unused directly; URL already
                         pre-built in ``episode.cloudfront_url``).
        playlist_id: Playlist ID (unused directly; kept for API symmetry).
    """
    item = ET.SubElement(channel, "item")

    ep_title = xml_safe(episode.title)
    if episode.ads_removed:
        ep_title += " ✂️"
    ET.SubElement(item, "title").text = ep_title

    guid = ET.SubElement(item, "guid")
    guid.set("isPermaLink", "false")
    guid.text = xml_safe(episode.video_id)

    enclosure = ET.SubElement(item, "enclosure")
    enclosure.set("url", xml_safe(episode.cloudfront_url))
    # generate_rss validates every size before creating XML, so the enclosure
    # always advertises the exact, positive byte length of the audio object.
    enclosure.set("length", str(episode.file_size))
    enclosure.set("type", "audio/mpeg")

    # pubDate in RFC 2822
    pub_dt = parse_upload_date(episode.upload_date)
    ET.SubElement(item, "pubDate").text = format_datetime(pub_dt)

    # Description: first paragraph of YouTube description + source link
    desc_text = _first_paragraph(episode.description)
    if episode.webpage_url:
        desc_text = f"{desc_text}\n\nSource: {episode.webpage_url}".strip()

    # Fix 8: Append chapter markers if available
    if hasattr(episode, "chapters") and episode.chapters:
        lines = ["\n\nChapters:"]
        for ch in episode.chapters:
            mins, secs = divmod(int(ch.get("start_time", 0)), 60)
            hrs, mins = divmod(mins, 60)
            ts = f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"
            lines.append(f"{ts}  {ch.get('title', '')}")
        desc_text += "\n".join(lines)

    # Use AI-generated summary if available
    if hasattr(episode, "summary") and episode.summary:
        desc_text = episode.summary + "\n\n" + desc_text

    desc_text = xml_safe(desc_text)
    ET.SubElement(item, "description").text = desc_text

    # iTunes item tags
    ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = format_duration(episode.duration)
    ET.SubElement(item, f"{{{ITUNES_NS}}}summary").text = desc_text
    ET.SubElement(item, f"{{{ITUNES_NS}}}explicit").text = "no"

    if episode.thumbnail:
        img = ET.SubElement(item, f"{{{ITUNES_NS}}}image")
        img.set("href", xml_safe(episode.thumbnail))

    if episode.playlist_index is not None:
        ET.SubElement(item, f"{{{ITUNES_NS}}}episode").text = str(episode.playlist_index)


def _episode_file_size(
    s3: S3Manager,
    s3_key: str,
    video_id: str,
    manifest: dict | None,
) -> int:
    """Return the episode size in bytes, falling back to the manifest.

    A failed HEAD (throttling, transient 5xx) must not discard the size the
    manifest already recorded at upload time, because a 0 would be published
    as the enclosure length.
    """
    try:
        return s3.get_object_size(s3_key)
    except Exception:
        logger.warning("Could not get size for %s — falling back to manifest", s3_key)

    manifest_entry = (manifest or {}).get(video_id, {})
    manifest_size = manifest_entry.get("size") if isinstance(manifest_entry, dict) else None
    if isinstance(manifest_size, int) and manifest_size > 0:
        logger.info("Using manifest size %d for %s", manifest_size, s3_key)
        return manifest_size

    logger.warning("No size available for %s — using 0", s3_key)
    return 0


def build_episode_metadata(
    video_entries: list[VideoEntry],
    final_keys: set[str],
    cloudfront_base: str,
    playlist_id: str,
    s3: S3Manager,
    ads_removed_ids: set[str] | None = None,
    manifest: dict | None = None,
    omitted_ids: list[str] | None = None,
    duplicate_ids: list[str] | None = None,
    unlisted_ids: list[str] | None = None,
) -> list[EpisodeMeta]:
    """Build a sorted list of :class:`EpisodeMeta` for episodes in S3.

    For each video_id in *final_keys* that has a matching entry in
    *video_entries*, creates an :class:`EpisodeMeta` with the S3 key,
    file size (from ``s3.get_object_size``, falling back to the manifest
    ``size`` when the HEAD fails), and CloudFront URL.

    ``<enclosure length>`` is required by RSS 2.0, so an episode whose size
    cannot be established is left out of the feed entirely rather than published
    as an invalid item.  Those video ids are appended to *omitted_ids* so the
    caller can report the degradation instead of silently shipping a short feed.

    Episodes sharing a normalised title are deduplicated, keeping the newest
    upload; ties break on ``video_id`` so the surviving episode does not change
    between runs. The result is sorted by ``upload_date`` descending.

    Args:
        video_entries: All video entries from the playlist extraction.
        final_keys: Set of video_id strings currently in S3.
        cloudfront_base: CloudFront distribution base URL.
        playlist_id: Playlist ID for key/URL construction.
        s3: An :class:`S3Manager` instance for querying object sizes.
        omitted_ids: Optional list the caller passes in to collect the video ids
            dropped for lack of a usable size.
        duplicate_ids: Optional list collecting video ids dropped because a
            newer episode has the same normalised title.
        unlisted_ids: Optional list collecting S3 video ids absent from the
            playlist extraction.

    Returns:
        List of :class:`EpisodeMeta` sorted newest-first.
    """
    entry_map = {e.video_id: e for e in video_entries}
    episodes: list[EpisodeMeta] = []
    seen_titles: set[str] = set()

    candidates: list[VideoEntry] = []
    for video_id in final_keys:
        entry = entry_map.get(video_id)
        if not entry:
            # MP3 in S3 but not in current playlist extraction — skip
            logger.warning(
                "Video %s in S3 but not in playlist extraction; skipping",
                video_id,
            )
            if unlisted_ids is not None:
                unlisted_ids.append(video_id)
            continue

        # Use manifest upload_date if entry has empty date (flat extraction doesn't include it)
        upload_date = entry.upload_date
        if not upload_date and manifest:
            upload_date = manifest.get(video_id, {}).get("upload_date", "")
        if upload_date and upload_date != entry.upload_date:
            entry.upload_date = upload_date

        candidates.append(entry)

    # final_keys is a set, so iterating it leaves the title-dedup winner up to
    # hash order: the same duplicate pair could keep a different video_id (and
    # therefore a different guid/enclosure URL) on every run. Resolving the
    # order first keeps the newest upload of a duplicated title, reproducibly.
    candidates.sort(key=lambda e: (e.upload_date, e.video_id), reverse=True)

    for entry in candidates:
        video_id = entry.video_id

        # Deduplicate by normalised title to avoid showing the same episode
        # twice when a video is re-uploaded with a new ID.
        normalised_title = entry.title.strip().lower()
        # Blank titles say nothing about identity, so they never collapse.
        if normalised_title and normalised_title in seen_titles:
            logger.warning(
                "Duplicate title '%s' (video_id=%s) — skipping to avoid duplicate episode in feed",
                entry.title,
                video_id,
            )
            if duplicate_ids is not None:
                duplicate_ids.append(video_id)
            continue
        seen_titles.add(normalised_title)

        s3_key = published_key(playlist_id, video_id, manifest)
        file_size = _episode_file_size(s3, s3_key, video_id, manifest)
        if not isinstance(file_size, int) or file_size <= 0:
            logger.error(
                "Omitting %s from the feed: no usable size, and <enclosure> without a real length is an invalid item",
                s3_key,
            )
            if omitted_ids is not None:
                omitted_ids.append(video_id)
            continue
        cloudfront_url = f"{cloudfront_base}/{playlist_id}/episodes/{published_filename(video_id, manifest)}"

        manifest_entry = manifest.get(video_id, {}) if manifest else {}
        summary = manifest_entry.get("summary", "") if isinstance(manifest_entry, dict) else ""
        episodes.append(
            EpisodeMeta(
                video_id=entry.video_id,
                title=entry.title,
                description=entry.description,
                duration=entry.duration,
                upload_date=entry.upload_date,
                thumbnail=entry.thumbnail,
                webpage_url=entry.webpage_url,
                playlist_index=entry.playlist_index,
                s3_key=s3_key,
                file_size=file_size,
                cloudfront_url=cloudfront_url,
                chapters=entry.chapters if hasattr(entry, "chapters") else [],
                summary=summary,
                ads_removed=video_id in (ads_removed_ids or set()),
            )
        )

    # Sort by upload_date descending (newest first), video_id breaking ties so
    # that equal-dated episodes keep a stable order between runs.
    episodes.sort(key=lambda e: (e.upload_date, e.video_id), reverse=True)

    logger.info("Built metadata for %d episodes (deduplicated from %d keys)", len(episodes), len(final_keys))
    return episodes
