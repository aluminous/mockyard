"""Fetcher errors. Every one is a `MockyardError`: one line plus an actionable hint."""

from __future__ import annotations

from mockyard.core.errors import MockyardError


class FetchError(MockyardError):
    """A download, registry request or cache operation failed."""


class TLSVerifyError(FetchError):
    """curl could not verify the server certificate (or the TLS handshake failed)."""

    def __init__(self, message: str, *, host: str, issuer: str | None, hint: str) -> None:
        super().__init__(message, hint)
        self.host = host
        self.issuer = issuer


class DigestMismatchError(FetchError):
    """Downloaded content does not have the pinned digest."""

    def __init__(self, what: str, *, expected: str, actual: str) -> None:
        super().__init__(
            f"digest mismatch for {what}: expected {expected}, got {actual}",
            hint="the pin is wrong or the content was altered in transit (a proxy rewriting "
            "responses?); nothing was stored in the cache",
        )
        self.expected = expected
        self.actual = actual


class OfflineMissError(FetchError):
    """Offline mode and the artifact is not in the cache."""

    def __init__(self, artifact: str) -> None:
        super().__init__(
            f"offline: {artifact} is not in the cache",
            hint="run `mockyard fetch --lock <lock>` while online, or import a bundle that "
            "contains it (`mockyard bundle import`)",
        )
        self.artifact = artifact


class HTTPStatusError(FetchError):
    """The server answered with an unexpected HTTP status."""

    def __init__(self, url: str, status: int, detail: str = "", hint: str | None = None) -> None:
        msg = f"GET {url} returned HTTP {status}"
        if detail:
            msg += f": {detail}"
        super().__init__(msg, hint)
        self.url = url
        self.status = status
