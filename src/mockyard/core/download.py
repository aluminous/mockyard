"""File hashing for pinned artifacts.

Every download goes through `mockyard.fetch.Fetcher` (system curl, content-addressed cache,
offline mode); this module only keeps the hash helper the cluster layer uses to check files
already on disk.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
