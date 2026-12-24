"""Tests for the copyable per-service S3 log store."""

import boto3
import pytest
from moto import mock_aws

from common.s3_log_store import LogStore, PrefixViolation

BUCKET = "shared-logs"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name="us-west-2")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        yield client


def _store(**kw):
    return LogStore(BUCKET, "logs", "svc", **{"region": "us-west-2", **kw})


def test_prefix_is_root_and_service():
    assert _store().prefix == "logs/svc/"


@pytest.mark.parametrize(
    "key",
    [
        "syncstuffs/PodcastDrive/config.env",
        "logs/other/host/x.json",
        "logs/svc",
        "logs/svcx/a",
        "/logs/svc/a",
        "logs/svc/../other/a",
        "logs/svc/a/../../x",
        "logs/svc//a",
        "logs/svc/a\\b",
        "logs/svc/./a",
        "",
    ],
)
def test_guard_rejects_keys_outside_the_service_prefix(s3, tmp_path, key):
    store = _store()
    src = tmp_path / "f.txt"
    src.write_text("x")
    with pytest.raises(PrefixViolation):
        store.put_file(key, src)
    with pytest.raises(PrefixViolation):
        store.put_bytes(key, b"x")
    with pytest.raises(PrefixViolation):
        store.get_bytes(key)
    with pytest.raises(PrefixViolation):
        list(store.list_objects(key))
    assert s3.list_objects_v2(Bucket=BUCKET).get("KeyCount", 0) == 0


def test_listing_the_service_root_itself_is_allowed(s3):
    store = _store()
    store.put_bytes("logs/svc/h/a.json", b"{}")
    assert [o["Key"] for o in store.list_objects("logs/svc/")] == ["logs/svc/h/a.json"]


@pytest.mark.parametrize("bad", ["", "a/b", "..", "Logs", "a b"])
def test_root_and_service_names_must_be_single_safe_segments(bad):
    with pytest.raises(ValueError):
        LogStore(BUCKET, bad, "svc", region="us-west-2")
    with pytest.raises(ValueError):
        LogStore(BUCKET, "logs", bad, region="us-west-2")


def test_key_joins_parts_under_the_prefix():
    assert _store().key("h", "2026", "x.json") == "logs/svc/h/2026/x.json"
    with pytest.raises(PrefixViolation):
        _store().key("..", "x")


def test_put_get_and_list_round_trip(s3, tmp_path):
    store = _store()
    src = tmp_path / "events.jsonl"
    src.write_bytes(b'{"a":1}\n')
    store.put_file("logs/svc/h/2026/12/24/r1/events.jsonl", src, content_type="application/x-ndjson")
    store.put_bytes("logs/svc/h/2026/12/24/r1/manifest.json", b"{}")
    keys = sorted(o["Key"] for o in store.list_objects("logs/svc/h/"))
    assert keys == ["logs/svc/h/2026/12/24/r1/events.jsonl", "logs/svc/h/2026/12/24/r1/manifest.json"]
    assert store.get_bytes("logs/svc/h/2026/12/24/r1/events.jsonl") == b'{"a":1}\n'
    dest = tmp_path / "out" / "e.jsonl"
    store.get_file("logs/svc/h/2026/12/24/r1/events.jsonl", dest)
    assert dest.read_bytes() == b'{"a":1}\n'
    head = s3.head_object(Bucket=BUCKET, Key="logs/svc/h/2026/12/24/r1/events.jsonl")
    assert head["ContentType"] == "application/x-ndjson"


def test_list_paginates(s3):
    store = _store()
    for i in range(1105):
        s3.put_object(Bucket=BUCKET, Key=f"logs/svc/h/{i:05d}", Body=b"")
    assert len(list(store.list_objects("logs/svc/h/"))) == 1105


def test_list_prefixes_returns_child_folders(s3):
    store = _store()
    for key in ("logs/svc/a/1", "logs/svc/b/2", "logs/svc/b/3", "logs/svc/top.json"):
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"")
    assert store.list_prefixes("logs/svc/") == ["logs/svc/a/", "logs/svc/b/"]


def test_region_is_read_from_the_bucket_when_not_configured(s3):
    store = LogStore(BUCKET, "logs", "svc")
    assert store.region == "us-west-2"
    store.put_bytes("logs/svc/x", b"1")
    assert s3.get_object(Bucket=BUCKET, Key="logs/svc/x")["Body"].read() == b"1"


def test_configured_region_wins_without_a_bucket_lookup():
    store = LogStore("does-not-exist", "logs", "svc", region="eu-west-1")
    assert store.region == "eu-west-1"


def test_injected_client_is_used_and_still_guarded(s3):
    store = LogStore(BUCKET, "logs", "svc", client=s3)
    store.put_bytes("logs/svc/x", b"1")
    with pytest.raises(PrefixViolation):
        store.put_bytes("syncstuffs/x", b"1")
