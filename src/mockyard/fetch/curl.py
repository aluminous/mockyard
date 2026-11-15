"""The one place that runs the system `curl`.

Every request is one `curl` process started through `CommandRunner`:

- The URL, headers and credentials go to curl on stdin as a config file (`-K -`), so tokens and
  passwords never appear in the process list or in logged command lines.
- Redirects are never followed by curl (`--no-location`, overriding a `-L` in `~/.curlrc`); the
  caller follows them and decides which hop may see credentials.
- The proxy environment (`https_proxy`, `HTTPS_PROXY`, `http_proxy`, `ALL_PROXY`, `NO_PROXY`)
  and `~/.curlrc` are honoured by curl itself.
- The User-Agent is curl's own unless one is configured (`MOCKYARD_USER_AGENT`); some TLS
  inspection proxies treat curl better than other clients.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from mockyard.core.errors import CommandError
from mockyard.core.runner import CommandRunner
from mockyard.fetch.errors import FetchError

USER_AGENT_ENV = "MOCKYARD_USER_AGENT"
CURL_ENV = "MOCKYARD_CURL"

# curl exit codes meaning "TLS handshake or certificate verification failed".
TLS_EXIT_CODES = frozenset({35, 53, 54, 58, 59, 60, 64, 66, 77, 80, 82, 83, 90, 91})
# Transient transport failures worth a retry (resolve, connect, partial, timeout, recv, ...).
RETRY_EXIT_CODES = frozenset({5, 6, 7, 16, 18, 28, 52, 55, 56, 92})


def display_url(url: str) -> str:
    """The URL without query or userinfo (CDN URLs carry signatures in the query)."""
    p = urlsplit(url)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    return urlunsplit((p.scheme, host, p.path, "", ""))


def origin(url: str) -> tuple[str, str, int]:
    p = urlsplit(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    return p.scheme, (p.hostname or "").lower(), port


def _quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("newline in a curl config value")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass
class CurlResponse:
    url: str
    status: int
    headers: dict[str, str]
    size: int
    exitcode: int
    errormsg: str
    out: Path

    @property
    def is_redirect(self) -> bool:
        return self.status in (301, 302, 303, 307, 308) and "location" in self.headers


@dataclass(frozen=True)
class CertInfo:
    subject: str
    issuer: str
    pem: str = ""


@dataclass
class Curl:
    runner: CommandRunner = field(default_factory=CommandRunner)
    binary: str = field(default_factory=lambda: os.environ.get(CURL_ENV, "curl"))
    user_agent: str | None = field(default_factory=lambda: os.environ.get(USER_AGENT_ENV))
    connect_timeout: float = 30.0
    # Abort a transfer slower than 1 KiB/s for this many seconds (a stall), then retry/resume.
    stall_seconds: int = 60
    extra_args: Sequence[str] = ()

    def get(
        self,
        url: str,
        out: Path,
        *,
        headers: Mapping[str, str] | None = None,
        user: str | None = None,
        range_from: int = 0,
        max_time: float | None = None,
        head: bool = False,
    ) -> CurlResponse:
        """One request. The body goes to `out`; redirects are returned, not followed."""
        hdr_file = out.with_name(out.name + ".hdr")
        config = [f"url = {_quote(url)}"]
        for k, v in (headers or {}).items():
            config.append(f"header = {_quote(f'{k}: {v}')}")
        if user is not None:
            config.append(f"user = {_quote(user)}")
        if self.user_agent:
            config.append(f"user-agent = {_quote(self.user_agent)}")
        argv: list[str] = [
            self.binary,
            "-sS",
            "--no-location",
            "--proto",
            "=https,http",
            "--connect-timeout",
            f"{self.connect_timeout:g}",
            "--speed-limit",
            "1024",
            "--speed-time",
            str(self.stall_seconds),
            "-D",
            str(hdr_file),
            "-o",
            str(out),
            "-w",
            "%{json}",
            *self.extra_args,
        ]
        if head:
            argv.append("-I")
        if range_from > 0:
            argv += ["-r", f"{range_from}-"]
        if max_time:
            argv += ["--max-time", f"{max_time:g}"]
        argv += ["-K", "-"]
        timeout = (max_time or 6 * 3600) + self.connect_timeout + 30
        try:
            res = self.runner.run(argv, input="\n".join(config) + "\n", check=False,
                                  timeout=timeout)
            stdout, rc, stderr = res.stdout, res.returncode, res.stderr
        except CommandError as e:  # timed out or curl missing
            hdr_file.unlink(missing_ok=True)
            raise_from_command_error(e, url)
            raise
        try:
            info = json.loads(stdout) if stdout.strip() else {}
        except json.JSONDecodeError:
            info = {}
        headers_out = _parse_headers(hdr_file)
        hdr_file.unlink(missing_ok=True)
        exitcode = int(info.get("exitcode", rc))
        msg = str(info.get("errormsg") or "").strip() or stderr.strip()
        return CurlResponse(
            url=url,
            status=int(info.get("http_code", 0) or 0),
            headers=headers_out,
            size=int(info.get("size_download", 0) or 0),
            exitcode=exitcode,
            errormsg=msg,
            out=out,
        )

    def peer_certificates(self, url: str, *, timeout: float = 15.0) -> tuple[list[CertInfo], str]:
        """Certificate chain a server presents, read with an unverified (`-k`), credential-free
        request. Returns (chain leaf-first, error text)."""
        scheme, host, port = origin(url)
        target = f"https://{host}:{port}/"
        argv = [
            self.binary,
            "-sS",
            "-k",
            "--no-location",
            "-o",
            os.devnull,
            "--connect-timeout",
            f"{timeout:g}",
            "--max-time",
            f"{timeout * 2:g}",
            "-w",
            "%{certs}",
            target,
        ]
        try:
            res = self.runner.run(argv, check=False, timeout=timeout * 3)
        except CommandError as e:
            return [], e.message
        return parse_certs(res.stdout), res.stderr.strip()

    def version(self) -> str:
        res = self.runner.run([self.binary, "-V"], check=False, timeout=15)
        return res.stdout


def raise_from_command_error(e: CommandError, url: str) -> None:
    if e.timed_out:
        raise FetchError(
            f"curl did not finish downloading {display_url(url)} in time",
            hint="the network is very slow or stalled; try again",
        ) from None
    if e.returncode is None:
        raise FetchError(
            "the system `curl` could not be started",
            hint="install curl (it is the only network client the fetcher uses) or set "
            f"{CURL_ENV} to its path",
        ) from None


def _parse_headers(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    text = path.read_text("latin-1").strip()
    if not text:
        return {}
    block = re.split(r"\r?\n\r?\n", text)[-1]
    out: dict[str, str] = {}
    for line in block.splitlines()[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def parse_certs(text: str) -> list[CertInfo]:
    """Parse curl's `%{certs}` output (one block per certificate, leaf first)."""
    certs: list[CertInfo] = []
    subject = issuer = None
    pem_lines: list[str] = []
    in_pem = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("Subject:"):
            if subject is not None:
                certs.append(CertInfo(subject, issuer or "", "\n".join(pem_lines)))
                pem_lines, issuer = [], None
            subject = line[len("Subject:"):].strip()
        elif line.startswith("Issuer:"):
            issuer = line[len("Issuer:"):].strip()
        elif "-----BEGIN CERTIFICATE-----" in line:
            in_pem = True
            pem_lines = [line[line.index("-----BEGIN"):]]
        elif in_pem:
            pem_lines.append(line)
            if "-----END CERTIFICATE-----" in line:
                in_pem = False
    if subject is not None:
        certs.append(CertInfo(subject, issuer or "", "\n".join(pem_lines)))
    return certs


class NetworkAttemptError(FetchError):
    """Something tried to use the network while the fetcher is offline."""


@dataclass
class NoNetworkCurl(Curl):
    """The curl of an offline fetcher: any request raises before a process is started.

    `version()` still works (it is local), so `doctor` can report the curl in use. The offline
    checks in `Fetcher` and `RegistryClient` already refuse cache misses with a message naming
    the artifact; this is the guard behind them, so a code path that forgets to check can never
    reach the network."""

    attempts: list[str] = field(default_factory=list)

    def get(self, url: str, out: Path, **_: object) -> CurlResponse:  # type: ignore[override]
        self.attempts.append(display_url(url))
        raise NetworkAttemptError(
            f"offline: refusing a network request to {display_url(url)}",
            hint="this artifact is not in the cache; run `mockyard fetch` (or import a bundle)",
        )

    def peer_certificates(self, url: str, *, timeout: float = 15.0) -> tuple[list[CertInfo], str]:
        self.attempts.append(display_url(url))
        raise NetworkAttemptError(f"offline: refusing a TLS probe of {display_url(url)}")
