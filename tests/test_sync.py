"""Unit tests for the sync orchestration module."""

import logging
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

# Imported at module scope on purpose: an installed ``ytdlp_plugins.extractor``
# package shadows this project's ``extractor`` module once yt-dlp has loaded its
# plugins, so a late in-function import can resolve to the wrong module.
import orchestrator
from downloader import MediaForbiddenError
from extractor import BotDetectedError, ExtractionError
from models import PlaylistMeta, VideoEntry
from s3_manager import ManifestUnavailableError
from sync import _rebuild_feed, _reconcile, process_playlist

# A date that is always recent (2 days ago) for tests that expect downloads
_RECENT_DATE = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y%m%d")


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_playlist_meta(title="Test Playlist"):
    return PlaylistMeta(
        title=title,
        description="A test playlist",
        uploader="Test Channel",
        channel_url="https://youtube.com/@TestChannel",
        webpage_url="https://youtube.com/playlist?list=PLtest",
        playlist_id="PLtest",
    )


def _make_video(video_id="vid001", duration=300, upload_date=None):
    if upload_date is None:
        upload_date = _RECENT_DATE
    return VideoEntry(
        video_id=video_id,
        title=f"Video {video_id}",
        description="",
        duration=duration,
        upload_date=upload_date,
        thumbnail="https://img.youtube.com/vi/vid001/0.jpg",
        webpage_url=f"https://www.youtube.com/watch?v={video_id}",
        playlist_index=1,
    )


def _make_s3_manager(existing=None):
    s3 = MagicMock()
    s3.list_existing_episodes.return_value = set(existing or [])
    s3.upload_episode.return_value = "PLtest/episodes/vid001.mp3"
    s3.upload_feed.return_value = "PLtest/feed.xml"
    s3.get_object_size.return_value = 1024
    return s3


@pytest.fixture(autouse=True)
def _fake_mp3_size(monkeypatch):
    """Tests download to fake paths that never exist, but sync now stats the file
    before upload so the manifest records the published byte size.  Report a
    plausible size by default; the tests about stat failures patch it themselves."""
    real_getsize = os.path.getsize

    def getsize(path):
        if str(path).endswith(".mp3"):
            return 2048
        return real_getsize(path)

    monkeypatch.setattr(os.path, "getsize", getsize)


BASE_ENV = {
    "S3_BUCKET": "test-bucket",
    "CLOUDFRONT_BASE": "https://cdn.example.com",
    "MAX_DOWNLOADS_PER_RUN": "10",
    "MAX_AGE_DAYS": "30",
    "SLEEP_BETWEEN_DOWNLOADS": "0",
}


# ---------------------------------------------------------------------------
# process_playlist — configuration / validation
# ---------------------------------------------------------------------------


class TestProcessPlaylistConfig:
    def test_raises_if_s3_bucket_not_set(self):
        with patch.dict(os.environ, {"CLOUDFRONT_BASE": "https://cdn.example.com"}, clear=True):
            with pytest.raises(ValueError, match="S3_BUCKET"):
                process_playlist("https://youtube.com/playlist?list=PLtest")

    def test_raises_if_cloudfront_base_not_set(self):
        with patch.dict(os.environ, {"S3_BUCKET": "bucket"}, clear=True):
            with pytest.raises(ValueError, match="CLOUDFRONT_BASE"):
                process_playlist("https://youtube.com/playlist?list=PLtest")

    def test_reads_max_downloads_from_env(self):
        env = {**BASE_ENV, "MAX_DOWNLOADS_PER_RUN": "2"}
        playlist_meta = _make_playlist_meta()
        video_entries = [_make_video(f"vid{i:03d}") for i in range(5)]

        with patch.dict(os.environ, env, clear=True):
            with (
                patch("sync.S3Manager") as mock_s3_cls,
                patch("sync.extract_playlist", return_value=(playlist_meta, video_entries)),
                patch(
                    "sync.extract_video_metadata",
                    return_value={
                        "upload_date": "20240101",
                        "description": "",
                        "thumbnail": "",
                        "duration": 300,
                        "title": "",
                    },
                ),
                patch("sync.download_and_convert") as mock_dl,
                patch("sync.build_episode_metadata", return_value=[]),
                patch("sync.generate_rss", return_value="<rss/>"),
                patch("sync.shutil.rmtree"),
            ):
                s3 = _make_s3_manager()
                mock_s3_cls.return_value = s3

                def fake_dl(url, vid, tmp):
                    path = f"/tmp/PLtest/{vid}.mp3"
                    return path

                mock_dl.side_effect = fake_dl

                with patch("os.makedirs"), patch("os.remove"):
                    process_playlist("https://youtube.com/playlist?list=PLtest")

                # Should download at most 2
                assert mock_dl.call_count <= 2


# ---------------------------------------------------------------------------
# process_playlist — happy path
# ---------------------------------------------------------------------------


class TestProcessPlaylistHappyPath:
    def _run(self, video_entries, existing=None, meta_override=None, env_override=None):
        playlist_meta = _make_playlist_meta()
        env = {**(env_override or BASE_ENV)}
        meta = meta_override or {
            "upload_date": _RECENT_DATE,
            "description": "A description",
            "thumbnail": "https://img.youtube.com/vi/vid001/0.jpg",
            "duration": 300,
            "title": "Video Title",
        }

        with (
            patch.dict(os.environ, env, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, video_entries)),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager(existing=existing)
            mock_s3_cls.return_value = s3

            def fake_dl(url, vid, tmp):
                return f"/tmp/PLtest/{vid}.mp3"

            mock_dl.side_effect = fake_dl
            result = process_playlist("https://youtube.com/playlist?list=PLtest")
            return result, mock_dl, s3

    def test_returns_correct_keys(self):
        videos = [_make_video("vid001")]
        result, _, _ = self._run(videos)
        assert set(result.keys()) == {
            "playlist_id",
            "new_episodes",
            "skipped_old",
            "unavailable",
            "failed",
            "episodes_failed",
            "forbidden",
            "manifest_failed",
            "feed_failed",
            "feed_omitted_ids",
            "bot_detected",
            "ad_removal_failed",
            "repairs_succeeded",
            "repairs_failed",
            "total_episodes",
            "elapsed_seconds",
        }

    def test_downloads_new_episode(self):
        videos = [_make_video("vid001")]
        result, mock_dl, _ = self._run(videos)
        assert mock_dl.call_count == 1
        assert result["new_episodes"] == 1

    def test_recent_published_no_ads_check_is_persisted(self, monkeypatch):
        video = _make_video("vid001")
        playlist_meta = _make_playlist_meta()
        with (
            patch.dict(os.environ, {**BASE_ENV, "REMOVE_ADS": "true", "REMOVE_ADS_DRY_RUN": "false"}, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch(
                "sync.extract_video_metadata",
                return_value={
                    "upload_date": _RECENT_DATE,
                    "description": "",
                    "thumbnail": "",
                    "duration": 300,
                    "title": "",
                },
            ),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager(existing=["vid001"])
            s3.load_manifest.return_value = {"vid001": {"size": 123}}
            mock_s3_cls.return_value = s3
            result = process_playlist("https://youtube.com/playlist?list=PLtest")

        s3.upload_episode.assert_called_once()
        saved_manifest = s3.save_manifest.call_args[0][0]
        assert saved_manifest["vid001"]["ad_removal_checked"] is True
        assert saved_manifest["vid001"]["ads_removed"] is False
        assert result["repairs_succeeded"] == 1

    def test_skips_already_existing_episode(self):
        videos = [_make_video("vid001")]
        result, mock_dl, _ = self._run(
            videos,
            existing=["vid001"],
            env_override={**BASE_ENV, "REMOVE_ADS": "false"},
        )
        assert mock_dl.call_count == 0
        assert result["new_episodes"] == 0

    def test_skips_video_with_no_duration(self):
        videos = [_make_video("vid001", duration=None)]
        result, mock_dl, _ = self._run(videos)
        assert mock_dl.call_count == 0

    def test_skips_video_with_zero_duration(self):
        videos = [_make_video("vid001", duration=0)]
        result, mock_dl, _ = self._run(videos)
        assert mock_dl.call_count == 0

    def test_empty_playlist_returns_zero_new(self):
        result, mock_dl, _ = self._run([])
        assert result["new_episodes"] == 0
        assert mock_dl.call_count == 0

    def test_playlist_id_returned_correctly(self):
        videos = [_make_video("vid001")]
        result, _, _ = self._run(videos)
        assert result["playlist_id"] == "PLtest"

    def test_failed_download_counted(self):
        videos = [_make_video("vid001")]
        playlist_meta = _make_playlist_meta()

        with patch.dict(os.environ, BASE_ENV, clear=True):
            with (
                patch("sync.S3Manager") as mock_s3_cls,
                patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
                patch(
                    "sync.extract_video_metadata",
                    return_value={
                        "upload_date": _RECENT_DATE,
                        "description": "",
                        "thumbnail": "",
                        "duration": 300,
                        "title": "",
                    },
                ),
                patch("sync.download_and_convert", side_effect=Exception("Network error")),
                patch("sync.build_episode_metadata", return_value=[]),
                patch("sync.generate_rss", return_value="<rss/>"),
                patch("sync.shutil.rmtree"),
                patch("os.makedirs"),
                patch("os.remove"),
            ):
                s3 = _make_s3_manager()
                mock_s3_cls.return_value = s3
                result = process_playlist("https://youtube.com/playlist?list=PLtest")
                assert result["failed"] == 1
                assert result["new_episodes"] == 0

    def test_multiple_videos_all_downloaded(self):
        videos = [_make_video(f"vid{i:03d}") for i in range(3)]
        result, mock_dl, _ = self._run(videos)
        assert mock_dl.call_count == 3
        assert result["new_episodes"] == 3


# ---------------------------------------------------------------------------
# process_playlist — age filtering
# ---------------------------------------------------------------------------


class TestProcessPlaylistAgeFiltering:
    def test_skips_old_episode(self):
        """Episodes older than max_age_days should be skipped."""
        old_date = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y%m%d")
        videos = [_make_video("vid001", upload_date=old_date)]
        playlist_meta = _make_playlist_meta()
        env = {**BASE_ENV, "MAX_AGE_DAYS": "30"}

        with (
            patch.dict(os.environ, env, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
            patch(
                "sync.extract_video_metadata",
                return_value={
                    "upload_date": old_date,
                    "description": "",
                    "thumbnail": "",
                    "duration": 300,
                    "title": "Old Video",
                },
            ),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3
            result = process_playlist("https://youtube.com/playlist?list=PLtest")
            assert mock_dl.call_count == 0
            assert result["skipped_old"] == 1

    def test_downloads_recent_episode(self):
        """Episodes within max_age_days should be downloaded."""
        recent_date = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y%m%d")
        videos = [_make_video("vid001", upload_date=recent_date)]
        playlist_meta = _make_playlist_meta()
        env = {**BASE_ENV, "MAX_AGE_DAYS": "30"}

        with (
            patch.dict(os.environ, env, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
            patch(
                "sync.extract_video_metadata",
                return_value={
                    "upload_date": recent_date,
                    "description": "",
                    "thumbnail": "",
                    "duration": 300,
                    "title": "Recent Video",
                },
            ),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3

            def fake_dl(url, vid, tmp):
                return f"/tmp/PLtest/{vid}.mp3"

            mock_dl.side_effect = fake_dl
            result = process_playlist("https://youtube.com/playlist?list=PLtest")
            assert mock_dl.call_count == 1
            assert result["new_episodes"] == 1

    def test_per_podcast_max_age_override(self):
        """max_age_days kwarg overrides the env var."""
        # Video is 15 days old — within env MAX_AGE_DAYS=30 but outside override=10
        old_date = (datetime.now(UTC) - timedelta(days=15)).strftime("%Y%m%d")
        videos = [_make_video("vid001", upload_date=old_date)]
        playlist_meta = _make_playlist_meta()
        env = {**BASE_ENV, "MAX_AGE_DAYS": "30"}

        with (
            patch.dict(os.environ, env, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
            patch(
                "sync.extract_video_metadata",
                return_value={
                    "upload_date": old_date,
                    "description": "",
                    "thumbnail": "",
                    "duration": 300,
                    "title": "Mid-age video",
                },
            ),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3
            result = process_playlist(
                "https://youtube.com/playlist?list=PLtest",
                max_age_days=10,
            )
            assert mock_dl.call_count == 0
            assert result["skipped_old"] == 1


# ---------------------------------------------------------------------------
# process_playlist — sleep between downloads
# ---------------------------------------------------------------------------


class TestProcessPlaylistSleep:
    def test_raises_on_negative_sleep_between(self):
        with patch.dict(os.environ, BASE_ENV, clear=True):
            with pytest.raises(ValueError, match="sleep_between must be >= 0"):
                process_playlist(
                    "https://youtube.com/playlist?list=PLtest",
                    sleep_between=-1,
                )

    def test_sleeps_between_downloads(self):
        videos = [_make_video(f"vid{i:03d}") for i in range(2)]
        playlist_meta = _make_playlist_meta()
        env = {**BASE_ENV, "SLEEP_BETWEEN_DOWNLOADS": "1"}

        with patch.dict(os.environ, env, clear=True):
            with (
                patch("sync.S3Manager") as mock_s3_cls,
                patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
                patch(
                    "sync.extract_video_metadata",
                    return_value={
                        "upload_date": _RECENT_DATE,
                        "description": "",
                        "thumbnail": "",
                        "duration": 300,
                        "title": "",
                    },
                ),
                patch("sync.download_and_convert") as mock_dl,
                patch("sync.validate_audio_file", return_value=(True, "")),
                patch("sync.remove_ads", side_effect=lambda p, *a, **kw: (p, [], "")),
                patch("sync.build_episode_metadata", return_value=[]),
                patch("sync.generate_rss", return_value="<rss/>"),
                patch("sync.time.sleep") as mock_sleep,
                patch("sync.shutil.rmtree"),
                patch("os.makedirs"),
                patch("os.remove"),
            ):
                s3 = _make_s3_manager()
                mock_s3_cls.return_value = s3

                def fake_dl(url, vid, tmp):
                    return f"/tmp/PLtest/{vid}.mp3"

                mock_dl.side_effect = fake_dl
                process_playlist("https://youtube.com/playlist?list=PLtest")
                # Sleep should be called once (between 2 downloads, not after last)
                mock_sleep.assert_called_once_with(1)

    def test_no_sleep_when_zero(self):
        videos = [_make_video(f"vid{i:03d}") for i in range(2)]
        playlist_meta = _make_playlist_meta()
        env = {**BASE_ENV, "SLEEP_BETWEEN_DOWNLOADS": "0"}

        with patch.dict(os.environ, env, clear=True):
            with (
                patch("sync.S3Manager") as mock_s3_cls,
                patch("sync.extract_playlist", return_value=(playlist_meta, videos)),
                patch(
                    "sync.extract_video_metadata",
                    return_value={
                        "upload_date": _RECENT_DATE,
                        "description": "",
                        "thumbnail": "",
                        "duration": 300,
                        "title": "",
                    },
                ),
                patch("sync.download_and_convert") as mock_dl,
                patch("sync.validate_audio_file", return_value=(True, "")),
                patch("sync.remove_ads", side_effect=lambda p, *a, **kw: (p, [], "")),
                patch("sync.build_episode_metadata", return_value=[]),
                patch("sync.generate_rss", return_value="<rss/>"),
                patch("sync.time.sleep") as mock_sleep,
                patch("sync.shutil.rmtree"),
                patch("os.makedirs"),
                patch("os.remove"),
            ):
                s3 = _make_s3_manager()
                mock_s3_cls.return_value = s3

                def fake_dl(url, vid, tmp):
                    return f"/tmp/PLtest/{vid}.mp3"

                mock_dl.side_effect = fake_dl
                process_playlist("https://youtube.com/playlist?list=PLtest")
                mock_sleep.assert_not_called()


# ---------------------------------------------------------------------------
# process_playlist — dry-run mode
# ---------------------------------------------------------------------------


class TestProcessPlaylistDryRun:
    def _run_dry(self, video_entries, existing=None, meta_override=None):
        playlist_meta = _make_playlist_meta()
        meta = meta_override or {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 300,
            "title": "Video Title",
        }

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, video_entries)),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager(existing=existing)
            mock_s3_cls.return_value = s3
            result = process_playlist(
                "https://youtube.com/playlist?list=PLtest",
                dry_run=True,
            )
            return result, mock_dl, s3

    def test_dry_run_does_not_call_download(self):
        videos = [_make_video("vid001")]
        result, mock_dl, s3 = self._run_dry(videos)
        mock_dl.assert_not_called()

    def test_dry_run_does_not_upload_to_s3(self):
        videos = [_make_video("vid001")]
        result, mock_dl, s3 = self._run_dry(videos)
        s3.upload_episode.assert_not_called()

    def test_dry_run_does_not_call_reconcile_methods(self):
        videos = [_make_video("vid001")]
        result, mock_dl, s3 = self._run_dry(videos)
        s3.delete_episode.assert_not_called()
        s3.upload_feed.assert_not_called()

    def test_dry_run_counts_would_be_new(self):
        """new_episodes should reflect planned downloads, not actual ones."""
        videos = [_make_video("vid001"), _make_video("vid002")]
        result, _, _ = self._run_dry(videos)
        assert result["new_episodes"] == 2

    def test_dry_run_empty_playlist(self):
        result, mock_dl, _ = self._run_dry([])
        assert result["new_episodes"] == 0
        mock_dl.assert_not_called()


# ---------------------------------------------------------------------------
# _rebuild_feed
# ---------------------------------------------------------------------------


class TestRebuildFeed:
    def test_lists_s3_builds_and_uploads_feed(self):
        s3 = _make_s3_manager(existing=["vid001", "vid002"])
        videos = [_make_video("vid001"), _make_video("vid002")]
        playlist_meta = _make_playlist_meta()

        with (
            patch("sync.build_episode_metadata", return_value=[]) as mock_build,
            patch("sync.generate_rss", return_value="<rss/>") as mock_gen,
        ):
            count = _rebuild_feed(s3, videos, "https://cdn.example.com", "PLtest", playlist_meta)
            mock_build.assert_called_once()
            mock_gen.assert_called_once()
            s3.upload_feed.assert_called_once_with("<rss/>")
            assert count == 0  # no episodes in mocked return

    def test_returns_episode_count(self):
        s3 = _make_s3_manager(existing=["vid001"])
        videos = [_make_video("vid001")]
        playlist_meta = _make_playlist_meta()
        fake_episode = MagicMock()

        with (
            patch("sync.build_episode_metadata", return_value=[fake_episode, fake_episode]),
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            count = _rebuild_feed(s3, videos, "https://cdn.example.com", "PLtest", playlist_meta)
            assert count == 2


# ---------------------------------------------------------------------------
# _reconcile
# ---------------------------------------------------------------------------


class TestReconcile:
    def test_does_not_delete_old_episodes_by_age(self):
        """Age-based deletion is now handled by S3 lifecycle — reconcile must not delete by age."""
        old_date = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y%m%d")
        video = _make_video("vid001", upload_date=old_date)
        s3 = _make_s3_manager(existing=["vid001"])
        s3.list_existing_episodes.return_value = {"vid001"}

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [video], "https://cdn.example.com", "PLtest", _make_playlist_meta())
            # vid001 is still in the playlist — must NOT be deleted even if old
            s3.delete_episode.assert_not_called()

    def test_deletes_orphaned_s3_files(self):
        """S3 files not in the playlist anymore should be removed."""
        # S3 has vid_orphan, playlist only has vid001
        s3 = _make_s3_manager(existing=["vid_orphan"])
        s3.list_existing_episodes.side_effect = [
            {"vid_orphan"},  # initial list
            {"vid_orphan"},  # orphan check
            set(),  # after orphan deletion
        ]
        video = _make_video("vid001")

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [video], "https://cdn.example.com", "PLtest", _make_playlist_meta())
            s3.delete_episode.assert_called_with("vid_orphan")

    def test_rebuilds_feed_after_reconcile(self):
        s3 = _make_s3_manager(existing=[])
        s3.list_existing_episodes.return_value = set()

        with (
            patch("sync.build_episode_metadata", return_value=[]) as mock_build,
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            _reconcile(s3, [], "https://cdn.example.com", "PLtest", _make_playlist_meta())
            mock_build.assert_called_once()
            s3.upload_feed.assert_called_once()

    def test_handles_delete_exception_gracefully(self):
        """Deletion failures (orphan) should not crash reconcile."""
        # vid_orphan is in S3 but not in playlist — orphan delete fails
        s3 = _make_s3_manager(existing=["vid_orphan"])
        s3.delete_episode.side_effect = Exception("S3 error")
        s3.list_existing_episodes.side_effect = [
            {"vid_orphan"},  # initial list
            {"vid_orphan"},  # orphan check
            {"vid_orphan"},  # feed rebuild
        ]
        video = _make_video("vid001")  # different video — vid_orphan is orphan

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            # Should not raise
            _reconcile(s3, [video], "https://cdn.example.com", "PLtest", _make_playlist_meta())

    def test_no_deletions_when_no_orphans(self):
        """No deletions should happen when all S3 files are still in the playlist."""
        recent_date = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y%m%d")
        video = _make_video("vid001", upload_date=recent_date)
        s3 = _make_s3_manager(existing=["vid001"])
        s3.list_existing_episodes.return_value = {"vid001"}

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [video], "https://cdn.example.com", "PLtest", _make_playlist_meta())
            s3.delete_episode.assert_not_called()


# ---------------------------------------------------------------------------
# _reconcile — orphan-deletion safety guard
# ---------------------------------------------------------------------------


class TestOrphanDeletionGuard:
    """extract_playlist swallows errors, so a degraded response must not delete the catalogue."""

    def test_empty_playlist_never_deletes(self):
        """0 entries means extraction failed, not that the playlist was emptied."""
        s3 = _make_s3_manager(existing=["vid001", "vid002"])
        s3.list_existing_episodes.return_value = {"vid001", "vid002"}

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        s3.delete_episode.assert_not_called()

    def test_empty_playlist_still_rebuilds_feed_from_s3(self):
        s3 = _make_s3_manager(existing=["vid001"])
        s3.list_existing_episodes.return_value = {"vid001"}

        with (
            patch("sync.build_episode_metadata", return_value=[]) as mock_build,
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            _reconcile(s3, [], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        mock_build.assert_called_once()
        s3.upload_feed.assert_called_once()

    def test_partial_extraction_over_ratio_is_refused(self):
        """1 of 5 videos returned would orphan 4/5 (80%) — above the 50% default limit."""
        existing = [f"vid00{i}" for i in range(1, 6)]
        s3 = _make_s3_manager(existing=existing)
        s3.list_existing_episodes.return_value = set(existing)

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [_make_video("vid001")], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        s3.delete_episode.assert_not_called()

    def test_refusal_is_logged_as_error(self, caplog):
        existing = [f"vid00{i}" for i in range(1, 6)]
        s3 = _make_s3_manager(existing=existing)
        s3.list_existing_episodes.return_value = set(existing)

        with (
            caplog.at_level(logging.ERROR, logger="sync"),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            _reconcile(s3, [_make_video("vid001")], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        assert "Refusing to delete" in caplog.text

    def test_deletion_under_ratio_proceeds(self):
        """4 of 5 videos returned orphans 1/5 (20%) — normal churn, must still reconcile."""
        existing = [f"vid00{i}" for i in range(1, 6)]
        s3 = _make_s3_manager(existing=existing)
        s3.list_existing_episodes.return_value = set(existing)
        videos = [_make_video(f"vid00{i}") for i in range(1, 5)]

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, videos, "https://cdn.example.com", "PLtest", _make_playlist_meta())

        s3.delete_episode.assert_called_once_with("vid005")

    def test_small_catalogue_below_min_orphans_still_deletes(self):
        """A 2-of-2 orphan batch is 100% but only 2 files — under RECONCILE_MIN_ORPHANS."""
        s3 = _make_s3_manager(existing=["old1", "old2"])
        s3.list_existing_episodes.return_value = {"old1", "old2"}

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [_make_video("vid001")], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        assert s3.delete_episode.call_count == 2

    def test_ratio_limit_is_configurable(self, monkeypatch):
        """Raising RECONCILE_MAX_ORPHAN_RATIO lets an operator force the deletion through."""
        monkeypatch.setenv("RECONCILE_MAX_ORPHAN_RATIO", "0.99")
        existing = [f"vid00{i}" for i in range(1, 6)]
        s3 = _make_s3_manager(existing=existing)
        s3.list_existing_episodes.return_value = set(existing)

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [_make_video("vid001")], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        assert s3.delete_episode.call_count == 4

    def test_min_orphans_is_configurable(self, monkeypatch):
        monkeypatch.setenv("RECONCILE_MIN_ORPHANS", "1")
        s3 = _make_s3_manager(existing=["old1", "old2"])
        s3.list_existing_episodes.return_value = {"old1", "old2"}

        with patch("sync.build_episode_metadata", return_value=[]), patch("sync.generate_rss", return_value="<rss/>"):
            _reconcile(s3, [_make_video("vid001")], "https://cdn.example.com", "PLtest", _make_playlist_meta())

        s3.delete_episode.assert_not_called()


# ---------------------------------------------------------------------------
# process_playlist — live_status filtering (Step 3 & Step 4)
# ---------------------------------------------------------------------------


class TestLiveStatusFiltering:
    """Tests for upcoming/live video filtering and unavailable video handling."""

    def _base_env(self):
        return {
            "S3_BUCKET": "test-bucket",
            "CLOUDFRONT_BASE": "https://cdn.example.com",
            "MAX_DOWNLOADS_PER_RUN": "10",
            "MAX_AGE_DAYS": "30",
            "SLEEP_BETWEEN_DOWNLOADS": "0",
        }

    def _make_video_with_live_status(self, video_id="vid001", live_status=None):
        return VideoEntry(
            video_id=video_id,
            title=f"Video {video_id}",
            description="",
            duration=300,
            upload_date=_RECENT_DATE,
            thumbnail="https://img.youtube.com/vi/vid001/0.jpg",
            webpage_url=f"https://www.youtube.com/watch?v={video_id}",
            playlist_index=1,
            live_status=live_status,
        )

    def test_skips_is_upcoming_in_step3(self):
        """Video with live_status='is_upcoming' should be filtered in Step 3 (no metadata call)."""
        upcoming = self._make_video_with_live_status("vid001", live_status="is_upcoming")

        with (
            patch.dict("os.environ", self._base_env()),
            patch("sync.extract_playlist", return_value=(_make_playlist_meta(), [upcoming])),
            patch("sync.extract_video_metadata") as mock_meta,
            patch("sync.S3Manager", return_value=_make_s3_manager()),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.build_episode_metadata", return_value=[]),
        ):
            process_playlist("https://youtube.com/playlist?list=PLtest")
            # If filtered in Step 3, extract_video_metadata should NOT be called for this video
            mock_meta.assert_not_called()

    def test_skips_is_live_in_step3(self):
        """Video with live_status='is_live' should be filtered in Step 3 (no metadata call)."""
        live = self._make_video_with_live_status("vid002", live_status="is_live")

        with (
            patch.dict("os.environ", self._base_env()),
            patch("sync.extract_playlist", return_value=(_make_playlist_meta(), [live])),
            patch("sync.extract_video_metadata") as mock_meta,
            patch("sync.S3Manager", return_value=_make_s3_manager()),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.build_episode_metadata", return_value=[]),
        ):
            process_playlist("https://youtube.com/playlist?list=PLtest")
            mock_meta.assert_not_called()

    def test_skips_is_upcoming_in_step4_metadata(self):
        """Video passes Step 3 (no live_status) but metadata returns is_upcoming → skipped."""
        video = _make_video("vid003")  # no live_status set — passes Step 3

        meta = {
            "id": "vid003",
            "title": "Video vid003",
            "description": "",
            "duration": 300,
            "upload_date": _RECENT_DATE,
            "thumbnail": "https://img.youtube.com/vi/vid003/0.jpg",
            "webpage_url": "https://www.youtube.com/watch?v=vid003",
            "live_status": "is_upcoming",
        }

        s3 = _make_s3_manager()

        with (
            patch.dict("os.environ", self._base_env()),
            patch("sync.extract_playlist", return_value=(_make_playlist_meta(), [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.S3Manager", return_value=s3),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.build_episode_metadata", return_value=[]),
        ):
            process_playlist("https://youtube.com/playlist?list=PLtest")
            # Download should NOT be called since video is still upcoming
            mock_dl.assert_not_called()

    def test_skips_none_metadata_counts_unavailable(self):
        """extract_video_metadata returning None → video silently skipped, no download attempted."""
        video = _make_video("vid004")  # passes Step 3

        s3 = _make_s3_manager()

        with (
            patch.dict("os.environ", self._base_env()),
            patch("sync.extract_playlist", return_value=(_make_playlist_meta(), [video])),
            patch("sync.extract_video_metadata", return_value=None),
            patch("sync.S3Manager", return_value=s3),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.build_episode_metadata", return_value=[]),
        ):
            # Should not raise
            process_playlist("https://youtube.com/playlist?list=PLtest")
            # No download attempted for unavailable video
            mock_dl.assert_not_called()


# ---------------------------------------------------------------------------
# process_playlist — episode_title/duration_secs forwarded to remove_ads
# ---------------------------------------------------------------------------


class TestProcessPlaylistSummaryIntegration:
    """Verify remove_ads is called with episode metadata and summary is persisted."""

    def _base_env(self):
        return dict(BASE_ENV)

    def test_remove_ads_called_with_episode_title_and_duration(self):
        """remove_ads receives episode_title and duration_secs from the video entry."""
        video = _make_video("vid001", duration=900)
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 900,
            "title": "My Episode Title",
        }

        captured_kwargs: dict = {}

        def fake_remove_ads(mp3, vid, tmp, **kwargs):
            captured_kwargs.update(kwargs)
            return (mp3, [], "")

        with (
            patch.dict(os.environ, self._base_env(), clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", side_effect=fake_remove_ads),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3
            process_playlist("https://youtube.com/playlist?list=PLtest")

        assert captured_kwargs.get("episode_title") == "My Episode Title"
        assert captured_kwargs.get("duration_secs") == 900

    def test_summary_saved_to_manifest_when_returned(self):
        """When remove_ads returns a non-empty summary, it is stored in the manifest."""
        video = _make_video("vid001", duration=600)
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Summarised Episode",
        }

        with (
            patch.dict(os.environ, self._base_env(), clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], "Great episode summary")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.load_manifest.return_value = {}  # real dict so setdefault() works
            mock_s3_cls.return_value = s3
            process_playlist("https://youtube.com/playlist?list=PLtest")

        # Manifest saved with summary
        s3.save_manifest.assert_called()
        saved_manifest = s3.save_manifest.call_args[0][0]
        assert saved_manifest["vid001"]["summary"] == "Great episode summary"

    def test_empty_summary_not_saved_to_manifest(self):
        """When remove_ads returns empty summary, no 'summary' key is added to manifest."""
        video = _make_video("vid001", duration=600)
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Unsummarised Episode",
        }

        with (
            patch.dict(os.environ, self._base_env(), clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.load_manifest.return_value = {}  # real dict so setdefault() works
            mock_s3_cls.return_value = s3
            process_playlist("https://youtube.com/playlist?list=PLtest")

        # Manifest saved but no summary key added
        s3.save_manifest.assert_called()
        saved_manifest = s3.save_manifest.call_args[0][0]
        assert "summary" not in saved_manifest.get("vid001", {})

    @pytest.mark.parametrize("error_code", ["TRANSCRIBE_FAILED", "DETECT_FAILED", "SPLICE_FAILED"])
    def test_error_code_not_saved_as_summary(self, error_code):
        """remove_ads error codes must never be stored as episode summaries in the manifest."""
        video = _make_video("vid001", duration=600)
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Failed Episode",
        }

        with (
            patch.dict(os.environ, self._base_env(), clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], error_code)),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.load_manifest.return_value = {}
            mock_s3_cls.return_value = s3
            process_playlist("https://youtube.com/playlist?list=PLtest")

        saved_manifest = s3.save_manifest.call_args[0][0]
        assert "summary" not in saved_manifest.get("vid001", {}), (
            f"Error code {error_code!r} should not be stored as a summary"
        )


# ---------------------------------------------------------------------------
# process_playlist — extraction faults vs genuinely unavailable videos
# ---------------------------------------------------------------------------


class TestExtractionFaultAccounting:
    """A broken extractor must be reported as a failure, never as a silent skip.

    Regression guard: an ``ExtractionError`` used to surface as
    "video unavailable" with ``failed=0``, so a total YouTube outage looked
    identical to "no new episodes".
    """

    def _run(self, metadata_side_effect, videos=None, dry_run=False):
        playlist_meta = _make_playlist_meta()
        video_entries = videos if videos is not None else [_make_video("vid001")]

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, video_entries)),
            patch("sync.extract_video_metadata", side_effect=metadata_side_effect),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3
            mock_dl.side_effect = lambda url, vid, tmp: f"/tmp/PLtest/{vid}.mp3"
            result = process_playlist("https://youtube.com/playlist?list=PLtest", dry_run=dry_run)
            return result, mock_dl

    def test_extraction_error_counts_as_failure_not_unavailable(self):
        result, mock_dl = self._run(ExtractionError("Requested format is not available"))

        assert result["failed"] == 1
        assert result["unavailable"] == 0
        assert result["new_episodes"] == 0
        assert mock_dl.call_count == 0, "must not attempt a download after extraction failed"

    def test_extraction_error_is_logged_as_retryable(self, caplog):
        with caplog.at_level(logging.ERROR, logger="sync"):
            self._run(ExtractionError("Requested format is not available"))

        assert "EXTRACTION FAILED" in caplog.text
        assert "retried next run" in caplog.text

    def test_extraction_error_does_not_abort_remaining_candidates(self):
        """Unlike bot detection, a per-video fault must not stop the run."""
        good = {
            "upload_date": _RECENT_DATE,
            "description": "",
            "thumbnail": "",
            "duration": 300,
            "title": "Video Title",
        }
        result, mock_dl = self._run(
            [ExtractionError("boom"), good],
            videos=[_make_video("vid001"), _make_video("vid002")],
        )

        assert result["failed"] == 1
        assert result["new_episodes"] == 1
        assert mock_dl.call_count == 1

    def test_unavailable_video_still_reported_separately(self):
        result, mock_dl = self._run([None])

        assert result["unavailable"] == 1
        assert result["failed"] == 0
        assert mock_dl.call_count == 0

    def test_unavailable_count_is_in_the_summary_line(self, caplog):
        with caplog.at_level(logging.WARNING, logger="sync"):
            self._run([None])

        summaries = [r for r in caplog.records if "SYNC SUMMARY" in r.getMessage()]
        assert len(summaries) == 1
        assert "unavailable=1" in summaries[0].getMessage()
        assert summaries[0].levelno == logging.WARNING, "a silent skip must be escalated above INFO so it is visible"

    def test_clean_run_summary_stays_at_info(self, caplog):
        good = {
            "upload_date": _RECENT_DATE,
            "description": "",
            "thumbnail": "",
            "duration": 300,
            "title": "Video Title",
        }
        with caplog.at_level(logging.INFO, logger="sync"):
            self._run([good])

        summaries = [r for r in caplog.records if "SYNC SUMMARY" in r.getMessage()]
        assert len(summaries) == 1
        assert "unavailable=0" in summaries[0].getMessage()
        assert summaries[0].levelno == logging.INFO

    def test_bot_detection_still_takes_precedence_over_unavailable(self, caplog):
        with caplog.at_level(logging.INFO, logger="sync"):
            self._run(
                [None, BotDetectedError("blocked")],
                videos=[_make_video("vid001"), _make_video("vid002")],
            )

        summaries = [r for r in caplog.records if "SYNC SUMMARY" in r.getMessage()]
        assert summaries[0].levelno == logging.ERROR
        assert "bot_detected=True" in summaries[0].getMessage()

    def test_extraction_error_reported_in_dry_run_too(self):
        result, mock_dl = self._run(ExtractionError("boom"), dry_run=True)

        assert result["failed"] == 1
        assert mock_dl.call_count == 0


# ---------------------------------------------------------------------------
# Publication state: persisted size, manifest save, feed omissions
# ---------------------------------------------------------------------------


class TestPublishedSizeIsPersisted:
    """The feed needs a size fallback when a later HEAD fails, so the bytes that
    were actually uploaded are recorded at upload time."""

    def _run(self, *, getsize=None, save_manifest=True, generate_rss="<rss/>"):
        video = _make_video("vid001", duration=600)
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Episode",
        }

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", side_effect=generate_rss),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.list_existing_episodes.side_effect = [set(), {"vid001"}, {"vid001"}]
            s3.load_manifest.return_value = {}
            s3.save_manifest.return_value = save_manifest
            mock_s3_cls.return_value = s3
            if getsize is not None:
                with patch("os.path.getsize", side_effect=getsize):
                    result = process_playlist("https://youtube.com/playlist?list=PLtest")
            else:
                result = process_playlist("https://youtube.com/playlist?list=PLtest")

        return result, s3

    def test_size_is_stored_in_the_manifest(self):
        result, s3 = self._run()
        saved = s3.save_manifest.call_args[0][0]
        assert saved["vid001"]["size"] == 2048
        assert saved["vid001"]["ads_removed"] is False
        assert result["new_episodes"] == 1

    def test_stat_failure_fails_the_episode_without_publishing(self):
        result, s3 = self._run(getsize=OSError("stat failed"))
        assert result["episodes_failed"] == 1
        assert result["new_episodes"] == 0
        s3.upload_episode.assert_not_called()

    def test_empty_file_is_not_published(self):
        result, s3 = self._run(getsize=lambda path: 0)
        assert result["episodes_failed"] == 1
        s3.upload_episode.assert_not_called()

    def test_no_untrustworthy_size_is_recorded_on_stat_failure(self):
        _, s3 = self._run(getsize=OSError("stat failed"))
        for call in s3.save_manifest.call_args_list:
            assert "size" not in call[0][0].get("vid001", {})

    def test_refused_manifest_save_is_reported(self):
        result, _ = self._run(save_manifest=False)
        assert result["manifest_failed"] is True
        assert result["failed"] == 1
        assert result["episodes_failed"] == 0

    def test_successful_manifest_save_keeps_the_run_healthy(self):
        result, _ = self._run(save_manifest=True)
        assert result["manifest_failed"] is False
        assert result["failed"] == 0

    def test_feed_build_failure_is_reported_without_raising(self):
        result, s3 = self._run(generate_rss=ValueError("invalid XML"))
        assert result["feed_failed"] is True
        assert result["failed"] == 1
        s3.upload_feed.assert_not_called()


class TestFeedOmissionsAreReported:
    def _run(self, omitted):
        video = _make_video("vid001")
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Episode",
        }

        def fake_build(*args, **kwargs):
            if kwargs.get("omitted_ids") is not None:
                kwargs["omitted_ids"].extend(omitted)
            return []

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert", return_value="/tmp/vid001.mp3"),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.remove_ads", return_value=("/tmp/vid001.mp3", [], "")),
            patch("sync.build_episode_metadata", side_effect=fake_build),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.load_manifest.return_value = {}
            s3.save_manifest.return_value = True
            mock_s3_cls.return_value = s3
            return process_playlist("https://youtube.com/playlist?list=PLtest")

    def test_omitted_episode_makes_the_run_failed(self):
        result = self._run(["vid999"])
        assert result["feed_omitted_ids"] == ["vid999"]
        assert result["failed"] == 1
        assert result["episodes_failed"] == 0

    def test_no_omissions_keeps_the_run_healthy(self):
        result = self._run([])
        assert result["feed_omitted_ids"] == []
        assert result["failed"] == 0


class TestReconcileReportsDegradation:
    def test_rebuild_feed_forwards_the_omission_collector(self):
        s3 = _make_s3_manager(existing=["vid001"])
        collector: list[str] = []

        with (
            patch("sync.build_episode_metadata", return_value=[]) as mock_build,
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            _rebuild_feed(
                s3,
                [_make_video("vid001")],
                "https://cdn.example.com",
                "PLtest",
                _make_playlist_meta(),
                omitted_ids=collector,
            )

        assert mock_build.call_args.kwargs["omitted_ids"] is collector

    def test_mismatch_warning_names_its_causes(self, caplog):
        s3 = _make_s3_manager(existing=["vid001", "vid002", "gone"])

        def _build(*args, duplicate_ids, unlisted_ids, omitted_ids, **kwargs):
            duplicate_ids.append("vid002")
            unlisted_ids.append("gone")
            return [MagicMock()]

        with (
            patch("sync.build_episode_metadata", side_effect=_build),
            patch("sync.generate_rss", return_value="<rss/>"),
            caplog.at_level("WARNING", logger="sync"),
        ):
            _rebuild_feed(
                s3,
                [_make_video("vid001"), _make_video("vid002")],
                "https://cdn.example.com",
                "PLtest",
                _make_playlist_meta(),
                omitted_ids=[],
            )

        (warning,) = [r.getMessage() for r in caplog.records if "MISMATCH" in r.getMessage()]
        assert "feed=1, S3=3" in warning
        assert "duplicate titles=1 [vid002]" in warning
        assert "not in playlist=1 [gone]" in warning
        assert "no size=0" in warning

    def test_reconcile_reports_a_refused_manifest_save(self):
        s3 = _make_s3_manager(existing=["vid001"])
        s3.save_manifest.return_value = False

        with (
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            report = _reconcile(
                s3,
                [_make_video("vid001")],
                "https://cdn.example.com",
                "PLtest",
                _make_playlist_meta(),
                manifest={"stale-id": {"size": 1}},
            )

        assert report["manifest_saved"] is False
        assert report["omitted_ids"] == []

    def test_reconcile_reports_a_clean_run(self):
        s3 = _make_s3_manager(existing=["vid001"])
        s3.save_manifest.return_value = True

        with (
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
        ):
            report = _reconcile(
                s3,
                [_make_video("vid001")],
                "https://cdn.example.com",
                "PLtest",
                _make_playlist_meta(),
                manifest={},
            )

        assert report == {"manifest_saved": True, "feed_failed": False, "omitted_ids": []}


class TestUnreadableManifestFailsClosed:
    """The manifest is the only record of what is already published, so an
    unreadable one abandons the playlist instead of rebuilding from a blank slate."""

    def _run(self):
        video = _make_video("vid001")
        playlist_meta = _make_playlist_meta()
        meta = {
            "upload_date": _RECENT_DATE,
            "description": "desc",
            "thumbnail": "",
            "duration": 600,
            "title": "Episode",
        }

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch("sync.extract_video_metadata", return_value=meta),
            patch("sync.download_and_convert") as mock_dl,
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree") as mock_rmtree,
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            s3.load_manifest.side_effect = ManifestUnavailableError("corrupt manifest")
            mock_s3_cls.return_value = s3
            result = process_playlist("https://youtube.com/playlist?list=PLtest")

        return result, s3, mock_dl, mock_rmtree

    def test_returns_a_failed_result_instead_of_raising(self):
        result, _, _, _ = self._run()
        assert result["failed"] == 1
        assert result["manifest_failed"] is True
        assert result["new_episodes"] == 0

    def test_result_shape_matches_a_normal_run(self):
        result, _, _, _ = self._run()
        assert {"playlist_id", "new_episodes", "failed", "bot_detected", "total_episodes"} <= set(result)

    def test_nothing_is_downloaded_uploaded_or_overwritten(self):
        _, s3, mock_dl, _ = self._run()
        mock_dl.assert_not_called()
        s3.upload_episode.assert_not_called()
        s3.upload_feed.assert_not_called()
        s3.save_manifest.assert_not_called()

    def test_temp_dir_is_cleaned_up(self):
        _, _, _, mock_rmtree = self._run()
        mock_rmtree.assert_called_once()

    def test_fault_is_logged_as_an_error(self, caplog):
        with caplog.at_level(logging.ERROR, logger="sync"):
            self._run()
        assert "Manifest unreadable" in caplog.text


class TestAdRemovalFallbackPublication:
    def _run(
        self,
        tmp_path,
        *,
        remove_ads_result=None,
        remove_ads_error=None,
        valid=True,
        upload_error=None,
        existing=None,
        manifest=None,
    ):
        video = _make_video("vid-fallback")
        playlist_meta = _make_playlist_meta()
        original = tmp_path / "vid-fallback.mp3"
        original.write_bytes(b"validated-original-audio")
        if remove_ads_error:
            remove_ads_effect = RuntimeError(remove_ads_error)
        else:
            remove_ads_effect = None
        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, [video])),
            patch(
                "sync.extract_video_metadata",
                return_value={
                    "upload_date": _RECENT_DATE,
                    "description": "",
                    "thumbnail": "",
                    "duration": 300,
                    "title": video.title,
                },
            ),
            patch("sync.download_and_convert", return_value=str(original)) as mock_download,
            patch("sync.validate_audio_file", return_value=(valid, "invalid media")),
            patch(
                "sync.remove_ads",
                return_value=remove_ads_result or (str(original), [], "TRANSCRIBE_FAILED"),
                side_effect=remove_ads_effect,
            ) as mock_remove,
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager(existing)
            s3.load_manifest.return_value = manifest if manifest is not None else {}
            if upload_error:
                s3.upload_episode.side_effect = RuntimeError(upload_error)
            mock_s3_cls.return_value = s3
            result = process_playlist("https://youtube.com/playlist?list=PLtest")
        self.mock_download = mock_download
        return result, s3, mock_remove, original

    def test_error_sentinel_publishes_validated_original_and_records_warning(self, tmp_path):
        result, s3, remove_ads, original = self._run(tmp_path)
        assert result["new_episodes"] == 1
        assert result["ad_removal_failed"] == 1
        assert result["failed"] == 0
        s3.upload_episode.assert_called_once_with(str(original), "vid-fallback", 30, revision=0)
        saved = s3.save_manifest.call_args[0][0]
        assert saved["vid-fallback"]["ad_removal_failed"] is True
        assert saved["vid-fallback"]["ads_removed"] is False
        remove_ads.assert_called_once()

    def test_exception_publishes_validated_original(self, tmp_path):
        result, s3, _, original = self._run(tmp_path, remove_ads_error="bedrock unavailable")
        assert result["ad_removal_failed"] == 1
        s3.upload_episode.assert_called_once_with(str(original), "vid-fallback", 30, revision=0)

    def test_invalid_original_fails_closed(self, tmp_path):
        result, s3, remove_ads, _ = self._run(tmp_path, valid=False)
        assert result["new_episodes"] == 0
        assert result["failed"] == 1
        assert result["ad_removal_failed"] == 0
        s3.upload_episode.assert_not_called()
        remove_ads.assert_not_called()

    def test_fallback_publish_leaves_episode_unchecked(self, tmp_path):
        _, s3, _, _ = self._run(tmp_path)
        assert s3.save_manifest.call_args[0][0]["vid-fallback"]["ad_removal_checked"] is False

    def test_ffmpeg_crash_holds_episode_unpublished(self, tmp_path):
        crash = (str(tmp_path / "vid-fallback.mp3"), [{"start": 1, "end": 2}], "FFMPEG_CRASHED")
        result, s3, remove_ads, _ = self._run(tmp_path, remove_ads_result=crash)
        assert result["new_episodes"] == 0
        assert result["failed"] == 1
        assert result["ad_removal_failed"] == 0
        s3.upload_episode.assert_not_called()
        remove_ads.assert_called_once()
        for call in s3.save_manifest.call_args_list:
            assert "vid-fallback" not in call[0][0]

    def test_tripped_breaker_skips_download(self, tmp_path):
        import sync

        sync.ad_remover._record_ffmpeg_crash("earlier-ep: ffmpeg crashed (exit -11)")
        result, s3, remove_ads, _ = self._run(tmp_path)
        assert result["failed"] == 1
        assert result["new_episodes"] == 0
        self.mock_download.assert_not_called()
        remove_ads.assert_not_called()
        s3.upload_episode.assert_not_called()

    @pytest.mark.parametrize(
        ("entry", "requeued"),
        [
            ({"ad_removal_checked": True, "ad_removal_failed": True}, True),
            ({"ad_removal_checked": True, "ad_removal_failed": False}, False),
            ({"ads_removed": True, "ad_removal_failed": True}, False),
        ],
    )
    def test_repair_requeues_fallback_published_original(self, tmp_path, entry, requeued):
        self._run(tmp_path, existing={"vid-fallback"}, manifest={"vid-fallback": dict(entry)})
        assert self.mock_download.called is requeued

    def test_upload_failure_remains_failure(self, tmp_path):
        result, s3, _, _ = self._run(tmp_path, upload_error="S3 unavailable")
        assert result["new_episodes"] == 0
        assert result["failed"] == 1
        assert result["ad_removal_failed"] == 0
        s3.upload_episode.assert_called_once()


class TestForbiddenMediaAccounting:
    """A 403 on the media URL must reach the status, not just the traceback.

    Production symptom: a handful of YouTube entries failed every run with
    ``HTTP Error 403: Forbidden`` after the metadata had extracted cleanly, and
    Notion only ever said "Failed" - indistinguishable from a bad feed, an
    ffmpeg hold or an upload error, so each investigation started by reading the
    log. The count is now carried out of the pipeline so the status can name it.
    """

    def _run(self, download_side_effect, videos=None):
        playlist_meta = _make_playlist_meta()
        video_entries = videos if videos is not None else [_make_video("vid001")]
        good_meta = {
            "upload_date": _RECENT_DATE,
            "description": "",
            "thumbnail": "",
            "duration": 300,
            "title": "Video Title",
        }

        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(playlist_meta, video_entries)),
            patch("sync.extract_video_metadata", return_value=good_meta),
            patch("sync.download_and_convert", side_effect=download_side_effect) as mock_dl,
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            s3 = _make_s3_manager()
            mock_s3_cls.return_value = s3
            result = process_playlist("https://youtube.com/playlist?list=PLtest")
            return result, mock_dl

    def test_forbidden_download_is_counted_separately(self):
        result, _ = self._run(MediaForbiddenError("HTTP 403 on every client"))

        assert result["forbidden"] == 1
        assert result["failed"] == 1, "still a failure, so the run cannot report success"
        assert result["unavailable"] == 0, "the video exists; only its media URL was refused"
        assert result["new_episodes"] == 0

    def test_ordinary_failures_do_not_set_the_counter(self):
        result, _ = self._run(Exception("Network error"))

        assert result["forbidden"] == 0
        assert result["failed"] == 1

    def test_the_run_continues_to_the_next_candidate(self):
        """One refused video must not cost the rest of the playlist."""
        result, mock_dl = self._run(
            [MediaForbiddenError("403"), "/tmp/PLtest/vid002.mp3"],
            videos=[_make_video("vid001"), _make_video("vid002")],
        )

        assert result["forbidden"] == 1
        assert result["new_episodes"] == 1
        assert mock_dl.call_count == 2

    def test_the_reason_is_logged_with_the_remedy(self, caplog):
        with caplog.at_level(logging.ERROR, logger="sync"):
            self._run(MediaForbiddenError("HTTP 403 on every client"))

        assert "MEDIA FORBIDDEN (403)" in caplog.text
        assert "YTDLP_FALLBACK_PLAYER_CLIENTS" in caplog.text

    def test_the_count_is_in_the_summary_line(self, caplog):
        with caplog.at_level(logging.INFO, logger="sync"):
            self._run(MediaForbiddenError("403"))

        summaries = [r for r in caplog.records if "SYNC SUMMARY" in r.getMessage()]
        assert len(summaries) == 1
        assert "forbidden=1" in summaries[0].getMessage()

    def test_notion_status_names_the_403(self):
        """End-to-end of the reporting path: result dict -> Notion status."""
        result, _ = self._run(MediaForbiddenError("403"))

        assert orchestrator.success_status(result) == "Error: Media Forbidden (403)"


class TestEpisodeRunEvents:
    """Each candidate video leaves one ``episode`` run event saying what happened to it."""

    def _run(self, tmp_path, *, meta_effect, download_effect=None, videos=None):
        import json

        import run_events

        run_dir = run_events.start_run(tmp_path, kind="sync", mode="sync")
        good_meta = {"upload_date": _RECENT_DATE, "description": "", "duration": 300, "title": "T"}
        with (
            patch.dict(os.environ, {**BASE_ENV, "RUN_DIR": str(run_dir), "REMOVE_ADS": "false"}, clear=True),
            patch("sync.S3Manager") as mock_s3_cls,
            patch("sync.extract_playlist", return_value=(_make_playlist_meta(), videos or [_make_video("vid001")])),
            patch("sync.extract_video_metadata", side_effect=meta_effect or (lambda url: good_meta)),
            patch("sync.download_and_convert", side_effect=download_effect or (lambda u, v, t: f"/tmp/PLtest/{v}.mp3")),
            patch("sync.validate_audio_file", return_value=(True, "")),
            patch("sync.build_episode_metadata", return_value=[]),
            patch("sync.generate_rss", return_value="<rss/>"),
            patch("sync.shutil.rmtree"),
            patch("os.makedirs"),
            patch("os.remove"),
        ):
            mock_s3_cls.return_value = _make_s3_manager()
            process_playlist("https://youtube.com/playlist?list=PLtest")
        lines = (run_dir / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["type"] == "episode"]

    def test_uploaded(self, tmp_path):
        (ep,) = self._run(tmp_path, meta_effect=None)
        assert ep["outcome"] == "uploaded"
        assert ep["source"] == "youtube" and ep["cdn"] == "youtube"
        assert ep["episode"] == "vid001" and ep["feed"] == "PLtest"
        assert ep["error_code"] is None

    def test_forbidden(self, tmp_path):
        def forbidden(u, v, t):
            raise MediaForbiddenError("403")

        (ep,) = self._run(tmp_path, meta_effect=None, download_effect=forbidden)
        assert (ep["outcome"], ep["error_code"]) == ("failed", "MEDIA_FORBIDDEN")

    def test_unavailable_and_extraction_failed(self, tmp_path):
        effects = iter([None, ExtractionError("format missing")])

        def meta(url):
            item = next(effects)
            if isinstance(item, Exception):
                raise item
            return item

        eps = self._run(tmp_path, meta_effect=meta, videos=[_make_video("vid001"), _make_video("vid002")])
        assert [(e["outcome"], e["error_code"]) for e in eps] == [
            ("skipped", "UNAVAILABLE"),
            ("failed", "EXTRACTION_FAILED"),
        ]

    def test_bot_detection_records_the_episode_it_stopped_on(self, tmp_path):
        def bot(url):
            raise BotDetectedError("sign in to confirm")

        (ep,) = self._run(tmp_path, meta_effect=bot, videos=[_make_video("vid001"), _make_video("vid002")])
        assert (ep["outcome"], ep["error_code"]) == ("failed", "BOT_DETECTED")


# ---------------------------------------------------------------------------
# Repairs and duplicates the logs showed as pure waste
# ---------------------------------------------------------------------------


def _run_playlist(
    tmp_path, videos, *, existing=(), manifest=None, remove_ads_result=None, env=None, undated_flat=False
):
    """Run process_playlist over *videos*; returns (result, s3, download mock, emitted episode events).

    *undated_flat* hides upload dates from the flat playlist listing (as real
    YouTube flat extraction often does) while full metadata still returns them.
    """
    by_id = {v.video_id: v for v in videos}
    dates = {v.video_id: v.upload_date for v in videos}
    if undated_flat:
        for v in videos:
            v.upload_date = None

    def _meta(url):
        v = by_id[url.rsplit("=", 1)[-1]]
        return {
            "upload_date": dates[v.video_id],
            "description": "",
            "thumbnail": "",
            "duration": v.duration,
            "title": v.title,
        }

    def _download(url, video_id, tmp_dir):
        path = tmp_path / f"{video_id}.mp3"
        path.write_bytes(b"audio")
        return str(path)

    events = []
    with (
        patch.dict(os.environ, {**BASE_ENV, **(env or {})}, clear=True),
        patch("sync.S3Manager") as mock_s3_cls,
        patch("sync.extract_playlist", return_value=(_make_playlist_meta(), list(videos))),
        patch("sync.extract_video_metadata", side_effect=_meta),
        patch("sync.download_and_convert", side_effect=_download) as mock_download,
        patch("sync.validate_audio_file", return_value=(True, "")),
        patch(
            "sync.remove_ads",
            side_effect=lambda mp3, vid, *a, **k: remove_ads_result(mp3) if remove_ads_result else (mp3, [], ""),
        ),
        patch("sync.build_episode_metadata", return_value=[]),
        patch("sync.generate_rss", return_value="<rss/>"),
        patch("sync.shutil.rmtree"),
        patch("os.makedirs"),
        patch("os.remove"),
        patch("sync.run_events.emit", side_effect=lambda t, **f: events.append({"type": t, **f})),
    ):
        s3 = _make_s3_manager(existing)
        s3.load_manifest.return_value = manifest if manifest is not None else {}
        mock_s3_cls.return_value = s3
        result = process_playlist("https://youtube.com/playlist?list=PLtest")
    return result, s3, mock_download, [e for e in events if e["type"] == "episode"]


def _downloaded(mock_download):
    return [c.args[1] for c in mock_download.call_args_list]


class TestRepairFailedReason:
    def test_repair_failed_event_names_the_failure(self, tmp_path):
        video = _make_video("vid-r")
        _, _, _, episodes = _run_playlist(
            tmp_path,
            [video],
            existing={"vid-r"},
            manifest={"vid-r": {"ad_removal_checked": True, "ad_removal_failed": True}},
            remove_ads_result=lambda mp3: (mp3, [], "TRANSCRIBE_FAILED"),
        )
        (event,) = episodes
        assert (event["outcome"], event["error_code"], event["error"]) == (
            "repair_failed",
            "REPAIR_FAILED",
            "TRANSCRIBE_FAILED",
        )


class TestTranscribeLimitRepairs:
    """EImdUFmnH9A (30,916s) was re-downloaded as a repair 6 runs running, failing Transcribe each time."""

    UNCHECKED = {"ad_removal_checked": True, "ad_removal_failed": True}

    def test_over_limit_episode_is_not_retried_and_frees_its_slot(self, tmp_path):
        videos = [
            _make_video("long1", duration=30916, upload_date="20261224"),
            _make_video("short1", duration=600, upload_date="20261223"),
            _make_video("short2", duration=600, upload_date="20261222"),
        ]
        ids = {v.video_id for v in videos}
        _, _, download, _ = _run_playlist(
            tmp_path, videos, existing=ids, manifest={i: dict(self.UNCHECKED) for i in ids}
        )
        assert sorted(_downloaded(download)) == ["short1", "short2"]

    def test_recorded_too_long_failure_is_not_retried_even_without_a_duration_over_limit(self, tmp_path):
        video = _make_video("rss-like", duration=600)
        entry = {**self.UNCHECKED, "ad_removal_fail_reason": "TOO_LONG_FOR_TRANSCRIBE"}
        _, _, download, _ = _run_playlist(tmp_path, [video], existing={"rss-like"}, manifest={"rss-like": entry})
        assert _downloaded(download) == []

    def test_windowed_transcription_keeps_long_episodes_retryable(self, tmp_path):
        video = _make_video("long1", duration=30916)
        _, _, download, _ = _run_playlist(
            tmp_path,
            [video],
            existing={"long1"},
            manifest={"long1": dict(self.UNCHECKED)},
            env={"AD_TRANSCRIBE_WINDOWS": "0:300"},
        )
        assert _downloaded(download) == ["long1"]

    @pytest.mark.parametrize(
        "env", [{"TRANSCRIBE_MAX_AUDIO_SECS": "0"}, {"AD_TRANSCRIBE_WINDOWS": "0:300"}], ids=["limit-off", "windowed"]
    )
    def test_recorded_too_long_failure_is_retried_once_the_limit_no_longer_applies(self, tmp_path, env):
        video = _make_video("long1", duration=30916)
        entry = {**self.UNCHECKED, "ad_removal_fail_reason": "TOO_LONG_FOR_TRANSCRIBE"}
        _, _, download, _ = _run_playlist(tmp_path, [video], existing={"long1"}, manifest={"long1": entry}, env=env)
        assert _downloaded(download) == ["long1"]

    def test_new_long_episode_is_still_published(self, tmp_path):
        video = _make_video("long-new", duration=30916)
        result, s3, download, _ = _run_playlist(
            tmp_path, [video], remove_ads_result=lambda mp3: (mp3, [], "TOO_LONG_FOR_TRANSCRIBE")
        )
        assert _downloaded(download) == ["long-new"]
        assert result["new_episodes"] == 1
        assert s3.save_manifest.call_args[0][0]["long-new"]["ad_removal_fail_reason"] == "TOO_LONG_FOR_TRANSCRIBE"


class TestDuplicateTitleSkip:
    """Republic TV re-uploads 'Debate With Arnab LIVE' streams under the same title;
    the feed dropped mMSRLBToDt8 and mf9Dlt-aWqU after they were downloaded."""

    def _video(self, video_id, upload_date, title="Debate With Arnab LIVE: Same Topic"):
        v = _make_video(video_id, upload_date=upload_date)
        v.title = title
        return v

    def test_new_copy_older_than_a_published_one_is_not_downloaded(self, tmp_path):
        published = self._video("pub", "20261224")
        older = self._video("dup", "20261223")
        _, _, download, episodes = _run_playlist(
            tmp_path, [published, older], existing={"pub"}, manifest={"pub": {"ads_removed": True}}
        )
        assert _downloaded(download) == []
        (event,) = episodes
        assert (event["outcome"], event["error_code"]) == ("skipped", "DUPLICATE_TITLE")

    def test_newer_copy_is_downloaded_because_the_feed_keeps_it(self, tmp_path):
        """A daily show reusing one title must still get its newest episode."""
        published = self._video("pub", "20261223", title="Daily Briefing")
        newer = self._video("new", "20261224", title="Daily Briefing")
        _, _, download, _ = _run_playlist(
            tmp_path, [newer, published], existing={"pub"}, manifest={"pub": {"ads_removed": True}}
        )
        assert _downloaded(download) == ["new"]

    def test_older_copy_after_a_newer_one_in_the_same_run_is_skipped(self, tmp_path):
        """Flat entries carry no dates, so this is decided as each one's metadata arrives."""
        a = self._video("aaa", "20261224")
        b = self._video("bbb", "20261224")
        _, _, download, _ = _run_playlist(tmp_path, [b, a])
        assert _downloaded(download) == ["bbb"], "feed tie-break keeps the larger video_id"

    def test_published_copy_the_feed_drops_is_not_repaired(self, tmp_path):
        keep = self._video("bbb", "20261224")
        dropped = self._video("aaa", "20261224")
        unchecked = {"ad_removal_checked": True, "ad_removal_failed": True, "upload_date": "20261224"}
        _, _, download, _ = _run_playlist(
            tmp_path,
            [keep, dropped],
            existing={"aaa", "bbb"},
            manifest={"aaa": dict(unchecked), "bbb": dict(unchecked)},
        )
        assert _downloaded(download) == ["bbb"]

    def test_duplicate_with_a_known_date_is_skipped_before_it_takes_a_download_slot(self, tmp_path):
        published = self._video("pub", "20261224")
        older = self._video("dup", "20261223")
        fresh = self._video("fresh", "20261222", title="Another Topic")
        _, _, download, episodes = _run_playlist(
            tmp_path,
            [published, older, fresh],
            existing={"pub"},
            manifest={"pub": {"ads_removed": True}},
            env={"MAX_DOWNLOADS_PER_RUN": "1"},
        )
        assert _downloaded(download) == ["fresh"]
        assert [e["error_code"] for e in episodes if e["outcome"] == "skipped"] == ["DUPLICATE_TITLE"]

    def test_duplicate_found_only_from_metadata_hands_its_slot_to_the_next_episode(self, tmp_path):
        """Undated flat entries are only recognised as duplicates in Step 4; the slot must not be lost."""
        published = self._video("pub", "20261224")
        older = self._video("dup", "20261223")
        fresh = self._video("fresh", "20261222", title="Another Topic")
        _, _, download, _ = _run_playlist(
            tmp_path,
            [published, older, fresh],
            existing={"pub"},
            manifest={"pub": {"ads_removed": True, "upload_date": "20261224"}},
            env={"MAX_DOWNLOADS_PER_RUN": "1"},
            undated_flat=True,
        )
        assert _downloaded(download) == ["fresh"]

    def test_blank_titles_are_never_deduplicated(self, tmp_path):
        a = self._video("aaa", "20261224", title="  ")
        b = self._video("bbb", "20261224", title="")
        _, _, download, _ = _run_playlist(tmp_path, [a, b])
        assert sorted(_downloaded(download)) == ["aaa", "bbb"]
