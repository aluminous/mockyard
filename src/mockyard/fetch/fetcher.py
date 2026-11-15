"""Host-side fetcher: every byte from outside comes through here.

`Fetcher.download()` puts a URL into the content-addressed cache (verified against a pinned
sha256 when one is given), resuming partial downloads and retrying transient failures with
backoff. `Fetcher.request()` is the uncached variant for small API calls (registry manifests,
token endpoints). Both follow redirects by hand: credentials are only sent to the origin
(scheme, host, port) of the URL they were given for, never to a host a redirect points at.

In offline mode any cache miss is an error naming the missing artifact, and no request is
made at all.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from mockyard.fetch.cache import Cache, normalize_digest
from mockyard.fetch.curl import (
    RETRY_EXIT_CODES,
    TLS_EXIT_CODES,
    Curl,
    CurlResponse,
    NoNetworkCurl,
    display_url,
    origin,
)
from mockyard.fetch.errors import (
    DigestMismatchError,
    FetchError,
    HTTPStatusError,
    OfflineMissError,
    TLSVerifyError,
)

log = logging.getLogger("mockyard.fetch")

RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
OFFLINE_ENV = "MOCKYARD_OFFLINE"


class Credentials(Protocol):
    """Supplies auth for requests to one origin. Never consulted for other hosts."""

    def apply(self, url: str) -> tuple[dict[str, str], str | None]:
        """Headers and an optional `user:password` (curl `user`) for a request to `url`."""
        ...

    def challenge(self, response: CurlResponse) -> bool:
        """Handle a 401; return True when retrying with new credentials makes sense."""
        ...


@dataclass
class BearerToken:
    token: str

    def apply(self, url: str) -> tuple[dict[str, str], str | None]:
        return {"Authorization": f"Bearer {self.token}"}, None

    def challenge(self, response: CurlResponse) -> bool:
        return False


@dataclass
class HttpResult:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass
class FetchStats:
    requests: int = 0
    bytes: int = 0
    hosts: set[str] = field(default_factory=set)
    redirect_hosts: set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, url: str, size: int, *, redirected: bool) -> None:
        host = urlsplit(url).hostname or "?"
        with self._lock:
            self.requests += 1
            self.bytes += size
            self.hosts.add(host)
            if redirected:
                self.redirect_hosts.add(host)

    def snapshot(self) -> tuple[int, int]:
        with self._lock:
            return self.requests, self.bytes


def offline_from_env() -> bool:
    return os.environ.get(OFFLINE_ENV, "").lower() in ("1", "true", "yes")


class Fetcher:
    def __init__(
        self,
        cache: Cache,
        *,
        curl: Curl | None = None,
        offline: bool | None = None,
        attempts: int = 5,
        backoff: float = 1.0,
        max_redirects: int = 10,
    ) -> None:
        self.cache = cache
        self.offline = offline_from_env() if offline is None else offline
        # Offline: the curl itself refuses every request (the guard behind the cache checks).
        self.curl = curl or (NoNetworkCurl() if self.offline else Curl())
        self.attempts = attempts
        self.backoff = backoff
        self.max_redirects = max_redirects
        self.stats = FetchStats()
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- public API -------------------------------------------------------------------------
    def download(
        self,
        url: str,
        *,
        sha256: str | None = None,
        dest: Path | None = None,
        size: int | None = None,
        credentials: Credentials | None = None,
        headers: Mapping[str, str] | None = None,
        what: str | None = None,
        mode: int = 0o644,
        refresh: bool = False,
    ) -> Path:
        """Make `url` available in the cache and return its path (or `dest`, a copy of it).

        With `sha256` the content must hash to it. Without, the first fetch records
        url -> digest in the cache index and later calls reuse it (unless `refresh`)."""
        digest = normalize_digest(sha256) if sha256 else None
        label = what or display_url(url)
        if digest and self.cache.has(digest):
            return self._place(digest, dest, mode)
        if not digest and not refresh:
            known = self.cache.lookup_url(url)
            if known and self.cache.has(known):
                return self._place(known, dest, mode)
        if self.offline:
            raise OfflineMissError(f"{label} ({digest or 'unpinned'})")
        key = digest[7:] if digest else hashlib.sha256(url.encode()).hexdigest()
        with self._key_lock(key), self.cache.file_lock(key):
            if digest and self.cache.has(digest):  # another thread or process got it
                return self._place(digest, dest, mode)
            got = self._download_locked(url, key, digest, size, credentials, headers, label)
        self.cache.record_url(url, got)
        return self._place(got, dest, mode)

    def request(
        self,
        url: str,
        *,
        credentials: Credentials | None = None,
        headers: Mapping[str, str] | None = None,
        what: str | None = None,
    ) -> HttpResult:
        """One small uncached GET (redirects followed by hand, transient failures retried).
        Returns whatever final status the server gave."""
        label = what or display_url(url)
        if self.offline:
            raise OfflineMissError(label)
        last = ""
        for attempt in range(1, self.attempts + 1):
            self._sleep_before(attempt)
            with self.cache.temp_file(".req") as part:
                part.unlink()
                resp = self._transfer(url, part, credentials, headers, keep_error_body=True)
                if resp.exitcode in RETRY_EXIT_CODES:
                    last = f"curl exit {resp.exitcode}: {resp.errormsg}"
                    continue
                if resp.exitcode != 0:
                    raise FetchError(
                        f"{label}: curl exit {resp.exitcode}: {resp.errormsg}",
                        hint="see `curl --manual` for the exit code",
                    )
                if resp.status in RETRY_STATUS:
                    last = f"HTTP {resp.status}"
                    self._honour_retry_after(resp)
                    continue
                body = part.read_bytes() if part.exists() else b""
                return HttpResult(resp.url, resp.status, resp.headers, body)
        raise FetchError(
            f"{label}: failed after {self.attempts} attempts: {last}",
            hint="the network or the server is unstable; try again",
        )

    # -- internals --------------------------------------------------------------------------
    def _download_locked(
        self,
        url: str,
        key: str,
        digest: str | None,
        size: int | None,
        credentials: Credentials | None,
        headers: Mapping[str, str] | None,
        label: str,
    ) -> str:
        part = self.cache.partial_path(key)
        last = ""
        restarted = False
        for attempt in range(1, self.attempts + 1):
            self._sleep_before(attempt)
            resumed_from = part.stat().st_size if part.exists() else 0
            if attempt > 1:
                log.info("retry %d/%d %s (resume at %d bytes): %s", attempt, self.attempts,
                         label, resumed_from, last)
            resp = self._transfer(url, part, credentials, headers)
            if resp.exitcode in RETRY_EXIT_CODES:
                last = f"curl exit {resp.exitcode}: {resp.errormsg}"
                continue
            if resp.exitcode != 0:
                raise FetchError(f"{label}: curl exit {resp.exitcode}: {resp.errormsg}")
            if resp.status in (200, 206, 416):
                if not part.exists():
                    last = "empty response"
                    continue
                if size is not None and part.stat().st_size < size:
                    last = f"short body ({part.stat().st_size} of {size} bytes)"
                    continue
                try:
                    return self.cache.put_file(part, digest, size=size, what=label)
                except DigestMismatchError:
                    # A resumed download may have joined two different versions of a file:
                    # start over once from byte 0 before calling the pin wrong.
                    if resumed_from > 0 and not restarted:
                        restarted = True
                        last = "digest mismatch after resume"
                        continue
                    raise
            if resp.status in RETRY_STATUS:
                last = f"HTTP {resp.status} from {urlsplit(resp.url).hostname}"
                self._honour_retry_after(resp)
                continue
            raise HTTPStatusError(display_url(resp.url), resp.status,
                                  hint=_status_hint(resp.status))
        raise FetchError(
            f"{label}: failed after {self.attempts} attempts: {last}",
            hint="the network is unstable; running the command again resumes the download",
        )

    def _transfer(
        self,
        url: str,
        part: Path,
        credentials: Credentials | None,
        headers: Mapping[str, str] | None,
        *,
        keep_error_body: bool = False,
    ) -> CurlResponse:
        """Follow redirects by hand; resume into `part`. Returns the final response.

        Error bodies are written to `part` only with `keep_error_body` (small API requests);
        a download's partial file only ever holds content."""
        current = url
        home = origin(url)
        hops = 0
        auth_retried = False
        while True:
            offset = part.stat().st_size if part.exists() else 0
            with self.cache.temp_file(".hop") as hop:
                req_headers = dict(headers or {})
                user = None
                if credentials is not None and origin(current) == home:
                    extra, user = credentials.apply(current)
                    req_headers.update(extra)
                resp = self.curl.get(current, hop, headers=req_headers, user=user,
                                     range_from=offset)
                self.stats.add(current, resp.size, redirected=hops > 0)
                if resp.exitcode in TLS_EXIT_CODES:
                    raise self._tls_error(current, resp)
                if (
                    resp.status == 401
                    and credentials is not None
                    and origin(current) == home
                    and not auth_retried
                    and credentials.challenge(resp)
                ):
                    auth_retried = True
                    continue
                if resp.is_redirect and resp.exitcode == 0:
                    hops += 1
                    if hops > self.max_redirects:
                        raise FetchError(f"{display_url(url)}: more than "
                                         f"{self.max_redirects} redirects")
                    current = urljoin(current, resp.headers["location"])
                    continue
                if resp.status == 206:
                    start = _content_range_start(resp.headers.get("content-range", ""))
                    if start != offset:
                        part.unlink(missing_ok=True)  # unusable range: start over
                        resp.exitcode = resp.exitcode or 18
                    else:
                        with part.open("ab") as dst, hop.open("rb") as src:
                            shutil.copyfileobj(src, dst, 1 << 20)
                elif resp.status == 200:
                    if hop.exists():
                        os.replace(hop, part)
                elif resp.status != 416:
                    # Error bodies never touch the partial file; keep them for the caller.
                    if keep_error_body and hop.exists() and offset == 0:
                        os.replace(hop, part)
                resp.url = current
                return resp

    def _tls_error(self, url: str, resp: CurlResponse) -> TLSVerifyError:
        _, host, port = origin(url)
        certs, err = self.curl.peer_certificates(url)
        issuer = certs[-1].issuer if certs else None
        lines = [f"TLS verification failed for {host}:{port} (curl exit {resp.exitcode}: "
                 f"{resp.errormsg})"]
        if certs:
            lines.append(f"  certificate presented by {host} (leaf first):")
            for c in certs[:4]:
                lines.append(f"    subject: {c.subject}")
                lines.append(f"     issuer: {c.issuer}")
        else:
            lines.append(f"  (could not read the presented certificate chain: {err or 'none'})")
        hint = (
            f"the chain is issued by {issuer!r}. " if issuer else ""
        ) + (
            "If that is your organisation's TLS-inspection CA, make it trusted by the system "
            "curl: run `mockyard doctor` (detects interception and exports the CA to a PEM "
            "file); on macOS add it to the System keychain with 'Always Trust'; on Linux "
            "install it into the system bundle (update-ca-certificates / update-ca-trust) or "
            "set CURL_CA_BUNDLE to a PEM bundle that contains it. If the issuer is a public "
            "CA, check the system clock and the server."
        )
        return TLSVerifyError("\n".join(lines), host=host, issuer=issuer, hint=hint)

    def _place(self, digest: str, dest: Path | None, mode: int) -> Path:
        if dest is None:
            return self.cache.path(digest)
        return self.cache.copy_out(digest, dest, mode=mode)

    def _key_lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def _sleep_before(self, attempt: int) -> None:
        if attempt > 1:
            time.sleep(min(self.backoff * 2 ** (attempt - 2), 30.0))

    def _honour_retry_after(self, resp: CurlResponse) -> None:
        value = resp.headers.get("retry-after", "")
        if value.isdigit():
            time.sleep(min(int(value), 30) * min(self.backoff, 1.0))


def _content_range_start(value: str) -> int | None:
    # "bytes 100-999/1000"
    try:
        return int(value.split()[1].split("-", 1)[0])
    except (IndexError, ValueError):
        return None


def _status_hint(status: int) -> str | None:
    if status in (401, 403):
        return "the server refused access: check credentials (registry auth file) or the URL"
    if status == 404:
        return "the URL or the pinned version does not exist (typo, or removed upstream)"
    if status == 407:
        return "the proxy wants authentication: put credentials in https_proxy or ~/.curlrc"
    return None
