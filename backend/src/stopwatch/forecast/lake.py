"""Local access to lake objects (downloads remote ones once per workdir)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from stopwatch.platform.blobstore import BlobStore


def fetch(lake: BlobStore, key: str, workdir: Path) -> Path:
    local = lake.local_path(key)
    if local is not None and local.exists():
        return local
    dest = workdir / "lake" / key
    if not dest.exists():
        lake.download_to(key, dest)
    return dest


def fetch_all(lake: BlobStore, keys: list[str], workdir: Path) -> list[Path]:
    """Same, for many small objects: a day of minute files is ~2,000 requests, too slow one at a time."""
    with ThreadPoolExecutor(max_workers=16) as pool:
        return list(pool.map(lambda k: fetch(lake, k, workdir), keys))
