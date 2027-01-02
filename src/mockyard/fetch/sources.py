"""`CurlOciImageSource`: the curl-oci image source for the cluster layer.

The cluster layer defines a structurally compatible `ImageSource` Protocol and an
`ImageArchive` with the same attribute names; the two packages do not import each other.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from mockyard.fetch.cache import Cache
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.layout import ensure_archive
from mockyard.fetch.oci import RegistryClient, parse_reference


@dataclass(frozen=True)
class ImageArchive:
    ref: str  # the reference as asked for
    path: Path  # combined OCI + docker-archive tar
    names: tuple[str, ...]  # every name the archive carries (tag, and digest names)
    platform: str
    digest: str  # what `ref` resolves to (index digest for multi-platform images)
    manifest_digest: str = ""  # the platform manifest inside the archive
    config_digest: str = ""  # the image config that manifest names


class CurlOciImageSource:
    """Pull through the system curl into the content-addressed cache; write a cached archive.

    `digest_names` (default: only when the reference has a digest) adds `name@<index digest>`
    and `name@<platform digest>` names so digest-pinned pod specs start without a pull."""

    def __init__(
        self,
        client: RegistryClient | None = None,
        *,
        cache: Cache | None = None,
        offline: bool | None = None,
        digest_names: bool | None = None,
    ) -> None:
        if client is None:
            if cache is None:
                raise ValueError("CurlOciImageSource needs a RegistryClient or a Cache")
            client = RegistryClient(Fetcher(cache, offline=offline))
        self.client = client
        self.cache = client.cache
        self.digest_names = digest_names

    def fetch(self, ref: str, *, platform: str) -> ImageArchive:
        pulled = self.client.pull(parse_reference(ref), platform)
        names = tuple(pulled.names(digest_names=self.digest_names))
        path = ensure_archive(self.cache, pulled.manifest_digest, platform, names)
        return ImageArchive(
            ref=ref,
            path=path,
            names=names,
            platform=platform,
            digest=pulled.digest,
            manifest_digest=pulled.manifest_digest,
            config_digest=pulled.manifest["config"]["digest"],
        )
