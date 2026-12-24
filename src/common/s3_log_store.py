"""One service's folder in a shared S3 log bucket: ``s3://<bucket>/<root>/<service>/``.

Self-contained on purpose (boto3 only) so another service can copy this file
as-is. Every key it writes, lists or reads must sit under ``<root>/<service>/``:
the bucket is shared with other tools, and one service must never be able to
overwrite or read another's objects through this class.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class PrefixViolation(ValueError):
    """A key outside the service's own prefix was requested."""


class LogStore:
    def __init__(
        self,
        bucket: str,
        root: str,
        service: str,
        *,
        profile: str = "",
        region: str = "",
        client: Any = None,
        connect_timeout: float = 5,
        read_timeout: float = 15,
        max_attempts: int = 2,
    ) -> None:
        for label, value in (("root", root), ("service", service)):
            if not _NAME.match(value or "") or value in (".", ".."):
                raise ValueError(f"{label} must be one lowercase path segment, got {value!r}")
        if not bucket:
            raise ValueError("bucket is required")
        self.bucket = bucket
        self.prefix = f"{root}/{service}/"
        self._session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        self._config = Config(
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": max_attempts, "mode": "standard"},
        )
        self._region = region
        self._client = client

    @property
    def region(self) -> str:
        if not self._region:
            self._region = self._bucket_region()
        return self._region

    def _bucket_region(self) -> str:
        # HeadBucket reports the bucket's region from any endpoint, even on a
        # 301, and needs only ListBucket (GetBucketLocation is often denied).
        from botocore.exceptions import ClientError

        probe = self._session.client("s3", region_name="us-east-1", config=self._config)
        try:
            resp = probe.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            resp = exc.response
        region = resp.get("BucketRegion") or resp.get("ResponseMetadata", {}).get("HTTPHeaders", {}).get(
            "x-amz-bucket-region"
        )
        if not region:
            raise RuntimeError(f"could not determine the region of bucket {self.bucket}")
        return region

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._session.client("s3", region_name=self.region, config=self._config)
        return self._client

    def guard(self, key: str, *, allow_root: bool = False) -> str:
        if allow_root and key == self.prefix:
            return key
        if not key.startswith(self.prefix) or len(key) == len(self.prefix) or "\\" in key:
            raise PrefixViolation(f"{key!r} is outside {self.prefix!r}")
        rest = key[len(self.prefix) :]
        parts = rest.split("/")
        # A trailing "/" (a folder prefix) leaves one empty final part; any
        # other empty, "." or ".." segment could escape or alias the prefix.
        inner = parts[:-1] if parts[-1] == "" else parts
        if any(p in ("", ".", "..") for p in inner):
            raise PrefixViolation(f"{key!r} has an unsafe path segment")
        return key

    def key(self, *parts: str) -> str:
        return self.guard(self.prefix + "/".join(parts))

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.client.put_object(Bucket=self.bucket, Key=self.guard(key), Body=data, ContentType=content_type)

    def put_file(self, key: str, path: str | Path, content_type: str = "application/octet-stream") -> None:
        self.put_bytes(key, Path(path).read_bytes(), content_type)

    def get_bytes(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=self.guard(key))["Body"].read()

    def get_file(self, key: str, dest: str | Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.get_bytes(key))

    def list_objects(self, prefix: str) -> Iterator[dict[str, Any]]:
        self.guard(prefix, allow_root=True)
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            yield from page.get("Contents", [])

    def list_prefixes(self, prefix: str) -> list[str]:
        self.guard(prefix, allow_root=True)
        found: list[str] = []
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix, Delimiter="/"
        ):
            found.extend(p["Prefix"] for p in page.get("CommonPrefixes", []))
        return sorted(found)
