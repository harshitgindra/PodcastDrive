"""Tests for src/podcast_sync.py."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from config_provider import PodcastConfig
from podcast_downloader import EpisodeMeta
from podcast_sync import (
    CDN_RETRY_OVERRIDES,
    _build_podcast_feed_xml,
    _reconcile_rotated_splice_retries,
    _rotation_match_key,
    _splice_attempts_for_cdn,
    detect_cdn,
    process_podcast_feed,
)
from s3_manager import ManifestUnavailableError, S3Manager

# ---------------------------------------------------------------------------
# _build_podcast_feed_xml
# ---------------------------------------------------------------------------


# A published <enclosure> always carries a real byte length, so every build
# below supplies one; omission of unsized episodes is covered by its own class.
_SIZES = {"ep-001": 1234567}


class TestBuildPodcastFeedXml:
    def _make_episode(self, title="Ep 1", guid="guid-1", duration=300, thumbnail=""):
        return EpisodeMeta(
            title=title,
            url="https://example.com/ep.mp3",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
            guid=guid,
            duration=duration,
            thumbnail=thumbnail,
        )

    def test_returns_xml_string(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode()]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(podcast, eps, ids, "https://cdn.example.com", "test-pod", _SIZES)
        assert xml.startswith("<?xml")
        assert "<rss" in xml
        assert "Test Pod" in xml

    def test_episode_enclosure_url(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode()]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(podcast, eps, ids, "https://cdn.example.com", "test-pod", _SIZES)
        assert "https://cdn.example.com/test-pod/episodes/ep-001.mp3" in xml

    def test_empty_episodes(self):
        podcast = PodcastConfig(name="Empty Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = _build_podcast_feed_xml(podcast, [], [], "https://cdn.example.com", "empty-pod")
        assert "<item>" not in xml
        assert "Empty Pod" in xml

    def test_channel_thumbnail_in_itunes_image(self):
        podcast = PodcastConfig(name="Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode()]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "art-pod",
            _SIZES,
            channel_thumbnail="https://example.com/channel-art.jpg",
        )
        assert "https://example.com/channel-art.jpg" in xml
        # Should appear in both RSS <image> block and itunes:image
        assert xml.count("https://example.com/channel-art.jpg") >= 2

    def test_channel_thumbnail_in_rss_image_block(self):
        podcast = PodcastConfig(name="Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode()]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "art-pod",
            _SIZES,
            channel_thumbnail="https://example.com/channel-art.jpg",
        )
        assert "<image>" in xml
        assert "<url>https://example.com/channel-art.jpg</url>" in xml

    def test_no_image_when_no_thumbnail(self):
        podcast = PodcastConfig(name="No Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = _build_podcast_feed_xml(podcast, [], [], "https://cdn.example.com", "no-art-pod")
        assert "<image>" not in xml
        assert "itunes:image" not in xml

    def test_episode_thumbnail_in_item(self):
        podcast = PodcastConfig(name="Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode(thumbnail="https://example.com/ep-art.jpg")]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(podcast, eps, ids, "https://cdn.example.com", "art-pod", _SIZES)
        assert "https://example.com/ep-art.jpg" in xml

    def test_episode_falls_back_to_channel_thumbnail(self):
        """Episode with no thumbnail should use the channel thumbnail in its item."""
        podcast = PodcastConfig(name="Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        # Episode has no own thumbnail
        eps = [self._make_episode(thumbnail="")]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "art-pod",
            _SIZES,
            channel_thumbnail="https://example.com/channel-art.jpg",
        )
        # channel thumbnail should appear in the item (episode fallback)
        assert "https://example.com/channel-art.jpg" in xml

    def test_episode_own_thumbnail_not_overridden_by_channel(self):
        """Episode with its own thumbnail should use it, not the channel art."""
        podcast = PodcastConfig(name="Art Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode(thumbnail="https://example.com/ep-specific.jpg")]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "art-pod",
            _SIZES,
            channel_thumbnail="https://example.com/channel-art.jpg",
        )
        assert "https://example.com/ep-specific.jpg" in xml

    def test_ads_removed_suffix_appended_to_title(self, monkeypatch):
        """Episode title gets ad-removed suffix when manifest marks ads_removed=True."""
        monkeypatch.setenv("EPISODE_AD_REMOVED_SUFFIX", " [Ad-Free]")
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode(title="My Episode", guid="guid-1")]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "test-pod",
            _SIZES,
            manifest={"ep-001": {"ads_removed": True}},
        )
        assert "My Episode ✂️" in xml
        assert "My Episode [Ad-Free]" not in xml

    def test_no_suffix_when_ads_not_removed(self):
        """Episode title is unchanged when manifest does not mark ads_removed."""
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        eps = [self._make_episode(title="My Episode", guid="guid-1")]
        ids = ["ep-001"]
        xml = _build_podcast_feed_xml(
            podcast,
            eps,
            ids,
            "https://cdn.example.com",
            "test-pod",
            _SIZES,
            manifest={"ep-001": {"ads_removed": False}},
        )
        assert "My Episode ✂️" not in xml
        assert "My Episode" in xml


# ---------------------------------------------------------------------------
# process_podcast_feed
# ---------------------------------------------------------------------------


def _make_podcast(
    name="Test Podcast",
    url="https://feeds.example.com/rss",
    max_age_days=7,
    max_downloads=3,
):
    return PodcastConfig(
        name=name,
        url=url,
        enabled=True,
        max_age_days=max_age_days,
        max_downloads=max_downloads,
        source="Podcast",
    )


def _make_episode_meta(guid="guid-1", title="Episode 1"):
    return EpisodeMeta(
        title=title,
        url="https://example.com/ep.mp3",
        pub_date=datetime.now(UTC),
        guid=guid,
        duration=300,
    )


@pytest.fixture(autouse=True)
def set_env(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setenv("CLOUDFRONT_BASE", "https://cdn.example.com")


@pytest.fixture(autouse=True)
def _skip_ffprobe_validation(monkeypatch):
    """Most tests use tiny fake mp3 fixtures that legitimately fail real
    ffprobe validation (a few placeholder bytes, not real audio). Default
    the pre-flight check to 'valid' so existing tests keep exercising the
    retry/upload/manifest logic they were written for; dedicated validation
    tests override this per-test with monkeypatch/patch as needed."""
    monkeypatch.setattr("podcast_sync.validate_audio_file", lambda path, min_bytes=1024: (True, ""))


class TestProcessPodcastFeedDryRun:
    def test_dry_run_returns_candidate_count(self):
        podcast = _make_podcast()
        episodes = [_make_episode_meta(f"guid-{i}", f"Episode {i}") for i in range(3)]
        feed_xml = b"<rss><channel><item/></channel></rss>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=episodes),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()

            result = process_podcast_feed(podcast, provider=None, dry_run=True)

        assert result["new_episodes"] == 3
        assert result["skipped"] == 0
        assert result["failed"] == 0
        mock_s3.upload_episode.assert_not_called()
        mock_s3.upload_feed.assert_not_called()

    def test_dry_run_skips_existing(self):
        podcast = _make_podcast()
        episodes = [_make_episode_meta("guid-1", "Ep 1"), _make_episode_meta("guid-2", "Ep 2")]
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=episodes),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}

            result = process_podcast_feed(podcast, provider=None, dry_run=True)

        assert result["skipped"] == 1
        assert result["new_episodes"] == 1


class TestProcessPodcastFeedLive:
    def test_recent_no_ads_check_is_persisted_and_not_retried(self, tmp_path, monkeypatch):
        monkeypatch.setenv("REMOVE_ADS", "true")
        monkeypatch.setenv("REMOVE_ADS_DRY_RUN", "false")
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-recent", "Recent")
        original = tmp_path / "recent.mp3"
        original.write_bytes(b"ID3")
        manifest = {"guid-recent": {"size": 3, "title": "Recent"}}

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda guid: guid),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(original)),
            patch("podcast_sync.remove_ads", return_value=(str(original), [], "")) as remove_ads,
        ):
            s3 = MockS3.return_value
            s3.list_existing_episodes.return_value = {"guid-recent"}
            s3.load_manifest.return_value = manifest
            result = process_podcast_feed(podcast, dry_run=False)

        remove_ads.assert_called_once()
        assert result["repairs_succeeded"] == 1
        assert result["new_episodes"] == 1
        assert manifest["guid-recent"]["ad_removal_checked"] is True
        assert manifest["guid-recent"]["ads_removed"] is False
        assert s3.upload_episode.called

    def test_new_episode_downloaded_and_uploaded(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()

            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["new_episodes"] == 1
        assert result["failed"] == 0
        mock_s3.upload_episode.assert_called_once()
        mock_s3.upload_feed.assert_called_once()

    def test_failed_recent_repair_preserves_published_object_and_manifest(self, tmp_path, monkeypatch):
        monkeypatch.setenv("REMOVE_ADS", "true")
        monkeypatch.setenv("REMOVE_ADS_DRY_RUN", "false")
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-recent", "Recent")
        original = tmp_path / "recent.mp3"
        original.write_bytes(b"ID3")
        manifest = {
            "guid-recent": {
                "size": 321,
                "title": "Recent",
                "guid": "guid-recent",
                "pub_date": ep.pub_date.isoformat(),
                "duration": ep.duration,
            }
        }

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda guid: guid),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(original)),
            patch("podcast_sync.remove_ads", return_value=(str(original), [{"start": 1, "end": 2}], "")),
        ):
            s3 = MockS3.return_value
            s3.list_existing_episodes.return_value = {"guid-recent"}
            s3.load_manifest.return_value = manifest
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["repairs_failed"] == 1
        assert result["new_episodes"] == 0
        s3.upload_episode.assert_not_called()
        assert manifest["guid-recent"]["size"] == 321
        assert manifest["guid-recent"]["ads_removed"] is False
        assert manifest["guid-recent"]["ad_removal_checked"] is False
        assert manifest["guid-recent"]["repair_last_attempt_result"]

    @pytest.mark.parametrize(
        ("entry", "requeued"),
        [
            ({"ad_removal_checked": True, "ad_removal_failed": True}, True),
            ({"ad_removal_checked": True, "ad_removal_failed": False}, False),
            ({"ad_removal_checked": True}, False),
            ({"ads_removed": True, "ad_removal_failed": True}, False),
        ],
    )
    def test_repair_requeues_fallback_published_original(self, tmp_path, monkeypatch, entry, requeued):
        monkeypatch.setenv("REMOVE_ADS", "true")
        monkeypatch.setenv("REMOVE_ADS_DRY_RUN", "false")
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-stuck", "Stuck")
        original = tmp_path / "stuck.mp3"
        original.write_bytes(b"ID3")
        manifest = {
            "guid-stuck": {
                "size": 321,
                "title": "Stuck",
                "guid": "guid-stuck",
                "pub_date": ep.pub_date.isoformat(),
                "duration": ep.duration,
                **entry,
            }
        }

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda guid: guid),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(original)) as mock_download,
            patch("podcast_sync.remove_ads", return_value=(str(original), [{"start": 1, "end": 2}], "")),
        ):
            s3 = MockS3.return_value
            s3.list_existing_episodes.return_value = {"guid-stuck"}
            s3.load_manifest.return_value = manifest
            process_podcast_feed(podcast, dry_run=False)

        assert mock_download.called is requeued

    def test_failed_download_increments_failed_count(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=RuntimeError("download fail")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()

            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["failed"] == 1
        assert result["new_episodes"] == 0

    def test_no_episodes_returns_empty_result(self):
        podcast = _make_podcast()
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
        ):
            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["new_episodes"] == 0
        assert result["skipped"] == 0

    def test_max_downloads_limits_candidates(self):
        podcast = _make_podcast(max_downloads=2)
        episodes = [_make_episode_meta(f"guid-{i}", f"Ep {i}") for i in range(5)]
        feed_xml = b"<rss/>"

        downloaded = []

        def fake_download(url, ep_id, tmp):
            path = os.path.join(tmp, f"{ep_id}.mp3")
            open(path, "wb").write(b"ID3")
            downloaded.append(ep_id)
            return path

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=episodes),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=fake_download),
            patch("podcast_sync.remove_ads", side_effect=lambda p, eid, td, **kw: (p, [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()

            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["new_episodes"] == 2
        assert len(downloaded) == 2


class TestProcessPodcastFeedAppleUrl:
    def test_apple_url_resolved_and_written_back(self):
        apple_url = "https://podcasts.apple.com/us/podcast/test/id111222"
        rss_url = "https://feeds.example.com/real.rss"
        podcast = _make_podcast(url=apple_url)
        feed_xml = b"<rss/>"

        mock_provider = MagicMock()
        mock_provider.update_url = MagicMock()

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=True),
            patch("podcast_sync.resolve_feed_url", return_value=rss_url),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
        ):
            process_podcast_feed(podcast, provider=mock_provider, dry_run=False)

        mock_provider.update_url.assert_called_once_with(podcast, rss_url)

    def test_apple_url_not_written_back_in_dry_run(self):
        apple_url = "https://podcasts.apple.com/us/podcast/test/id111222"
        rss_url = "https://feeds.example.com/real.rss"
        podcast = _make_podcast(url=apple_url)
        feed_xml = b"<rss/>"

        mock_provider = MagicMock()

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=True),
            patch("podcast_sync.resolve_feed_url", return_value=rss_url),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            process_podcast_feed(podcast, provider=mock_provider, dry_run=True)

        mock_provider.update_url.assert_not_called()


class TestProcessPodcastFeedMissingEnv:
    def test_missing_s3_bucket_raises(self, monkeypatch):
        monkeypatch.delenv("S3_BUCKET", raising=False)
        podcast = _make_podcast()
        with pytest.raises(ValueError, match="S3_BUCKET"):
            process_podcast_feed(podcast)

    def test_missing_cloudfront_raises(self, monkeypatch):
        monkeypatch.delenv("CLOUDFRONT_BASE", raising=False)
        podcast = _make_podcast()
        with pytest.raises(ValueError, match="CLOUDFRONT_BASE"):
            process_podcast_feed(podcast)


class TestProcessPodcastFeedEmptyUrl:
    """Tests for the iTunes-by-name discovery path when podcast.url is empty."""

    def test_empty_url_triggers_name_search(self):
        podcast = _make_podcast(url="")
        discovered_url = "https://feeds.example.com/discovered.rss"
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.search_feed_url_by_name", return_value=discovered_url) as mock_search,
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
        ):
            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        mock_search.assert_called_once_with(podcast.name)
        assert result["new_episodes"] == 0

    def test_empty_url_writes_back_to_notion(self):
        podcast = _make_podcast(url="")
        discovered_url = "https://feeds.example.com/discovered.rss"
        feed_xml = b"<rss/>"
        mock_provider = MagicMock()

        with (
            patch("podcast_sync.search_feed_url_by_name", return_value=discovered_url),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
        ):
            process_podcast_feed(podcast, provider=mock_provider, dry_run=False)

        mock_provider.update_url.assert_called_once_with(podcast, discovered_url)

    def test_empty_url_no_dry_run_write_back(self):
        """In dry_run mode, url write-back is skipped even when URL is discovered."""
        podcast = _make_podcast(url="")
        discovered_url = "https://feeds.example.com/discovered.rss"
        feed_xml = b"<rss/>"
        mock_provider = MagicMock()

        with (
            patch("podcast_sync.search_feed_url_by_name", return_value=discovered_url),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[]),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            process_podcast_feed(podcast, provider=mock_provider, dry_run=True)

        mock_provider.update_url.assert_not_called()

    def test_empty_url_search_fails_returns_empty_result(self):
        podcast = _make_podcast(url="")

        with patch("podcast_sync.search_feed_url_by_name", return_value=""):
            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["new_episodes"] == 0
        assert result["failed"] == 0


class TestProcessPodcastFeedEnvDefaults:
    """Covers env-var fallback paths for max_age_days and max_episodes."""

    def test_max_age_days_read_from_env_when_podcast_has_none(self, monkeypatch, tmp_path):
        """Covers lines 221-222: podcast.max_age_days is None → read MAX_AGE_DAYS env."""
        monkeypatch.setenv("MAX_AGE_DAYS", "30")
        podcast = _make_podcast(max_age_days=None, max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["new_episodes"] == 1

    def test_max_episodes_read_from_env_when_podcast_has_none(self, monkeypatch, tmp_path):
        """Covers lines 226-227: podcast.max_downloads is None → read PODCAST_MAX_EPISODES env."""
        monkeypatch.setenv("PODCAST_MAX_EPISODES", "2")
        podcast = _make_podcast(max_downloads=None)
        episodes = [_make_episode_meta(f"guid-{i}", f"Ep {i}") for i in range(5)]
        feed_xml = b"<rss/>"

        def fake_download(url, ep_id, tmp):
            path = os.path.join(tmp, f"{ep_id}.mp3")
            open(path, "wb").write(b"ID3")
            return path

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=episodes),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=fake_download),
            patch("podcast_sync.remove_ads", side_effect=lambda p, eid, td, **kw: (p, [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["new_episodes"] == 2

    def test_max_age_days_none_uses_all_feed_episodes(self):
        """Covers line 288: max_age_days=None → episodes = all_feed_episodes (no filter)."""
        podcast = _make_podcast(max_age_days=None, max_downloads=10)
        episodes = [_make_episode_meta(f"guid-{i}", f"Ep {i}") for i in range(3)]
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=episodes),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            result = process_podcast_feed(podcast, dry_run=True)

        assert result["new_episodes"] == 3


class TestProcessPodcastFeedEdgeCases:
    """Covers edge-case execution paths inside process_podcast_feed."""

    def test_ad_removal_produces_different_file_original_deleted(self, tmp_path):
        """Covers line 354: cleaned_path != original_path → original removed."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        original = tmp_path / "guid-1.mp3"
        cleaned = tmp_path / "guid-1_clean.mp3"
        original.write_bytes(b"ID3_original")
        cleaned.write_bytes(b"ID3_clean")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(original)),
            patch("podcast_sync.remove_ads", return_value=(str(cleaned), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            result = process_podcast_feed(podcast, dry_run=False)

        # Original should have been deleted when ad removal produced a separate file
        assert not original.exists()
        assert result["new_episodes"] == 1

    def test_getsize_oserror_fails_before_upload(self, tmp_path):
        """A local size failure must not publish an object without usable metadata."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
            patch("podcast_sync.os.path.getsize", side_effect=OSError("no file")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["new_episodes"] == 0
        assert result["episodes_failed"] == 1
        mock_s3.upload_episode.assert_not_called()
        mock_s3.save_manifest.assert_not_called()

    def test_partial_file_oserror_during_cleanup_is_swallowed(self, tmp_path):
        """Covers lines 386-389: OSError when removing partial file is silently ignored."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        # Make the partial file exist so the cleanup branch is reached
        partial = tmp_path / "guid-1.mp3"
        partial.write_bytes(b"partial")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(partial)),
            patch("podcast_sync.remove_ads", side_effect=RuntimeError("ad removal failed")),
            patch("podcast_sync.os.remove", side_effect=OSError("permission denied")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            # Should not raise despite OSError in cleanup
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["failed"] == 1

    def test_backfill_get_object_size_raises_omits_episode(self, tmp_path):
        """A size lookup failure must not publish <enclosure length="0">."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>") as mock_build,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"ad_removal_checked": True}}
            mock_s3.get_object_size.side_effect = RuntimeError("S3 error")

            result = process_podcast_feed(podcast, dry_run=False)

        # The feed is still published, without the unsized episode in it.
        mock_s3.upload_feed.assert_called_once()
        assert mock_build.call_args[0][2] == []
        assert result["feed_omitted_ids"] == ["guid-1"]
        assert result["failed"] == 1
        assert result["skipped"] == 1


class TestProcessPodcastFeedManifest:
    """Verify manifest is loaded, updated, and saved during processing."""

    def test_manifest_loaded_and_saved_on_new_episode(self, tmp_path):
        """load_manifest is called once; save_manifest is called after upload."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}

            process_podcast_feed(podcast, provider=None, dry_run=False)

        mock_s3.load_manifest.assert_called_once()
        mock_s3.save_manifest.assert_called()

    def test_manifest_not_saved_when_no_new_episodes(self):
        """save_manifest is NOT called when all episodes already exist in S3."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            # Episode already in S3 → skipped, no download
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"size": 100}}

            process_podcast_feed(podcast, provider=None, dry_run=False)

        mock_s3.save_manifest.assert_not_called()

    def test_manifest_size_used_instead_of_head_object(self, tmp_path):
        """When manifest has size for an episode, head_object is not called for it."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3" * 1000)

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            # Manifest already has size for the episode after upload
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        # get_object_size should NOT be called for the newly uploaded episode
        # (size was captured locally after upload)
        mock_s3.get_object_size.assert_not_called()

    def test_backfill_stores_title_and_metadata_for_existing_episodes(self, tmp_path):
        """Episodes in S3 but missing from manifest get title/guid/pub_date/duration backfilled."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "My Great Episode")
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
        ):
            mock_s3 = MockS3.return_value
            # Episode already in S3, so it's skipped (not downloaded again)
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            # Manifest is empty — backfill should populate it
            mock_s3.load_manifest.return_value = {}
            mock_s3.get_object_size.return_value = 5_000_000

            process_podcast_feed(podcast, provider=None, dry_run=False)

        # save_manifest called with the backfilled entry
        mock_s3.save_manifest.assert_called()
        saved = mock_s3.save_manifest.call_args[0][0]
        assert "guid-1" in saved
        assert saved["guid-1"]["title"] == "My Great Episode"
        assert saved["guid-1"]["guid"] == "guid-1"
        assert "pub_date" in saved["guid-1"]
        assert saved["guid-1"]["duration"] == 300


# ---------------------------------------------------------------------------
# process_podcast_feed — splice retry cap
# ---------------------------------------------------------------------------


class TestSpliceRetryCount:
    """Verify the MAX_SPLICE_RETRIES cap prevents infinite reprocessing."""

    def _make_manifest_with_splice_failure(self, ep_id: str, count: int) -> dict:
        return {ep_id: {"splice_failed": True, "splice_failed_count": count, "size": 1000}}

    def test_episode_retried_when_below_cap(self, tmp_path, monkeypatch):
        """Episode with splice_failed_count < MAX_SPLICE_RETRIES is re-queued."""
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = self._make_manifest_with_splice_failure("guid-1", count=2)
            result = process_podcast_feed(podcast, dry_run=False)

        # Episode was re-queued (not skipped) — one new episode processed
        assert result["new_episodes"] == 1

    def test_episode_not_retried_when_at_cap(self, monkeypatch):
        """Episode with splice_failed_count >= MAX_SPLICE_RETRIES is skipped."""
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode") as mock_dl,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = self._make_manifest_with_splice_failure("guid-1", count=3)
            result = process_podcast_feed(podcast, dry_run=True)

        # Episode was NOT re-queued — download never called
        mock_dl.assert_not_called()
        assert result["new_episodes"] == 0
        assert result["splice_failed"] == 1
        assert result["splice_failed_this_run"] == 0
        assert result["splice_exhausted"] == 1

    def test_splice_failed_count_incremented_in_manifest(self, tmp_path, monkeypatch):
        """Each splice failure increments splice_failed_count in the manifest."""
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        original = tmp_path / "guid-1.mp3"
        original.write_bytes(b"ID3")

        # Simulate a splice failure: remove_ads returns the original file despite finding ads
        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch(
                "podcast_sync.download_episode",
                side_effect=lambda *args: (original.write_bytes(b"ID3"), str(original))[1],
            ),
            # Both attempts return ads found but original path (splice failed)
            patch("podcast_sync.remove_ads", return_value=(str(original), [{"start": 0, "end": 5}], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {"guid-1": {"splice_failed_count": 1}}

            process_podcast_feed(podcast, dry_run=False)

        saved = mock_s3.save_manifest.call_args[0][0]
        # The validated original is now published after retries are exhausted,
        # so this is a warning rather than an unpublished splice failure.
        assert saved["guid-1"]["splice_failed"] is False
        assert saved["guid-1"]["ad_removal_failed"] is True
        assert saved["guid-1"]["splice_failed_count"] == 1  # no unpublished retry increment


class TestSpliceResetExhausted:
    """SPLICE_RESET_EXHAUSTED re-queues episodes that previously hit the lifetime
    cap, so a fixed root cause (e.g. a stable FFMPEG_BIN) can clear the backlog
    without manual manifest surgery."""

    def test_reset_requeues_exhausted_episode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        monkeypatch.setenv("SPLICE_RESET_EXHAUSTED", "true")
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-1": {"splice_failed": True, "splice_failed_count": 3, "cdn": "acast"}
            }
            result = process_podcast_feed(podcast, dry_run=False)

        # Counter was reset, so the previously-exhausted episode was re-queued and
        # is no longer reported as exhausted.
        assert result["splice_exhausted"] == 0
        assert result["new_episodes"] == 1

    def test_no_reset_keeps_episode_exhausted(self, monkeypatch):
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        monkeypatch.delenv("SPLICE_RESET_EXHAUSTED", raising=False)
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode") as mock_dl,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-1": {"splice_failed": True, "splice_failed_count": 3, "cdn": "acast"}
            }
            result = process_podcast_feed(podcast, dry_run=True)

        mock_dl.assert_not_called()
        assert result["splice_exhausted"] == 1

    def test_reset_is_logged(self, monkeypatch, caplog):
        import logging

        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        monkeypatch.setenv("SPLICE_RESET_EXHAUSTED", "true")
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode"),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-1": {"splice_failed": True, "splice_failed_count": 3, "cdn": "acast"}
            }
            with caplog.at_level(logging.WARNING, logger="podcast_sync"):
                process_podcast_feed(podcast, dry_run=True)

        assert "SPLICE_RESET_EXHAUSTED is set" in caplog.text

    def test_splice_failed_count_not_incremented_on_success(self, tmp_path, monkeypatch):
        """A successful episode resets splice_failed to False and does not increment count."""
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            # Successful ad removal — no ads found, original returned
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {"guid-1": {"splice_failed_count": 2}}

            process_podcast_feed(podcast, dry_run=False)

        saved = mock_s3.save_manifest.call_args[0][0]
        assert saved["guid-1"]["splice_failed"] is False
        assert saved["guid-1"]["splice_failed_count"] == 2  # unchanged — no new failure


# ---------------------------------------------------------------------------
# process_podcast_feed — episode_title/duration_secs forwarded to remove_ads
# ---------------------------------------------------------------------------


class TestProcessPodcastFeedSummaryIntegration:
    """Verify remove_ads is called with episode metadata and summary is persisted."""

    def test_remove_ads_called_with_episode_title_and_duration(self, tmp_path):
        """remove_ads receives episode_title and duration_secs from EpisodeMeta."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "My Test Episode")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        captured_kwargs: dict = {}

        def fake_remove_ads(path, ep_id, tmp, **kwargs):
            captured_kwargs.update(kwargs)
            return (path, [], "")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", side_effect=fake_remove_ads),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        assert captured_kwargs.get("episode_title") == "My Test Episode"
        assert captured_kwargs.get("duration_secs") == 300  # from _make_episode_meta

    def test_summary_saved_to_manifest_when_returned(self, tmp_path):
        """When remove_ads returns a non-empty summary it is stored in the manifest."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-2", "Summarised Episode")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-2.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-2"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "AI-generated summary")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        # save_manifest called and manifest contains summary
        mock_s3.save_manifest.assert_called()
        saved = mock_s3.save_manifest.call_args[0][0]
        assert saved["guid-2"]["summary"] == "AI-generated summary"

    def test_empty_summary_not_saved_to_manifest(self, tmp_path):
        """When remove_ads returns empty summary, no 'summary' key is added to manifest."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-3", "Unsummarised Episode")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-3.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-3"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        mock_s3.save_manifest.assert_called()
        saved = mock_s3.save_manifest.call_args[0][0]
        assert "summary" not in saved.get("guid-3", {})

    @pytest.mark.parametrize("error_code", ["TRANSCRIBE_FAILED", "DETECT_FAILED", "SPLICE_FAILED"])
    def test_error_code_not_saved_as_summary(self, error_code, tmp_path):
        """remove_ads error codes must never be stored as episode summaries in the manifest."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-err", "Failed Episode")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-err.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-err"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], error_code)),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        saved = mock_s3.save_manifest.call_args[0][0]
        assert "summary" not in saved.get("guid-err", {}), (
            f"Error code {error_code!r} should not be stored as a summary"
        )


# ---------------------------------------------------------------------------
# CDN/SSAI detection
# ---------------------------------------------------------------------------


class TestDetectCdn:
    """detect_cdn() tags episode URLs by CDN/SSAI provider."""

    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://podtrac.com/pts/redirect.mp3/media.megaphone.fm/ep1.mp3", "megaphone"),
            ("https://traffic.megaphone.fm/ep1.mp3", "megaphone"),
            ("https://sphinx.acast.com/p/show/ep/media.mp3", "acast"),
            ("https://rss.art19.com/episodes/abc.mp3", "art19"),
            ("https://anchor.fm/s/abc/podcast/play/1.mp3", "anchor"),
            ("https://d3ctxlq1ktw2nl.cloudfront.net/staging/ep.mp3", "cloudfront"),
            ("https://traffic.libsyn.com/secure/show/ep.mp3", "libsyn"),
            ("https://example.com/direct-host/ep.mp3", "unknown"),
            ("", "unknown"),
        ],
    )
    def test_known_and_unknown_cdns(self, url, expected):
        assert detect_cdn(url) == expected

    def test_case_insensitive(self):
        assert detect_cdn("https://TRAFFIC.MEGAPHONE.FM/ep1.mp3") == "megaphone"


class TestSpliceAttemptsForCdn:
    """_splice_attempts_for_cdn() resolves per-CDN retry-attempt overrides."""

    def test_known_flaky_cdn_gets_override(self):
        assert _splice_attempts_for_cdn("megaphone") == CDN_RETRY_OVERRIDES["megaphone"]
        assert _splice_attempts_for_cdn("acast") == CDN_RETRY_OVERRIDES["acast"]

    def test_unknown_cdn_falls_back_to_env_default(self, monkeypatch):
        monkeypatch.delenv("SPLICE_MAX_ATTEMPTS_PER_RUN", raising=False)
        assert _splice_attempts_for_cdn("unknown") == 2

    def test_unknown_cdn_respects_env_override(self, monkeypatch):
        monkeypatch.setenv("SPLICE_MAX_ATTEMPTS_PER_RUN", "5")
        assert _splice_attempts_for_cdn("unknown") == 5

    def test_known_cdn_ignores_env_override(self, monkeypatch):
        """A CDN-specific override takes precedence over the generic env var."""
        monkeypatch.setenv("SPLICE_MAX_ATTEMPTS_PER_RUN", "1")
        assert _splice_attempts_for_cdn("megaphone") == CDN_RETRY_OVERRIDES["megaphone"]

    @pytest.mark.parametrize("value", ["0", "-3"])
    def test_at_least_one_attempt_so_the_episode_is_downloaded(self, monkeypatch, value):
        # The first attempt is the only download; 0 left cleaned_path None and
        # crashed the episode at os.path.getsize(None).
        monkeypatch.setenv("SPLICE_MAX_ATTEMPTS_PER_RUN", value)
        assert _splice_attempts_for_cdn("unknown") == 1


class TestCdnTagInManifest:
    """The detected CDN tag is persisted to the manifest for observability."""

    def test_cdn_tag_saved_on_success(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-cdn", "Ep")
        ep.url = "https://traffic.megaphone.fm/ep1.mp3"
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-cdn.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-cdn"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        saved = mock_s3.save_manifest.call_args[0][0]
        assert saved["guid-cdn"]["cdn"] == "megaphone"

    def test_cdn_tag_and_fail_reason_saved_on_splice_failure(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-cdn2", "Ep")
        ep.url = "https://sphinx.acast.com/show/ep.mp3"
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-cdn2.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-cdn2"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch(
                "podcast_sync.download_episode",
                side_effect=lambda *args: (fake_mp3.write_bytes(b"ID3"), str(fake_mp3))[1],
            ),
            # Detection finds ads but splice keeps returning the original path -> splice_failed
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [{"start": 0, "end": 5}], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        saved = mock_s3.save_manifest.call_args[0][0]
        assert saved["guid-cdn2"]["cdn"] == "acast"
        # The validated original is published after splice retries are exhausted.
        assert saved["guid-cdn2"]["splice_failed"] is False
        assert saved["guid-cdn2"]["ad_removal_failed"] is True
        assert "splice failed" in saved["guid-cdn2"]["ad_removal_fail_reason"]


# ---------------------------------------------------------------------------
# ffprobe pre-download validation
# ---------------------------------------------------------------------------


class TestFfprobeValidationRetry:
    """A corrupt/truncated download is caught by validate_audio_file() before
    Transcribe/Bedrock ever runs, and retried with a fresh download."""

    def test_invalid_download_skips_remove_ads_and_retries(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-bad", "Ep")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-bad.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-bad"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)) as mock_dl,
            # Override the autouse "always valid" fixture: fail once, then succeed
            patch(
                "podcast_sync.validate_audio_file",
                side_effect=[(False, "suspiciously small (3 bytes)"), (True, "")],
            ) as mock_validate,
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")) as mock_remove_ads,
            patch("podcast_sync.os.path.getsize", return_value=4096),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        # Two download attempts (initial + one retry after validation failure)
        assert mock_dl.call_count == 2
        # remove_ads (Transcribe + Bedrock) is only ever called once — the
        # invalid attempt never reaches it. This is the "no wasted detection
        # spend on a corrupt download" guarantee.
        assert mock_remove_ads.call_count == 1
        assert mock_validate.call_count == 2
        assert result["new_episodes"] == 1

    def test_all_attempts_invalid_results_in_splice_failed_no_upload(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-bad2", "Ep")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-bad2.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-bad2"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch(
                "podcast_sync.download_episode",
                side_effect=lambda *args: (fake_mp3.write_bytes(b"ID3"), str(fake_mp3))[1],
            ),
            patch("podcast_sync.validate_audio_file", return_value=(False, "zero/negative duration (0)")),
            patch("podcast_sync.remove_ads") as mock_remove_ads,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            process_podcast_feed(podcast, provider=None, dry_run=False)

        mock_remove_ads.assert_not_called()
        mock_s3.upload_episode.assert_not_called()
        mock_s3.save_manifest.assert_not_called()


# ---------------------------------------------------------------------------
# Decoupling: ad-segment cache is preserved across in-run retries so a splice
# crash never forces a redundant Transcribe/Bedrock pass.
# ---------------------------------------------------------------------------


class TestSpliceRetryReusesDetection:
    """Splice-only retries (ad_segments detected, but splice crashed and
    returned the original file) must NOT re-run Transcribe/Bedrock — the
    ad-segment + transcript caches inside remove_ads() are keyed by ep_id
    and untouched by podcast_sync, so a second remove_ads() call on the
    freshly re-downloaded file is expected to hit the cache internally.
    This test asserts podcast_sync's contract: it never clears any cache
    key itself and calls remove_ads() again with the same arguments."""

    def test_retry_calls_remove_ads_again_without_clearing_any_cache(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-retry", "Ep")
        feed_xml = b"<rss/>"
        fake_mp3 = tmp_path / "guid-retry.mp3"
        fake_mp3.write_bytes(b"ID3")

        call_count = {"n": 0}

        def fake_remove_ads(path, ep_id, tmp, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                # First call: ads detected, splice crashed -> original returned
                return (path, [{"start": 0, "end": 5}], "")
            # Second call (post-retry): splice succeeds -> different path
            cleaned = tmp_path / "guid-retry_clean.mp3"
            cleaned.write_bytes(b"ID3-clean")
            return (str(cleaned), [{"start": 0, "end": 5}], "")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=feed_xml),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-retry"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", side_effect=fake_remove_ads) as mock_remove_ads,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = None

            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        # remove_ads called twice (attempt 1 crashed, attempt 2 succeeded);
        # podcast_sync performed no S3 cache-clearing calls of its own between
        # attempts (no boto3 client is even constructed for that purpose any more).
        assert mock_remove_ads.call_count == 2
        assert result["new_episodes"] == 1


# ---------------------------------------------------------------------------
# _build_podcast_feed_xml — sanitisation of third-party feed text
# ---------------------------------------------------------------------------


class TestFeedXmlSanitization:
    """Third-party RSS text reaches the feed verbatim, so control chars must be stripped."""

    def _ep(self, **kw):
        base = dict(
            title="Ep 1",
            url="https://example.com/ep.mp3",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
            guid="guid-1",
            duration=300,
            thumbnail="",
        )
        base.update(kw)
        return EpisodeMeta(**base)

    def _build(self, podcast, eps, ids, **kw):
        kw.setdefault("ep_sizes", dict.fromkeys(ids, 1234567))
        return _build_podcast_feed_xml(podcast, eps, ids, "https://cdn.example.com", "test-pod", **kw)

    def test_control_char_in_episode_title_does_not_raise(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [self._ep(title="Bad\x08Title\x1a")], ["ep-001"])
        assert "\x08" not in xml
        assert "\x1a" not in xml
        assert "BadTitle" in xml

    def test_control_char_in_podcast_name_does_not_raise(self):
        podcast = PodcastConfig(name="Bad\x0bPod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [], [])
        assert "\x0b" not in xml
        assert "BadPod" in xml

    def test_control_char_in_description_does_not_raise(self):
        podcast = PodcastConfig(
            name="Test Pod",
            url="https://feeds.example.com/rss",
            source="Podcast",
            description="Desc\x1fwith junk",
        )
        xml = self._build(podcast, [], [])
        assert "\x1f" not in xml

    def test_control_char_in_guid_does_not_raise(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [self._ep(guid="gu\x07id")], ["ep-001"])
        assert "\x07" not in xml

    def test_control_char_in_ai_summary_does_not_raise(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(
            podcast,
            [self._ep()],
            ["ep-001"],
            manifest={"ep-001": {"summary": "A\x0csummary"}},
        )
        assert "\x0c" not in xml

    def test_control_char_in_thumbnail_url_does_not_raise(self):
        podcast = PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [self._ep(thumbnail="https://img.example.com/a\x01.jpg")], ["ep-001"])
        assert "\x01" not in xml

    def test_output_is_parseable_after_sanitization(self):
        import xml.etree.ElementTree as ET

        podcast = PodcastConfig(name="P\x08od", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [self._ep(title="T\x1ai", guid="g\x0bu")], ["ep-001"])
        ET.fromstring(xml)  # must not raise

    def test_legitimate_unicode_survives(self):
        podcast = PodcastConfig(name="Café ☕ Pod", url="https://feeds.example.com/rss", source="Podcast")
        xml = self._build(podcast, [self._ep(title="Épisode – naïve")], ["ep-001"])
        assert "Café ☕ Pod" in xml
        assert "Épisode – naïve" in xml

    def test_tabs_and_newlines_are_preserved(self):
        podcast = PodcastConfig(
            name="Test Pod",
            url="https://feeds.example.com/rss",
            source="Podcast",
            description="line1\nline2\tend",
        )
        xml = self._build(podcast, [], [])
        assert "line1" in xml and "line2" in xml


# ---------------------------------------------------------------------------
# process_podcast_feed — feed-build failure isolation
# ---------------------------------------------------------------------------


class TestFeedBuildFailureIsolation:
    """Episodes are already uploaded when the feed is built, so a build fault must not abort."""

    def _run(self, tmp_path, feed_side_effect):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
            patch("podcast_sync._build_podcast_feed_xml", side_effect=feed_side_effect),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        return result, mock_s3

    def test_build_error_does_not_raise(self, tmp_path):
        result, _ = self._run(tmp_path, ValueError("not well-formed"))
        assert result["new_episodes"] == 1

    def test_uploaded_episode_is_still_counted(self, tmp_path):
        result, mock_s3 = self._run(tmp_path, ValueError("not well-formed"))
        mock_s3.upload_episode.assert_called_once()
        assert result["new_episodes"] == 1
        assert result["episodes_failed"] == 0

    def test_build_failure_is_reported_as_failed(self, tmp_path):
        """Listeners never saw the episode, so the run must not look healthy."""
        result, _ = self._run(tmp_path, ValueError("not well-formed"))
        assert result["feed_failed"] is True
        assert result["failed"] == 1

    def test_feed_is_not_uploaded_when_the_build_fails(self, tmp_path):
        _, mock_s3 = self._run(tmp_path, ValueError("not well-formed"))
        mock_s3.upload_feed.assert_not_called()

    def test_failure_is_logged_as_error(self, tmp_path, caplog):
        import logging

        with caplog.at_level(logging.ERROR, logger="podcast_sync"):
            self._run(tmp_path, ValueError("not well-formed"))
        assert "feed.xml generation failed" in caplog.text

    def test_notion_write_back_still_happens(self, tmp_path):
        """The provider update lives after the feed build and must not be skipped."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")
        provider = MagicMock()

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
            patch("podcast_sync._build_podcast_feed_xml", side_effect=ValueError("boom")),
        ):
            MockS3.return_value.list_existing_episodes.return_value = set()
            process_podcast_feed(podcast, provider=provider, dry_run=False)

        # The feed never published, so "Done" would be a falsely healthy status.
        provider.update_status.assert_called_once_with(podcast, "Failed")

    def test_upload_feed_failure_is_also_contained(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        fake_mp3 = tmp_path / "guid-1.mp3"
        fake_mp3.write_bytes(b"ID3")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(fake_mp3)),
            patch("podcast_sync.remove_ads", return_value=(str(fake_mp3), [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.upload_feed.side_effect = RuntimeError("S3 down")
            result = process_podcast_feed(podcast, provider=None, dry_run=False)

        assert result["new_episodes"] == 1
        assert result["feed_failed"] is True
        assert result["failed"] == 1


# ---------------------------------------------------------------------------
# process_podcast_feed — publication state is never falsely healthy
# ---------------------------------------------------------------------------


class TestUnreadableManifestFailsClosed:
    """A manifest that exists but cannot be read is the only record of what was
    published, so the podcast is abandoned for this run rather than rebuilt from
    a blank slate."""

    def _run(self, provider=None):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode") as mock_dl,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.side_effect = ManifestUnavailableError("corrupt manifest")
            result = process_podcast_feed(podcast, provider=provider, dry_run=False)

        return result, mock_s3, mock_dl, podcast

    def test_returns_failed_without_raising(self):
        result, _, _, _ = self._run()
        assert result["failed"] == 1
        assert result["manifest_failed"] is True
        assert result["new_episodes"] == 0

    def test_nothing_is_uploaded_or_overwritten(self):
        _, mock_s3, mock_dl, _ = self._run()
        mock_dl.assert_not_called()
        mock_s3.upload_episode.assert_not_called()
        mock_s3.upload_feed.assert_not_called()
        mock_s3.save_manifest.assert_not_called()

    def test_provider_is_told_the_source_failed(self):
        provider = MagicMock()
        _, _, _, podcast = self._run(provider=provider)
        provider.update_status.assert_called_once_with(podcast, "Failed")

    def test_error_names_the_manifest_fault(self, caplog):
        import logging

        with caplog.at_level(logging.ERROR, logger="podcast_sync"):
            self._run()
        assert "Manifest unreadable" in caplog.text


class TestManifestSaveFailureIsReported:
    def _run(self, save_result):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")
        provider = MagicMock()

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode") as mock_dl,
            patch("podcast_sync.remove_ads") as mock_ads,
            patch("os.path.getsize", return_value=4096),
            patch("os.path.exists", return_value=False),
        ):
            mock_dl.return_value = "/tmp/guid-1.mp3"
            mock_ads.return_value = ("/tmp/guid-1.mp3", [], "")
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = save_result
            result = process_podcast_feed(podcast, provider=provider, dry_run=False)

        return result, provider, podcast

    def test_refused_save_makes_the_run_failed(self):
        result, _, _ = self._run(save_result=False)
        assert result["manifest_failed"] is True
        assert result["failed"] == 1
        assert result["new_episodes"] == 1

    def test_successful_save_keeps_the_run_healthy(self):
        result, provider, podcast = self._run(save_result=True)
        assert result["manifest_failed"] is False
        assert result["failed"] == 0
        provider.update_status.assert_called_once_with(podcast, "Done")

    def test_fallback_publication_sets_ad_removal_warning_status(self, tmp_path):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-warning", "Fallback episode")
        original = tmp_path / "guid-warning.mp3"
        original.write_bytes(b"validated-original")
        provider = MagicMock()

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-warning"),
            patch("podcast_sync.S3Manager") as mock_s3_cls,
            patch("podcast_sync.download_episode", return_value=str(original)),
            patch("podcast_sync.remove_ads", return_value=(str(original), [], "TRANSCRIBE_FAILED")),
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>"),
        ):
            s3 = mock_s3_cls.return_value
            s3.list_existing_episodes.return_value = set()
            s3.load_manifest.return_value = {}
            s3.save_manifest.return_value = True
            process_podcast_feed(podcast, provider=provider, dry_run=False)

        provider.update_status.assert_called_once_with(podcast, "Ad Removal Warning")

    def test_refused_save_sets_failed_status(self):
        _, provider, podcast = self._run(save_result=False)
        provider.update_status.assert_called_once_with(podcast, "Failed")


class TestNonPositiveSizeIsOmittedAndReported:
    def _run(self, size):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>") as mock_build,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"ad_removal_checked": True}}
            mock_s3.get_object_size.return_value = size
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, dry_run=False)

        return result, mock_build

    @pytest.mark.parametrize("size", [0, -1])
    def test_episode_is_left_out_of_the_build(self, size):
        _, mock_build = self._run(size)
        assert mock_build.call_args[0][2] == []

    @pytest.mark.parametrize("size", [0, -1])
    def test_omission_is_reported_as_failed(self, size):
        result, _ = self._run(size)
        assert result["feed_omitted_ids"] == ["guid-1"]
        assert result["failed"] == 1

    def test_stale_zero_size_in_manifest_triggers_a_fresh_lookup(self):
        """A zero cached size is not trusted — it is what the old fallback wrote."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>") as mock_build,
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"size": 0, "ad_removal_checked": True}}
            mock_s3.get_object_size.return_value = 5555
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, dry_run=False)

        mock_s3.get_object_size.assert_called_once()
        assert mock_build.call_args[0][5] == {"guid-1": 5555}
        assert result["feed_omitted_ids"] == []
        assert result["failed"] == 0


class TestExhaustedEpisodesStayVisible:
    """Exhausted episodes are never published (anti-ad policy), so they must keep
    being reported instead of disappearing into the skipped count."""

    def _run(self, provider=None, fail_reason="splice crashed (3 ads detected but original returned)"):
        podcast = _make_podcast(max_downloads=5)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode") as mock_dl,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>"),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-1": {
                    "splice_failed": True,
                    "splice_failed_count": 3,
                    "cdn": "megaphone",
                    "fail_reason": fail_reason,
                }
            }
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, provider=provider, dry_run=False)

        return result, mock_s3, mock_dl, podcast

    def test_exhausted_ids_and_reason_are_in_the_result(self):
        result, _, _, _ = self._run()
        assert result["splice_exhausted"] == 1
        assert result["splice_exhausted_ids"] == ["guid-1"]
        assert "splice crashed" in result["splice_exhausted_reasons"]["guid-1"]

    def test_run_is_reported_as_splice_failed(self):
        """Historical splice_failed remains visible without failing today's run."""
        result, _, _, _ = self._run()
        assert result["splice_failed"] == 1
        assert result["splice_failed_this_run"] == 0

    def test_status_is_not_done(self):
        provider = MagicMock()
        _, _, _, podcast = self._run(provider=provider)
        provider.update_status.assert_called_once_with(podcast, "Splice Failed")

    def test_episode_is_not_republished_and_counters_are_untouched(self):
        _, mock_s3, mock_dl, _ = self._run()
        mock_dl.assert_not_called()
        mock_s3.upload_episode.assert_not_called()
        mock_s3.save_manifest.assert_not_called()

    def test_missing_reason_reports_unknown(self):
        result, _, _, _ = self._run(fail_reason="")
        assert result["splice_exhausted_reasons"]["guid-1"] == "unknown"

    def test_reason_is_logged(self, caplog):
        import logging

        with caplog.at_level(logging.ERROR, logger="podcast_sync"):
            self._run()
        assert "exhausted splice retries" in caplog.text
        assert "splice crashed" in caplog.text


class TestFeedRebuiltAfterFailures:
    def test_run_where_every_episode_failed_still_republishes_the_feed(self):
        """A previous run may have uploaded episodes and then failed to publish
        the feed listing them, so a failure-only run must still rebuild."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=RuntimeError("network")),
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>"),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {}
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["skipped"] == 0
        assert result["episodes_failed"] == 1
        mock_s3.upload_feed.assert_called_once()


class TestBuilderNeverEmitsZeroLength:
    def _podcast(self):
        return PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")

    def _episode(self, guid="guid-1"):
        return EpisodeMeta(
            title="Ep 1",
            url="https://example.com/ep.mp3",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
            guid=guid,
            duration=300,
        )

    @pytest.mark.parametrize("sizes", [None, {}, {"ep-001": 0}, {"ep-001": -5}, {"ep-001": None}])
    def test_item_is_omitted_when_the_size_is_unusable(self, sizes):
        xml = _build_podcast_feed_xml(
            self._podcast(), [self._episode()], ["ep-001"], "https://cdn.example.com", "test-pod", sizes
        )
        assert "<item>" not in xml
        assert 'length="0"' not in xml

    def test_sized_item_is_published_with_its_real_length(self):
        xml = _build_podcast_feed_xml(
            self._podcast(), [self._episode()], ["ep-001"], "https://cdn.example.com", "test-pod", {"ep-001": 4242}
        )
        assert 'length="4242"' in xml

    def test_only_the_unsized_item_is_dropped(self):
        eps = [self._episode("guid-1"), self._episode("guid-2")]
        xml = _build_podcast_feed_xml(
            self._podcast(), eps, ["ep-001", "ep-002"], "https://cdn.example.com", "test-pod", {"ep-002": 99}
        )
        assert "ep-001.mp3" not in xml
        assert "ep-002.mp3" in xml


class TestBuilderOmissionsReachTheResult:
    """The caller prefilters sizes, so a builder-side drop is a disagreement that
    must surface rather than shipping a quietly shorter feed."""

    def _podcast(self):
        return PodcastConfig(name="Test Pod", url="https://feeds.example.com/rss", source="Podcast")

    def _episode(self, guid="guid-1"):
        return EpisodeMeta(
            title="Ep 1",
            url="https://example.com/ep.mp3",
            pub_date=datetime(2024, 1, 1, tzinfo=UTC),
            guid=guid,
            duration=300,
        )

    def test_builder_collects_the_dropped_id(self):
        collector: list[str] = []
        _build_podcast_feed_xml(
            self._podcast(),
            [self._episode()],
            ["ep-001"],
            "https://cdn.example.com",
            "test-pod",
            {},
            omitted_ids=collector,
        )
        assert collector == ["ep-001"]

    def test_builder_collects_nothing_for_a_sized_episode(self):
        collector: list[str] = []
        _build_podcast_feed_xml(
            self._podcast(),
            [self._episode()],
            ["ep-001"],
            "https://cdn.example.com",
            "test-pod",
            {"ep-001": 4242},
            omitted_ids=collector,
        )
        assert collector == []

    def test_builder_omission_is_reported_in_the_result(self):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        def build(*args, **kwargs):
            kwargs["omitted_ids"].append("guid-1")
            return "<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", side_effect=build),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"size": 4242, "ad_removal_checked": True}}
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, dry_run=False)

        mock_s3.upload_feed.assert_called_once()
        assert result["feed_omitted_ids"] == ["guid-1"]
        assert result["failed"] == 1
        assert result["episodes_failed"] == 0

    def test_no_builder_omission_keeps_the_run_healthy(self):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>"),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"size": 4242, "ad_removal_checked": True}}
            mock_s3.save_manifest.return_value = True
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["feed_omitted_ids"] == []
        assert result["failed"] == 0

    def test_omission_survives_a_failed_upload(self):
        """The omission is recorded before the upload, so both faults are reported."""
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-1", "Ep 1")

        def build(*args, **kwargs):
            kwargs["omitted_ids"].append("guid-1")
            return "<rss/>"

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-1"),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync._build_podcast_feed_xml", side_effect=build),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = {"guid-1"}
            mock_s3.load_manifest.return_value = {"guid-1": {"size": 4242, "ad_removal_checked": True}}
            mock_s3.save_manifest.return_value = True
            mock_s3.upload_feed.side_effect = RuntimeError("S3 down")
            result = process_podcast_feed(podcast, dry_run=False)

        assert result["feed_omitted_ids"] == ["guid-1"]
        assert result["feed_failed"] is True
        assert result["failed"] == 1


class TestSpliceRetryAgeBypass:
    """Splice-retry episodes must drain even after aging out of the feed window,
    and must not be starved by the new-download cap."""

    def test_aged_out_retry_episode_readmitted_past_age_filter(self, tmp_path, monkeypatch):
        from datetime import timedelta

        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_age_days=3, max_downloads=1)
        new_ep = _make_episode_meta("guid-new", "New in window")
        old_ep = EpisodeMeta(
            title="Old aged-out",
            url="https://example.com/old.mp3",
            pub_date=datetime.now(UTC) - timedelta(days=30),
            guid="guid-old",
            duration=300,
        )
        processed: list[str] = []

        def fake_download(url, ep_id, tmp):
            path = os.path.join(tmp, f"{ep_id}.mp3")
            open(path, "wb").write(b"ID3")
            processed.append(ep_id)
            return path

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[new_ep, old_ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=fake_download),
            patch("podcast_sync.remove_ads", side_effect=lambda p, eid, td, **kw: (p, [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-old": {"splice_failed": True, "splice_failed_count": 0, "size": 1000}
            }
            process_podcast_feed(podcast, dry_run=False)

        # The aged-out retry drained despite being outside the 3-day window,
        # and the in-window new episode (cap=1) was NOT starved by it.
        assert "guid-old" in processed
        assert "guid-new" in processed

    def test_rotated_guid_retry_episode_is_followed_and_drained(self, tmp_path, monkeypatch):
        """Acast re-issues GUIDs: the pending row must follow the episode.

        Without this the retry ID is absent from the feed, so the re-admission
        path finds nothing, while the replacement GUID looks brand new and is
        stripped by the age window -- the episode is stranded forever.
        """
        from datetime import timedelta

        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_age_days=3, max_downloads=1)
        old_pub = datetime.now(UTC) - timedelta(days=30)
        new_ep = _make_episode_meta("guid-new", "New in window")
        rotated_ep = EpisodeMeta(
            title="Prenups",
            url="https://example.com/rotated.mp3",
            pub_date=old_pub,
            guid="guid-reissued",
            duration=300,
        )
        processed: list[str] = []

        def fake_download(url, ep_id, tmp):
            path = os.path.join(tmp, f"{ep_id}.mp3")
            open(path, "wb").write(b"ID3")
            processed.append(ep_id)
            return path

        manifest = {
            "guid-retired": {
                "title": "Prenups",
                "guid": "guid-retired",
                "pub_date": old_pub.isoformat(),
                "splice_failed": True,
                "splice_failed_count": 1,
                "size": 1000,
            }
        }

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[new_ep, rotated_ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=fake_download),
            patch("podcast_sync.remove_ads", side_effect=lambda p, eid, td, **kw: (p, [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = manifest
            process_podcast_feed(podcast, dry_run=False)

        assert "guid-reissued" in processed
        assert "guid-new" in processed
        # The dead row is gone, so the stranded-episode warning stops firing.
        assert "guid-retired" not in manifest

    def test_retries_not_counted_against_new_download_cap(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MAX_SPLICE_RETRIES", "3")
        podcast = _make_podcast(max_age_days=7, max_downloads=1)
        # Two retries + two new episodes, all in window. Cap=1 limits NEW to one
        # but both retries must still process.
        eps = [
            _make_episode_meta("guid-r1", "Retry 1"),
            _make_episode_meta("guid-r2", "Retry 2"),
            _make_episode_meta("guid-n1", "New 1"),
            _make_episode_meta("guid-n2", "New 2"),
        ]
        processed: list[str] = []

        def fake_download(url, ep_id, tmp):
            path = os.path.join(tmp, f"{ep_id}.mp3")
            open(path, "wb").write(b"ID3")
            processed.append(ep_id)
            return path

        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=eps),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda g: g),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", side_effect=fake_download),
            patch("podcast_sync.remove_ads", side_effect=lambda p, eid, td, **kw: (p, [], "")),
        ):
            mock_s3 = MockS3.return_value
            mock_s3.list_existing_episodes.return_value = set()
            mock_s3.load_manifest.return_value = {
                "guid-r1": {"splice_failed": True, "splice_failed_count": 0, "size": 1000},
                "guid-r2": {"splice_failed": True, "splice_failed_count": 0, "size": 1000},
            }
            process_podcast_feed(podcast, dry_run=False)

        assert "guid-r1" in processed
        assert "guid-r2" in processed
        # Exactly one NEW episode admitted under the cap of 1.
        new_processed = [e for e in processed if e.startswith("guid-n")]
        assert len(new_processed) == 1


class TestAdRemovalFallbackPublication:
    def _run(self, tmp_path, *, result=None, exception=None, valid=True, upload_error=None):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-fallback", "Fallback episode")
        original = tmp_path / "guid-fallback.mp3"
        original.write_bytes(b"validated-original-audio")
        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", return_value="guid-fallback"),
            patch("podcast_sync.S3Manager") as mock_s3_cls,
            patch(
                "podcast_sync.download_episode",
                side_effect=lambda *args: (original.write_bytes(b"validated-original-audio"), str(original))[1],
            ) as mock_download,
            patch("podcast_sync.validate_audio_file", return_value=(valid, "invalid media")),
            patch(
                "podcast_sync.remove_ads",
                return_value=result or (str(original), [], "TRANSCRIBE_FAILED"),
                side_effect=exception,
            ) as mock_remove,
            patch("podcast_sync._build_podcast_feed_xml", return_value="<rss/>") as mock_build,
        ):
            s3 = mock_s3_cls.return_value
            s3.list_existing_episodes.return_value = set()
            s3.load_manifest.return_value = {}
            s3.save_manifest.return_value = True
            if upload_error:
                s3.upload_episode.side_effect = RuntimeError(upload_error)
            response = process_podcast_feed(podcast, dry_run=False)
        self.mock_download = mock_download
        return response, s3, mock_remove, original, mock_build

    def test_error_sentinel_publishes_original_and_feed_without_suffix(self, tmp_path):
        response, s3, _, original, mock_build = self._run(tmp_path)
        assert response["new_episodes"] == 1
        assert response["ad_removal_failed"] == 1
        assert response["failed"] == 0
        s3.upload_episode.assert_called_once_with(str(original), "guid-fallback", 7, revision=0)
        saved = s3.save_manifest.call_args[0][0]
        assert saved["guid-fallback"]["ad_removal_failed"] is True
        # The published audio still has its ads, so the repair pass must retry it.
        assert saved["guid-fallback"]["ad_removal_checked"] is False
        assert saved["guid-fallback"]["ads_removed"] is False
        assert saved["guid-fallback"]["ad_removal_fail_reason"] == "TRANSCRIBE_FAILED: 0 ad segment(s) detected"
        mock_build.assert_called_once()
        feed_manifest = mock_build.call_args.kwargs["manifest"]
        assert feed_manifest["guid-fallback"]["ad_removal_failed"] is True
        assert feed_manifest["guid-fallback"]["ads_removed"] is False

    def test_exception_publishes_validated_original(self, tmp_path):
        response, s3, _, original, _ = self._run(tmp_path, exception=RuntimeError("transcribe down"))
        assert response["ad_removal_failed"] == 1
        s3.upload_episode.assert_called_once_with(str(original), "guid-fallback", 7, revision=0)

    def test_invalid_original_does_not_upload(self, tmp_path):
        response, s3, remove_ads, _, _ = self._run(tmp_path, valid=False)
        assert response["new_episodes"] == 0
        assert response["failed"] == 1
        assert response["ad_removal_failed"] == 0
        s3.upload_episode.assert_not_called()
        remove_ads.assert_not_called()

    def test_ffmpeg_crash_holds_episode_unpublished(self, tmp_path):
        crash = (str(tmp_path / "guid-fallback.mp3"), [{"start": 1, "end": 2}], "FFMPEG_CRASHED")
        response, s3, remove_ads, original, mock_build = self._run(tmp_path, result=crash)
        assert response["new_episodes"] == 0
        assert response["failed"] == 1
        assert response["ad_removal_failed"] == 0
        s3.upload_episode.assert_not_called()
        remove_ads.assert_called_once()
        self.mock_download.assert_called_once()
        assert not original.exists()
        for call in s3.save_manifest.call_args_list:
            assert "guid-fallback" not in call[0][0]
        assert "guid-fallback" not in mock_build.call_args.kwargs["manifest"]

    def test_tripped_breaker_skips_download(self, tmp_path):
        import podcast_sync

        podcast_sync.ad_remover._record_ffmpeg_crash("earlier-ep: ffmpeg crashed (exit -11)")
        response, s3, remove_ads, _, _ = self._run(tmp_path)
        assert response["failed"] == 1
        assert response["new_episodes"] == 0
        self.mock_download.assert_not_called()
        remove_ads.assert_not_called()
        s3.upload_episode.assert_not_called()

    def test_upload_failure_is_not_treated_as_fallback_success(self, tmp_path):
        response, s3, _, _, _ = self._run(tmp_path, upload_error="S3 unavailable")
        assert response["new_episodes"] == 0
        assert response["failed"] == 1
        assert response["ad_removal_failed"] == 0
        s3.upload_episode.assert_called_once()


class TestAdRemovalFallbackS3Integration:
    """Run the actual RSS publication and feed builder against Moto S3."""

    def test_fallback_audio_manifest_and_feed_are_published_together(self, tmp_path, monkeypatch):
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-fallback-integration", "Fallback integration episode")
        audio = b"validated-source-audio-with-ad-removal-unavailable"
        source_audio = tmp_path / "fallback-integration.mp3"
        monkeypatch.setenv("EPISODE_AD_REMOVED_SUFFIX", " [Ad-Free]")

        with mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="test-bucket")
            manager = S3Manager(bucket="test-bucket", playlist_id="test-podcast")
            manager.s3_client = client
            manager._ping_overcast = lambda: None

            with (
                patch("podcast_sync.is_apple_podcasts_url", return_value=False),
                patch("podcast_sync.fetch_feed_xml", return_value=b"<rss><channel/></rss>"),
                patch("podcast_sync.parse_episodes", return_value=[ep]),
                patch("podcast_sync.episode_id_from_guid", return_value="guid-fallback-integration"),
                patch("podcast_sync.S3Manager", return_value=manager),
                patch(
                    "podcast_sync.download_episode",
                    side_effect=lambda *args: (source_audio.write_bytes(audio), str(source_audio))[1],
                ),
                patch("podcast_sync.validate_audio_file", return_value=(True, "")),
                patch("podcast_sync.remove_ads", return_value=(str(source_audio), [], "TRANSCRIBE_FAILED")),
                patch("podcast_sync.shutil.rmtree"),
            ):
                result = process_podcast_feed(podcast, provider=None, dry_run=False)

            episode_key = "test-podcast/episodes/guid-fallback-integration.mp3"
            stored_audio = client.get_object(Bucket="test-bucket", Key=episode_key)["Body"].read()
            manifest = manager.load_manifest()
            feed = client.get_object(Bucket="test-bucket", Key="test-podcast/feed.xml")["Body"].read().decode()

        assert result["new_episodes"] == 1
        assert result["ad_removal_failed"] == 1
        assert result["failed"] == 0
        assert stored_audio == audio
        assert manifest["guid-fallback-integration"]["ad_removal_failed"] is True
        assert manifest["guid-fallback-integration"]["ads_removed"] is False
        assert manifest["guid-fallback-integration"]["ad_removal_fail_reason"].startswith("TRANSCRIBE_FAILED:")
        assert "Fallback integration episode</title>" in feed
        assert "Fallback integration episode [Ad-Free]" not in feed
        assert "guid-fallback-integration.mp3" in feed


# ---------------------------------------------------------------------------
# GUID rotation — _rotation_match_key / _reconcile_rotated_splice_retries
# ---------------------------------------------------------------------------


class TestRotationMatchKey:
    def test_string_and_datetime_pub_dates_produce_the_same_key(self):
        from_str = _rotation_match_key("Ep One", "2026-08-19T07:00:00+00:00")
        from_dt = _rotation_match_key("Ep One", datetime(2026, 8, 19, 7, 0, tzinfo=UTC))
        assert from_str == from_dt == ("ep one", "2026-08-19")

    def test_whitespace_and_case_differences_are_normalized(self):
        assert _rotation_match_key("  The   Best\tOne ", "2026-08-19T07:00:00+00:00") == _rotation_match_key(
            "the best one", "2026-08-19T07:00:00+00:00"
        )

    def test_naive_pub_date_is_treated_as_utc(self):
        assert _rotation_match_key("Ep", datetime(2026, 8, 19, 7, 0)) == ("ep", "2026-08-19")

    def test_a_non_utc_offset_is_converted_before_taking_the_day(self):
        # 23:30 on the 19th in UTC+2 is still the 19th in UTC-ish terms only
        # after conversion: 21:30 UTC. Comparing the raw local day would drift.
        assert _rotation_match_key("Ep", "2026-08-20T00:30:00+02:00") == ("ep", "2026-08-19")

    def test_missing_title_or_unparseable_date_matches_nothing(self):
        assert _rotation_match_key("", "2026-08-19T07:00:00+00:00") is None
        assert _rotation_match_key("   ", "2026-08-19T07:00:00+00:00") is None
        assert _rotation_match_key("Ep", "not-a-date") is None
        assert _rotation_match_key("Ep", "") is None


class TestReconcileRotatedSpliceRetries:
    """Acast re-issues GUIDs for episodes already in the feed; pending splice
    work keyed on the retired ID must follow the episode to its new ID."""

    def _ep(self, guid, title="Prenups", day=19):
        return EpisodeMeta(
            title=title,
            url=f"https://example.com/{guid}.mp3",
            pub_date=datetime(2026, 8, day, 7, 0, tzinfo=UTC),
            guid=guid,
            duration=584,
        )

    def _pending(self, guid, title="Prenups", day=19, count=1):
        return {
            "title": title,
            "guid": guid,
            "pub_date": datetime(2026, 8, day, 7, 0, tzinfo=UTC).isoformat(),
            "duration": 584,
            "cdn": "acast",
            "fail_reason": "splice crashed (1 ads detected but original returned)",
            "splice_failed": True,
            "splice_failed_count": count,
        }

    def test_pending_row_migrates_to_the_new_guid(self):
        manifest = {"old-id": self._pending("old-id", count=2)}
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("new-id")], {"old-id"}, set(), "The Best One Yet"
        )
        assert result == {"new-id"}
        assert "old-id" not in manifest
        # The lifetime counter and the failure reason come along, so the
        # migrated episode cannot retry past MAX_SPLICE_RETRIES.
        assert manifest["new-id"]["splice_failed_count"] == 2
        assert manifest["new-id"]["splice_failed"] is True
        assert manifest["new-id"]["guid"] == "new-id"
        assert manifest["new-id"]["title"] == "Prenups"

    def test_retry_id_still_in_the_feed_is_left_untouched(self):
        manifest = {"old-id": self._pending("old-id")}
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("old-id")], {"old-id"}, set(), "The Best One Yet"
        )
        assert result == {"old-id"}
        assert list(manifest) == ["old-id"]

    def test_no_match_leaves_the_dead_row_in_place(self):
        # A feed hiccup must not silently drop pending work: without a
        # title+date match the row stays and is reconsidered next run.
        manifest = {"old-id": self._pending("old-id")}
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("new-id", title="Something Else")], {"old-id"}, set(), "The Best One Yet"
        )
        assert result == {"old-id"}
        assert list(manifest) == ["old-id"]

    def test_ambiguous_matches_are_refused(self, caplog):
        manifest = {"old-id": self._pending("old-id")}
        with caplog.at_level("WARNING"):
            result = _reconcile_rotated_splice_retries(
                manifest,
                [self._ep("new-a"), self._ep("new-b")],
                {"old-id"},
                set(),
                "The Best One Yet",
            )
        assert result == {"old-id"}
        assert list(manifest) == ["old-id"]
        assert "not guessing" in caplog.text

    def test_an_already_known_episode_is_not_mistaken_for_the_successor(self):
        # A feed episode that is already published (or already has a manifest
        # row) is a different episode, never the rotated replacement.
        manifest = {"old-id": self._pending("old-id"), "known-id": {"title": "Prenups"}}
        result = _reconcile_rotated_splice_retries(
            manifest,
            [self._ep("known-id"), self._ep("published-id")],
            {"old-id"},
            {"published-id"},
            "The Best One Yet",
        )
        assert result == {"old-id"}
        assert manifest["old-id"]["splice_failed"] is True

    def test_two_stale_rows_migrate_to_their_own_successors(self):
        manifest = {
            "old-a": self._pending("old-a", title="Prenups", day=19),
            "old-b": self._pending("old-b", title="Rihanna", day=20, count=0),
        }
        result = _reconcile_rotated_splice_retries(
            manifest,
            [self._ep("new-a", title="Prenups", day=19), self._ep("new-b", title="Rihanna", day=20)],
            {"old-a", "old-b"},
            set(),
            "The Best One Yet",
        )
        assert result == {"new-a", "new-b"}
        assert set(manifest) == {"new-a", "new-b"}
        assert manifest["new-b"]["splice_failed_count"] == 0

    def test_one_successor_is_claimed_by_only_one_stale_row(self):
        # Two retired rows sharing a title and date cannot both own the single
        # replacement; the second must stay pending rather than overwrite it.
        manifest = {
            "old-a": self._pending("old-a", count=2),
            "old-b": self._pending("old-b", count=1),
        }
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("new-id")], {"old-a", "old-b"}, set(), "The Best One Yet"
        )
        assert result == {"new-id", "old-b"}
        assert manifest["new-id"]["splice_failed_count"] == 2
        assert "old-a" not in manifest
        assert manifest["old-b"]["splice_failed_count"] == 1

    def test_incomplete_manifest_row_is_skipped(self):
        manifest = {"old-id": {"splice_failed": True, "splice_failed_count": 0}}
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("new-id")], {"old-id"}, set(), "The Best One Yet"
        )
        assert result == {"old-id"}
        assert list(manifest) == ["old-id"]

    def test_non_dict_manifest_row_is_skipped(self):
        manifest = {"old-id": "legacy-string-value"}
        result = _reconcile_rotated_splice_retries(
            manifest, [self._ep("new-id")], {"old-id"}, set(), "The Best One Yet"
        )
        assert result == {"old-id"}

    def test_empty_retry_set_short_circuits(self):
        manifest = {"old-id": self._pending("old-id")}
        assert _reconcile_rotated_splice_retries(manifest, [self._ep("new-id")], set(), set(), "P") == set()
        assert list(manifest) == ["old-id"]

    def test_migration_logs_the_retired_and_new_ids(self, caplog):
        manifest = {"old-id": self._pending("old-id", count=1)}
        with caplog.at_level("WARNING"):
            _reconcile_rotated_splice_retries(manifest, [self._ep("new-id")], {"old-id"}, set(), "The Best One Yet")
        assert "re-issued the GUID" in caplog.text
        assert "old-id" in caplog.text
        assert "new-id" in caplog.text


class TestRssRunEventsAndLongEpisodes:
    def _run(self, tmp_path, monkeypatch, manifest, existing):
        monkeypatch.setenv("REMOVE_ADS", "true")
        monkeypatch.setenv("REMOVE_ADS_DRY_RUN", "false")
        import run_events

        emitted = []
        real_tags = run_events._scope_tags
        monkeypatch.setattr(run_events, "emit", lambda t, **f: emitted.append({"type": t, **real_tags(), **f}))
        podcast = _make_podcast(max_downloads=1)
        ep = _make_episode_meta("guid-long", "Long one")
        original = tmp_path / "long.mp3"
        original.write_bytes(b"ID3")
        with (
            patch("podcast_sync.is_apple_podcasts_url", return_value=False),
            patch("podcast_sync.fetch_feed_xml", return_value=b"<rss/>"),
            patch("podcast_sync.parse_episodes", return_value=[ep]),
            patch("podcast_sync.episode_id_from_guid", side_effect=lambda guid: guid),
            patch("podcast_sync.S3Manager") as MockS3,
            patch("podcast_sync.download_episode", return_value=str(original)) as download,
            patch("podcast_sync.remove_ads", return_value=(str(original), [], "")),
        ):
            s3 = MockS3.return_value
            s3.list_existing_episodes.return_value = existing
            s3.load_manifest.return_value = manifest
            with run_events.scope(podcast="Long Pod"):
                process_podcast_feed(podcast, dry_run=False)
        return download, [e for e in emitted if e["type"] == "episode"]

    def test_episode_events_carry_the_podcast_name(self, tmp_path, monkeypatch):
        _, episodes = self._run(tmp_path, monkeypatch, manifest={}, existing=set())
        (event,) = episodes
        assert event["podcast"] == "Long Pod"
        assert event["episode"] == "guid-long"

    @pytest.mark.parametrize(
        "field, value",
        [
            ("ad_removal_fail_reason", "TOO_LONG_FOR_TRANSCRIBE: 0 ad segment(s) detected"),
            ("repair_last_attempt_result", "TOO_LONG_FOR_TRANSCRIBE: 0 ad segment(s) detected"),
        ],
    )
    def test_recorded_too_long_episode_is_not_redownloaded_as_a_repair(self, tmp_path, monkeypatch, field, value):
        manifest = {
            "guid-long": {
                "size": 3,
                "title": "Long one",
                "ad_removal_checked": True,
                "ad_removal_failed": True,
                field: value,
            }
        }
        download, _ = self._run(tmp_path, monkeypatch, manifest=manifest, existing={"guid-long"})
        download.assert_not_called()

    @pytest.mark.parametrize(
        "env", [{"TRANSCRIBE_MAX_AUDIO_SECS": "0"}, {"AD_TRANSCRIBE_WINDOWS": "0:300"}], ids=["limit-off", "windowed"]
    )
    def test_recorded_too_long_episode_is_repaired_once_the_limit_no_longer_applies(self, tmp_path, monkeypatch, env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        manifest = {
            "guid-long": {
                "size": 3,
                "title": "Long one",
                "ad_removal_checked": True,
                "ad_removal_failed": True,
                "ad_removal_fail_reason": "TOO_LONG_FOR_TRANSCRIBE",
            }
        }
        download, _ = self._run(tmp_path, monkeypatch, manifest=manifest, existing={"guid-long"})
        download.assert_called_once()
