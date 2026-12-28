"""A blob store that allows only what a Lambda function's Terraform policy allows."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from stopwatch.platform.blobstore import Blob, BlobStore

ENVS = Path(__file__).resolve().parents[2] / "infra" / "envs"


class NotAllowedError(Exception):
    pass


def s3_permissions(function: str, bucket: str, env: str = "staging") -> dict[str, list[str]]:
    """S3 action -> key patterns that `function` may use in `bucket` ("lake" or "site")."""
    text = (ENVS / env / "main.tf").read_text()
    block = re.search(rf"^    {function} = \{{\n(.*?)^    \}}", text, re.S | re.M)
    assert block, f"{function} not found in {env}"
    out: dict[str, list[str]] = {}
    for actions, resources in re.findall(r"actions\s*= \[(.*?)\],?\s+resources\s*= \[(.*?)\]", block.group(1)):
        for action in re.findall(r'"s3:(\w+)"', actions):
            keys = re.findall(rf"\$\{{local\.{bucket}\}}/([^\"]+)", resources)
            if action == "ListBucket" and re.search(rf"local\.{bucket}\b", resources):
                keys = ["*"]
            out.setdefault(action, []).extend(keys)
    return out


class GuardedStore:
    def __init__(self, inner: BlobStore, allowed: dict[str, list[str]]) -> None:
        self.inner, self.allowed, self.url = inner, allowed, inner.url

    def _check(self, action: str, key: str) -> None:
        if not any(fnmatchcase(key, pattern) for pattern in self.allowed.get(action, [])):
            raise NotAllowedError(f"s3:{action} on {key}")

    def get(self, key: str) -> Blob | None:
        blob = self.inner.get(key)
        if blob is None:  # S3 answers "not found" to a caller that may list the bucket, "denied" otherwise
            if "ListBucket" not in self.allowed:
                self._check("GetObject", key)
            return None
        self._check("GetObject", key)
        return blob

    def put(self, key: str, data: bytes, **kwargs: Any) -> str:
        self._check("PutObject", key)
        return self.inner.put(key, data, **kwargs)

    def list(self, prefix: str) -> list[str]:
        self._check("ListBucket", prefix)
        return self.inner.list(prefix)

    def delete(self, key: str) -> None:
        self._check("DeleteObject", key)
        self.inner.delete(key)

    def download_to(self, key: str, path: Path) -> None:
        self._check("GetObject", key)
        self.inner.download_to(key, path)

    def local_path(self, key: str) -> Path | None:
        return None  # like S3: everything goes through the calls above
