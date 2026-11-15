"""Artifact fetchers for ``deployManifest`` (``source: artifact``).

* ``http/file``: one plain GET of ``reference``.
* ``github/file`` (``github-artifact/ghes-requests.json``, Clouddriver 7.3.3): with
  ``useContentAPI`` one GET of ``<reference>?ref=<version>`` with ``Accept:
  application/vnd.github.v3.raw``; without it a GET of the same URL (JSON metadata) and then
  a GET of its ``download_url``. Both send ``Authorization: token <token>`` and
  ``User-Agent: okhttp/2.7.5``. This is how manifests come from the GHES emulator.
* ``embedded/base64``: ``reference`` is the base64 content.

Failures raise :class:`ArtifactError` with Clouddriver's message (``Unable to download the
contents of artifact Artifact(...): Received 404 status code from <host>``).
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from mockyard.spinnaker.config import Accounts, ArtifactAccount

GITHUB_UA = "okhttp/2.7.5"


class ArtifactError(Exception):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def describe(artifact: Mapping[str, Any]) -> str:
    """Kork ``Artifact.toString()`` as embedded in Clouddriver's error message."""
    def v(key: str) -> str:
        value = artifact.get(key)
        return "null" if value is None else str(value)

    meta = artifact.get("metadata") or {}
    meta_text = "{" + ", ".join(f"{k}={val}" for k, val in meta.items()) + "}"
    return (f"Artifact(type={v('type')}, customKind=false, name={v('name')}, "
            f"version={v('version')}, location={v('location')}, reference={v('reference')}, "
            f"metadata={meta_text}, artifactAccount={v('artifactAccount')}, "
            f"provenance={v('provenance')}, uuid={v('uuid')})")


def _with_query(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = parts.query + ("&" if parts.query else "") + urlencode(params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


class ArtifactFetcher:
    def __init__(self, accounts: Accounts, client: httpx.AsyncClient) -> None:
        self.accounts = accounts
        self.client = client

    def account_for(self, artifact: Mapping[str, Any],
                    stage_account: str | None) -> ArtifactAccount | None:
        name = artifact.get("artifactAccount") or stage_account
        if name:
            return self.accounts.artifact(str(name))
        kind = str(artifact.get("type") or "").split("/")[0]
        mapping = {"http": "http", "github": "github", "embedded": "embedded"}
        return next((a for a in self.accounts.artifacts if a.type == mapping.get(kind)), None)

    async def fetch(self, artifact: Mapping[str, Any], stage_account: str | None = None) -> str:
        atype = str(artifact.get("type") or "")
        account = self.account_for(artifact, stage_account)
        prefix = f"Unable to download the contents of artifact {describe(artifact)}: "
        if atype == "embedded/base64":
            try:
                return base64.b64decode(str(artifact.get("reference") or "")).decode()
            except ValueError as exc:
                raise ArtifactError(prefix + str(exc), retryable=False) from exc
        if account is None:
            raise ArtifactError(f"No artifact account found for {describe(artifact)}",
                                retryable=False)
        reference = str(artifact.get("reference") or "")
        if atype == "http/file":
            return await self._get(reference, {"User-Agent": "okhttp/3.14.9"}, prefix)
        if atype == "github/file":
            headers = {"User-Agent": GITHUB_UA, "Accept-Encoding": "gzip"}
            if account.token:
                headers["Authorization"] = f"token {account.token}"
            url = _with_query(reference, {"ref": str(artifact["version"])}) \
                if artifact.get("version") else reference
            if account.use_content_api:
                return await self._get(url, {**headers,
                                             "Accept": "application/vnd.github.v3.raw"}, prefix)
            meta_text = await self._get(url, headers, prefix)
            try:
                meta = json.loads(meta_text)
                download = meta["download_url"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ArtifactError(prefix + f"no download_url in {url}") from exc
            return await self._get(str(download), headers, prefix)
        raise ArtifactError(f"Artifact type {atype!r} is not supported by the emulator",
                            retryable=False)

    async def _get(self, url: str, headers: dict[str, str], prefix: str) -> str:
        parts = urlsplit(url)
        host = parts.hostname or url
        ordered: list[tuple[str, str]] = []
        for name in ("Authorization", "Accept"):
            if name in headers:
                ordered.append((name, headers[name]))
        ordered += [("Host", parts.netloc.rsplit("@", 1)[-1]), ("Connection", "Keep-Alive"),
                    ("Accept-Encoding", "gzip")]
        if "User-Agent" in headers:
            ordered.append(("User-Agent", headers["User-Agent"]))
        request = self.client.build_request("GET", url)
        request.headers = httpx.Headers(ordered)
        try:
            resp = await self.client.send(request)
        except httpx.HTTPError as exc:
            raise ArtifactError(prefix + f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise ArtifactError(prefix + f"Received {resp.status_code} status code from {host}")
        return resp.text


# ------------------------------------------------------------------------------- git/repo


class GitRepoCache:
    """``git/repo`` artifacts (Rosco's bake input; Clouddriver's ``PUT /artifacts/fetch/``
    clones the repository at ``version`` and hands Rosco a tarball,
    stages/bake-manifest/*/rosco-clouddriver-requests.json). The emulator clones with ``git``
    (smart HTTP, e.g. the GHES emulator's ``/<owner>/<repo>.git``) into ``root``, one working
    tree per repository and commit; a 40-hex ``version`` is cached, a branch is fetched
    again each time."""

    def __init__(self, root: str | Path | None = None, *, git: str | None = None,
                 timeout: float = 120.0) -> None:
        import os
        import shutil
        import tempfile

        self.root = Path(root) if root else Path(tempfile.gettempdir()) / "mockyard-gitrepo"
        self.git = git or os.environ.get("MOCKYARD_GIT") or shutil.which("git") or "git"
        self.timeout = timeout

    @staticmethod
    def _is_sha(version: str) -> bool:
        return len(version) == 40 and all(c in "0123456789abcdef" for c in version.lower())

    async def _run(self, *args: str, cwd: Path | None = None,
                   extra: list[str] | None = None) -> tuple[int, str]:
        import asyncio

        env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(self.root),
               "PATH": __import__("os").environ.get("PATH", "")}
        proc = await asyncio.create_subprocess_exec(
            self.git, *(extra or []), *args, cwd=str(cwd) if cwd else None, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 1, f"git timed out after {self.timeout:g}s"
        return proc.returncode or 0, out.decode(errors="replace")

    async def checkout(self, artifact: Mapping[str, Any], account: ArtifactAccount | None
                       ) -> Path:
        import hashlib
        import shutil
        import uuid

        url = str(artifact.get("reference") or artifact.get("name") or "")
        version = str(artifact.get("version") or "")
        key = hashlib.sha256(f"{url}\n{version}".encode()).hexdigest()[:24]
        target = self.root / key
        if self._is_sha(version) and (target / ".mockyard-complete").exists():
            return target
        self.root.mkdir(parents=True, exist_ok=True)
        extra: list[str] = []
        if account is not None and (account.token or account.password):
            user = account.username or "token"
            secret = account.token or account.password or ""
            basic = base64.b64encode(f"{user}:{secret}".encode()).decode()
            extra = ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
        tmp = self.root / f".tmp-{uuid.uuid4().hex}"
        prefix = f"Failed to fetch artifact {describe(artifact)}: "
        try:
            code, out = await self._run("clone", "--quiet", "--no-checkout", url, str(tmp),
                                        extra=extra)
            if code != 0:
                raise ArtifactError(prefix + out.strip(), retryable=False)
            code, out = await self._run("checkout", "--quiet", "--detach", version or "HEAD",
                                        cwd=tmp)
            if code != 0:
                raise ArtifactError(prefix + out.strip(), retryable=False)
            (tmp / ".mockyard-complete").write_text(version)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            tmp.rename(target)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        return target


# --------------------------------------------------------------------- expected artifacts


def resolved_expected(execution: Any, stages: list[Any], artifact_id: str
                      ) -> dict[str, Any] | None:
    """The artifact bound to expected artifact ``artifact_id`` by an upstream stage
    (``resolvedExpectedArtifacts[].boundArtifact``, stages/bake-manifest/overlay-then-deploy:
    the deploy's ``manifestArtifactId`` names the bake's expected artifact) or the trigger."""
    sources = [s.outputs.get("resolvedExpectedArtifacts") or
               s.context.get("resolvedExpectedArtifacts") or [] for s in stages]
    sources.append(execution.trigger.get("resolvedExpectedArtifacts") or [])
    for entries in sources:
        for entry in entries:
            if isinstance(entry, Mapping) and entry.get("id") == artifact_id and \
                    isinstance(entry.get("boundArtifact"), Mapping):
                return dict(entry["boundArtifact"])
    return None
