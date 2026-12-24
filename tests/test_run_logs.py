"""Shipping run folders to s3://<bucket>/logs/podcastdrive/<host>/YYYY/MM/DD/<run-id>/ and back."""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import run_events
import run_logs
from common.s3_log_store import LogStore

BUCKET = "shared-logs"
PREFIX = "logs/podcastdrive/"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="us-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        # Another service's objects in the same bucket must never be touched or read.
        client.put_object(Bucket=BUCKET, Key="syncstuffs/PodcastDrive/config.env", Body=b"AWS_SECRET_ACCESS_KEY=x")
        yield client


@pytest.fixture
def store(s3):
    return LogStore(BUCKET, "logs", "podcastdrive", region="us-west-2")


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    monkeypatch.setenv("RUN_LOGS_HOST", "test-mac")
    monkeypatch.setenv("RUN_GIT_SHA", "abc")
    monkeypatch.delenv("RUN_DIR", raising=False)


def _finished_run(log_dir: Path, when: datetime, status="success") -> Path:
    run_dir = run_events.start_run(log_dir, kind="sync", mode="sync", now=when)
    os.environ["RUN_DIR"] = str(run_dir)
    try:
        run_events.emit("episode", outcome="uploaded", cdn="megaphone")
    finally:
        del os.environ["RUN_DIR"]
    (run_dir / "run.log").write_text("2026-12-24 INFO hello\n")
    run_events.end_run(run_dir, status=status, exit_code=0, now=when + timedelta(seconds=30))
    return run_dir


def _keys(s3) -> list[str]:
    return sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []))


WHEN = datetime(2026, 12, 24, 6, 15, tzinfo=UTC)


class TestPush:
    def test_uploads_finished_runs_to_the_dated_host_layout_and_marks_them(self, tmp_path, store, s3):
        run_dir = _finished_run(tmp_path, WHEN)
        summary = run_logs.push(tmp_path, store=store)
        base = f"{PREFIX}test-mac/2026/12/24/{run_dir.name}/"
        assert summary["uploaded_runs"] == 1 and summary["failed_runs"] == 0
        assert set(_keys(s3)) >= {
            base + "events.jsonl",
            base + "run.log",
            base + "run_meta.json",
            base + "manifest.json",
        }
        assert (run_dir / run_logs.UPLOADED_MARKER).exists()
        assert run_logs.push(tmp_path, store=store)["uploaded_runs"] == 0

    def test_manifest_lists_every_file_and_is_written_last(self, tmp_path, store, s3, monkeypatch):
        run_dir = _finished_run(tmp_path, WHEN)
        order = []
        real_put = store.put_bytes
        monkeypatch.setattr(store, "put_bytes", lambda key, data, ct="": (order.append(key), real_put(key, data, ct)))
        run_logs.push(tmp_path, store=store)
        assert order[-1].endswith("/manifest.json")
        manifest = json.loads(s3.get_object(Bucket=BUCKET, Key=order[-1])["Body"].read())
        assert manifest["run_id"] == run_dir.name
        assert {f["name"] for f in manifest["files"]} == {"events.jsonl", "run.log", "run_meta.json"}

    def test_a_still_running_run_is_left_for_later(self, tmp_path, store, s3):
        run_events.start_run(tmp_path, kind="sync", mode="sync")
        assert run_logs.push(tmp_path, store=store)["uploaded_runs"] == 0
        assert not [k for k in _keys(s3) if k.startswith(PREFIX)]

    def test_an_abandoned_run_is_shipped_as_unterminated(self, tmp_path, store, s3):
        run_dir = run_events.start_run(tmp_path, kind="sync", mode="sync", now=WHEN)
        old = time.time() - 7 * 3600
        for path in run_dir.iterdir():
            os.utime(path, (old, old))
        assert run_logs.push(tmp_path, store=store)["uploaded_runs"] == 1

    def test_explicit_run_is_pushed_even_without_run_end(self, tmp_path, store, s3):
        run_dir = run_events.start_run(tmp_path, kind="sync", mode="sync", now=WHEN)
        assert run_logs.push(tmp_path, store=store, runs=[run_dir])["uploaded_runs"] == 1

    def test_upload_failure_keeps_the_run_local_for_the_next_push(self, tmp_path, store, monkeypatch):
        run_dir = _finished_run(tmp_path, WHEN)

        def boom(*a, **k):
            raise OSError("network down")

        monkeypatch.setattr(store, "put_bytes", boom)
        summary = run_logs.push(tmp_path, store=store)
        assert summary["failed_runs"] == 1
        assert "network down" in summary["errors"][0]
        assert not (run_dir / run_logs.UPLOADED_MARKER).exists()

    def test_time_budget_stops_before_the_next_run(self, tmp_path, store, s3):
        _finished_run(tmp_path, WHEN)
        _finished_run(tmp_path, WHEN + timedelta(minutes=5))
        summary = run_logs.push(tmp_path, store=store, budget_secs=0)
        assert summary["uploaded_runs"] == 0 and summary["deferred_runs"] == 2

    def test_no_bucket_means_local_only(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RUN_LOGS_BUCKET", "")
        _finished_run(tmp_path, WHEN)
        assert run_logs.push(tmp_path)["skipped_reason"] == "RUN_LOGS_BUCKET is empty"

    def test_never_raises_when_the_store_cannot_be_built(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RUN_LOGS_BUCKET", "b")
        monkeypatch.setenv("RUN_LOGS_SERVICE", "Bad Service!")
        _finished_run(tmp_path, WHEN)
        assert "service" in run_logs.push(tmp_path)["skipped_reason"]


class TestNothingSensitiveIsUploaded:
    SECRETS = [
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "X-Amz-Signature=deadbeefcafe",
        "ntn_abcdefghijklmnopqrstuvwxyz0123",
        "g.a000kwjSECRETCOOKIE",
        "SAPISIDVALUE123",
        "1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ",
    ]

    def test_seeded_run_folder_leaks_nothing(self, tmp_path, store, s3):
        run_dir = _finished_run(tmp_path, WHEN)
        (run_dir / "run.log").write_text(
            "INFO using AKIAIOSFODNN7EXAMPLE and temp ASIAIOSFODNN7EXAMPLE\n"
            "DEBUG AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
            "INFO GET https://b.s3.amazonaws.com/t.json?X-Amz-Credential=AKIAIOSFODNN7EXAMPLE&X-Amz-Signature=deadbeefcafe\n"
            "INFO NOTION_API_KEY=ntn_abcdefghijklmnopqrstuvwxyz0123\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1830000000\t__Secure-3PSID\tg.a000kwjSECRETCOOKIE\n"
            "Cookie: SAPISID=SAPISIDVALUE123; foo=bar\n"
            "telegram 1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ\n"
        )
        (run_dir / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")
        (run_dir / "config.env").write_text("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n")
        (run_dir / "mediasync.env").write_text("MEDIASYNC_NOTION_TOKEN=ntn_abcdefghijklmnopqrstuvwxyz0123\n")
        (run_dir / "episode.mp3").write_bytes(b"ID3\x04\x00" + b"\x00" * 2000)
        (run_dir / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000)
        (run_dir / "sneaky.log").write_bytes(b"ID3\x04\x00 audio renamed to .log" + b"\x00" * 100)
        (run_dir / "token.json").write_text('{"refresh_token": "SAPISIDVALUE123"}')

        run_logs.push(tmp_path, store=store)

        uploaded = [k for k in _keys(s3) if k.startswith(PREFIX)]
        names = {k.rsplit("/", 1)[1] for k in uploaded}
        assert names.isdisjoint({"cookies.txt", "config.env", "mediasync.env", "episode.mp3", "clip.mp4", "sneaky.log"})
        for key in uploaded:
            body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
            assert not body.startswith((b"ID3", b"\xff\xfb")) and b"ftyp" not in body[:16]
            text = body.decode("utf-8")
            for secret in self.SECRETS:
                assert secret not in text, f"{secret} leaked in {key}"
        manifest_key = next(k for k in uploaded if k.endswith("manifest.json"))
        manifest = json.loads(s3.get_object(Bucket=BUCKET, Key=manifest_key)["Body"].read())
        skipped = {s["name"]: s["reason"] for s in manifest["skipped"]}
        assert skipped["episode.mp3"] == "not an allowed log type"
        assert skipped["sneaky.log"] == "binary content"
        assert skipped["config.env"] == "not an allowed log type"

    def test_oversized_files_are_listed_not_uploaded(self, tmp_path, store, s3, monkeypatch):
        monkeypatch.setenv("RUN_LOGS_MAX_FILE_MB", "1")
        run_dir = _finished_run(tmp_path, WHEN)
        (run_dir / "huge.log").write_text("x" * (1024 * 1024 + 1))
        run_logs.push(tmp_path, store=store)
        assert not [k for k in _keys(s3) if k.endswith("huge.log")]


class TestPull:
    def test_pulls_recent_runs_for_every_host_into_the_same_layout(self, tmp_path, store, s3):
        now = datetime.now(UTC)
        recent = _finished_run(tmp_path / "a", now - timedelta(days=1))
        _finished_run(tmp_path / "a", now - timedelta(days=20))
        run_logs.push(tmp_path / "a", store=store)
        s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}mini/{now:%Y/%m/%d}/r1/events.jsonl", Body=b"{}\n")

        summary = run_logs.pull(tmp_path / "audit", since_days=7, store=store)

        day = recent.parent.relative_to(tmp_path / "a" / "runs")
        assert (tmp_path / "audit" / "test-mac" / day / recent.name / "events.jsonl").exists()
        assert (tmp_path / "audit" / "mini" / f"{now:%Y/%m/%d}" / "r1" / "events.jsonl").exists()
        assert summary["runs"] == 2
        assert not list((tmp_path / "audit").rglob("config.env"))

    def test_second_pull_downloads_nothing_new(self, tmp_path, store, s3):
        _finished_run(tmp_path / "a", datetime.now(UTC))
        run_logs.push(tmp_path / "a", store=store)
        run_logs.pull(tmp_path / "audit", since_days=1, store=store)
        assert run_logs.pull(tmp_path / "audit", since_days=1, store=store)["downloaded"] == 0


class TestPrune:
    def test_removes_only_uploaded_runs_older_than_the_retention(self, tmp_path, store, s3):
        old = _finished_run(tmp_path, WHEN)
        fresh = _finished_run(tmp_path, WHEN + timedelta(minutes=1))
        never_uploaded = _finished_run(tmp_path, WHEN + timedelta(minutes=2))
        run_logs.push(tmp_path, store=store, runs=[old, fresh])
        past = time.time() - 10 * 86400
        os.utime(old / run_logs.UPLOADED_MARKER, (past, past))
        os.utime(never_uploaded / "events.jsonl", (past, past))

        assert run_logs.prune(tmp_path, days=7) == 1
        assert not old.exists() and fresh.exists() and never_uploaded.exists()

    def test_zero_days_keeps_everything(self, tmp_path):
        _finished_run(tmp_path, WHEN)
        assert run_logs.prune(tmp_path, days=0) == 0


def test_stats_module_and_run_logs_cli_import_cleanly():
    import importlib

    assert importlib.import_module("run_logs").main


class TestCli:
    @pytest.fixture
    def bucket_env(self, monkeypatch, s3):
        monkeypatch.setenv("RUN_LOGS_BUCKET", BUCKET)
        monkeypatch.setenv("RUN_LOGS_REGION", "us-west-2")

    def test_push_pull_prune_round_trip(self, tmp_path, bucket_env, capsys):
        run_dir = _finished_run(tmp_path / "logs", datetime.now(UTC))

        assert run_logs.main(["push", "--log-dir", str(tmp_path / "logs")]) == 0
        assert json.loads(capsys.readouterr().out)["uploaded_runs"] == 1

        assert run_logs.main(["pull", "--since", "1d", "--to", str(tmp_path / "audit"), "--host", "test-mac"]) == 0
        assert json.loads(capsys.readouterr().out)["runs"] == 1
        assert list((tmp_path / "audit" / "test-mac").rglob(f"{run_dir.name}/events.jsonl"))

        assert run_logs.main(["prune", "--log-dir", str(tmp_path / "logs"), "--days", "1"]) == 0
        assert json.loads(capsys.readouterr().out) == {"pruned": 0}

    def test_push_reports_failure_in_its_exit_code(self, tmp_path, bucket_env, monkeypatch, capsys):
        _finished_run(tmp_path, WHEN)
        monkeypatch.setattr(run_logs, "_push_one", lambda *a: (_ for _ in ()).throw(OSError("network down")))
        assert run_logs.main(["push", "--log-dir", str(tmp_path)]) == 1
        assert "network down" in json.loads(capsys.readouterr().out)["errors"][0]

    def test_pull_without_a_bucket_exits_with_the_reason(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RUN_LOGS_BUCKET", "")
        with pytest.raises(SystemExit, match="RUN_LOGS_BUCKET is empty"):
            run_logs.main(["pull", "--to", str(tmp_path)])

    def test_since_must_be_a_day_count(self, capsys):
        with pytest.raises(SystemExit):
            run_logs.main(["pull", "--since", "a week"])
        assert "expected a number of days" in capsys.readouterr().err


class TestEdges:
    def test_unparseable_json_files_are_still_redacted_as_text(self):
        key = "AKIA" + "ABCDEFGHIJKLMNOP"
        assert key not in run_logs._sanitise("x.json", f"not json {key}".encode()).decode()
        out = run_logs._sanitise("x.jsonl", f'{{"a":1}}\nbroken {key}\n'.encode()).decode()
        assert key not in out and '{"a":1}' in out
        assert run_logs._sanitise("x.jsonl", b"") == b""

    def test_unreadable_meta_falls_back_to_this_host(self, tmp_path):
        run_dir = tmp_path / "r"
        run_dir.mkdir()
        (run_dir / run_events.META_FILE).write_text("{broken")
        assert run_logs._host_of(run_dir) == "test-mac"

    def test_unreadable_events_file_is_not_finished(self, tmp_path):
        run_dir = tmp_path / "r"
        (run_dir / run_events.EVENTS_FILE).mkdir(parents=True)
        assert run_logs._is_finished(run_dir) is False

    def test_a_directory_inside_a_run_is_skipped(self, tmp_path):
        assert run_logs._skip_reason(tmp_path, 10) == "directory"

    def test_push_never_raises_even_when_listing_fails(self, tmp_path, store, monkeypatch):
        monkeypatch.setattr(run_logs, "run_folders", lambda _d: (_ for _ in ()).throw(PermissionError("denied")))
        summary = run_logs.push(tmp_path, store=store)
        assert summary["errors"] == ["PermissionError: denied"]

    def test_pull_ignores_keys_that_would_escape_the_destination(self, tmp_path, store, s3):
        today = datetime.now(UTC)
        s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}mini/{today:%Y/%m/%d}/../../../../../escape.log", Body=b"x")
        s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}mini/{today:%Y/%m/%d}/r1/run.log", Body=b"ok")
        summary = run_logs.pull(tmp_path / "audit", since_days=0, store=store, host="mini")
        assert not list(tmp_path.rglob("escape.log"))
        assert summary["downloaded"] == 1, "one bad key must not block the rest of the audit"
