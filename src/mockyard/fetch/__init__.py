"""Host-side fetcher: every byte from outside comes through the system curl, verified by
pinned digests, cached content-addressed (see docs/fetch.md)."""

from mockyard.fetch.cache import Cache, default_cache_dir
from mockyard.fetch.errors import (
    DigestMismatchError,
    FetchError,
    HTTPStatusError,
    OfflineMissError,
    TLSVerifyError,
)
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.oci import RegistryClient, parse_reference
from mockyard.fetch.sources import CurlOciImageSource, ImageArchive

__all__ = [
    "Cache",
    "CurlOciImageSource",
    "DigestMismatchError",
    "FetchError",
    "Fetcher",
    "HTTPStatusError",
    "ImageArchive",
    "OfflineMissError",
    "RegistryClient",
    "TLSVerifyError",
    "default_cache_dir",
    "parse_reference",
]
