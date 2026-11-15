"""Resolve each image reference once per `up` (docs/performance.md, option 3).

Online, `RegistryClient.pull` asks the registry what a tag points at on every call, and one
`up` pulls some images more than once (the prefetch, then the derived images' base images and
the registry proxy's image). `RunRegistryClient.remembering()` makes the pulls of one `up`
share their results: the first pull of a (reference, platform) asks the registry, later ones in
the same run reuse it (the blobs are in the cache by then). Outside that block (lock updates,
bundles, `fetch`) every pull resolves afresh, as before. With a lock the references carry
digests and nothing is resolved at all.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from mockyard.fetch.oci import ImageReference, PulledImage, RegistryClient, parse_reference


class RunRegistryClient(RegistryClient):
    _memo: dict[tuple[str, str], PulledImage] | None = None
    _memo_lock = threading.Lock()

    @contextmanager
    def remembering(self) -> Iterator[None]:
        """Pulls inside the block are memoized by (reference, platform); nested blocks share
        the outermost one's memory, which is dropped when it ends."""
        outer = self._memo is not None
        if not outer:
            self._memo = {}
        try:
            yield
        finally:
            if not outer:
                self._memo = None

    def pull(self, ref: str | ImageReference, platform: str) -> PulledImage:
        memo = self._memo
        if memo is None:
            return super().pull(ref, platform)
        key = (str(parse_reference(ref) if isinstance(ref, str) else ref), platform)
        with self._memo_lock:
            hit = memo.get(key)
        if hit is not None:
            return hit
        pulled = super().pull(ref, platform)
        with self._memo_lock:
            memo.setdefault(key, pulled)
        return pulled


__all__ = ["RunRegistryClient"]
