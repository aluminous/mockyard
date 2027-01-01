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
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from mockyard_emulators.spinnaker.config import Accounts, ArtifactAccount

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


def map_url(url: str, hosts: Mapping[str, str], ghes: str | None) -> str:
    """``artifacts.yaml`` ``hosts``: the URL with its scheme and host (``host:port`` first,
    then the host alone) replaced by the mapped base URL (``ghes``: this environment's GHES
    emulator); unmapped URLs are returned as they are."""
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1].lower()
    target = hosts.get(netloc) or hosts.get((parts.hostname or "").lower())
    if target == "ghes":
        target = ghes
    if not target:
        return url
    base = urlsplit(target)
    return urlunsplit((base.scheme, base.netloc, base.path.rstrip("/") + parts.path,
                       parts.query, parts.fragment))


def connect_error_text(exc: Exception, url: str) -> str:
    """What the JVM says for a failed connection (OkHttp in Clouddriver): an unknown host is
    ``UnknownHostException: <host>`` (assumed text), a refused one ``Failed to connect to
    <host:port>``; never Python's errno text."""
    parts = urlsplit(url)
    host = parts.hostname or url
    text = str(exc)
    if any(s in text for s in ("nodename nor servname", "Name or service not known",
                               "getaddrinfo failed", "No address associated",
                               "Temporary failure in name resolution")):
        return (f"java.net.UnknownHostException: {host} (mockyard: map this host to the "
                "emulator with `hosts:` in config/spinnaker/artifacts.yaml)")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"java.net.ConnectException: Failed to connect to {host}:{port}"


class ArtifactFetcher:
    def __init__(self, accounts: Accounts, client: httpx.AsyncClient,
                 ghes: str | None = None, aliases: Mapping[str, str] | None = None) -> None:
        self.accounts = accounts
        self.client = client
        self.ghes = ghes
        """This environment's GHES emulator, for ``hosts`` entries mapped to ``ghes``."""
        self.hosts = {**{k: v for k, v in (aliases or {}).items() if k != "ghes"},
                      **(getattr(accounts, "hosts", None) or {})}

    def url(self, url: str) -> str:
        return map_url(url, self.hosts, self.ghes)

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
        hint = (f" (mockyard: no token configured for artifact account {account.name})"
                if not account.token else "")
        if atype == "github/file":
            headers = {"User-Agent": GITHUB_UA, "Accept-Encoding": "gzip"}
            if account.token:
                headers["Authorization"] = f"token {account.token}"
            url = _with_query(reference, {"ref": str(artifact["version"])}) \
                if artifact.get("version") else reference
            if account.use_content_api:
                return await self._get(url, {**headers,
                                             "Accept": "application/vnd.github.v3.raw"}, prefix,
                                       hint)
            meta_text = await self._get(url, headers, prefix, hint)
            try:
                meta = json.loads(meta_text)
                download = meta["download_url"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ArtifactError(prefix + f"no download_url in {url}") from exc
            return await self._get(str(download), headers, prefix, hint)
        raise ArtifactError(f"Artifact type {atype!r} is not supported by the emulator",
                            retryable=False)

    async def _get(self, url: str, headers: dict[str, str], prefix: str,
                   hint: str = "") -> str:
        """``hint``: appended to a 401/403/404 answer (a private repository without a
        token)."""
        url = self.url(url)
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
        except httpx.ConnectError as exc:
            raise ArtifactError(prefix + connect_error_text(exc, url)) from exc
        except httpx.HTTPError as exc:
            raise ArtifactError(prefix + f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise ArtifactError(prefix + f"Received {resp.status_code} status code from {host}"
                                + (hint if resp.status_code in (401, 403, 404) else ""))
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
        self.configured = root
        """``bake.git_cache`` as configured (a reload with another value makes a new cache)."""
        self.git = git or os.environ.get("MOCKYARD_GIT") or shutil.which("git") or "git"
        self.timeout = timeout
        self.rewrite: Any = None
        """``artifacts.yaml`` ``hosts`` (:func:`map_url`), set by the emulator per use."""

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
        if self.rewrite is not None:
            url = self.rewrite(url)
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
                hint = ""
                if any(s in out for s in ("could not read Username", "Authentication failed",
                                          "not found", "403")) and not extra:
                    hint = (" (mockyard: no token configured for artifact account "
                            f"{account.name})" if account is not None else
                            " (mockyard: no artifact account: cloned without credentials)")
                if "Could not resolve host" in out:
                    hint = (" (mockyard: map this host to the emulator with `hosts:` in "
                            "config/spinnaker/artifacts.yaml)")
                raise ArtifactError(prefix + out.strip() + hint, retryable=False)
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
                bound = dict(entry["boundArtifact"])
                # ArtifactUtils.getBoundArtifact (orca-core 2.19.0): a bound artifact without
                # an account takes the matchArtifact's.
                account = (entry.get("matchArtifact") or {}).get("artifactAccount")
                if not bound.get("artifactAccount") and account:
                    bound["artifactAccount"] = account
                return bound
    return None


def with_account(artifact: Mapping[str, Any], account: Any) -> dict[str, Any]:
    """``ArtifactUtils.withAccount``: a non-empty ``account`` replaces the artifact's."""
    out = dict(artifact)
    if account:
        out["artifactAccount"] = str(account)
    return out


# ------------------------------------------------------- expected artifacts at trigger time
#
# Orca ``OperationsController.parsePipelineTrigger`` -> ``ArtifactUtils.resolveArtifacts`` ->
# ``ArtifactResolver`` (orca-core 2.19.0), ``ExpectedArtifact.matches`` (kork-artifacts
# 7.99.1). The JSON shapes (``artifact_json``, ``expected_json``) follow the recorded bake
# binding (stages/bake-manifest/overlay-then-deploy); the error texts are the source's.

ARTIFACT_FIELDS = ("type", "customKind", "name", "version", "location", "reference",
                   "metadata", "artifactAccount", "provenance", "uuid")


class ArtifactResolutionError(Exception):
    """Orca's ``InvalidRequestException`` from ``ArtifactResolver``."""


def artifact_json(artifact: Mapping[str, Any] | None) -> dict[str, Any]:
    """A kork ``Artifact`` as Orca serializes it: kork's field order, nulls dropped,
    ``customKind`` and ``metadata`` always present; unknown keys land in ``metadata``
    (``@JsonAnySetter``)."""
    src = dict(artifact or {})
    meta = dict(src.get("metadata") or {})
    for key, value in src.items():
        if key not in ARTIFACT_FIELDS and value is not None:
            meta[key] = value
    out: dict[str, Any] = {}
    for key in ARTIFACT_FIELDS:
        if key == "customKind":
            out[key] = bool(src.get("customKind", False))
        elif key == "metadata":
            out[key] = meta
        elif src.get(key) is not None:
            out[key] = src[key]
    return out


def expected_json(expected: Mapping[str, Any], bound: Mapping[str, Any] | None
                  ) -> dict[str, Any]:
    """A kork ``ExpectedArtifact`` with ``boundArtifact`` (``displayName`` is not a field)."""
    out: dict[str, Any] = {
        "matchArtifact": artifact_json(expected.get("matchArtifact")),
        "usePriorArtifact": bool(expected.get("usePriorArtifact", False)),
        "useDefaultArtifact": bool(expected.get("useDefaultArtifact", False)),
    }
    if expected.get("defaultArtifact") is not None:
        out["defaultArtifact"] = artifact_json(expected.get("defaultArtifact"))
    out["id"] = str(expected.get("id") or "")
    if bound is not None:
        out["boundArtifact"] = artifact_json(bound)
    return out


class PatternError(ArtifactResolutionError):
    """``java.util.regex.PatternSyntaxException``."""


def _field_matches(pattern: Any, value: Any) -> bool:
    if pattern is None or pattern == "":
        return True
    if value is None:
        return False
    brace = re.search(r"\$\{(?!\d)", str(pattern))
    if brace:  # an expression left as written: no regex to Java, a literal to Python
        at = brace.start()
        raise PatternError(f"Illegal repetition near index {at}\n{pattern}\n{' ' * at}^")
    try:
        return re.fullmatch(str(pattern), str(value)) is not None
    except re.error:
        return str(pattern) == str(value)


def artifact_matches(match: Mapping[str, Any] | None, artifact: Mapping[str, Any]) -> bool:
    """``ExpectedArtifact.matches``: type, name, version, location and reference, each a
    Java regex matched against the whole value; empty fields match anything; account,
    provenance and uuid are not compared."""
    match = match or {}
    return all(_field_matches(match.get(k), artifact.get(k))
               for k in ("type", "name", "version", "location", "reference"))


def describe_expected(expected: Mapping[str, Any]) -> str:
    """Lombok ``ExpectedArtifact.toString()`` (in Orca's error messages)."""
    default = expected.get("defaultArtifact")
    return (f"ExpectedArtifact(matchArtifact={describe(expected.get('matchArtifact') or {})}, "
            f"usePriorArtifact={str(bool(expected.get('usePriorArtifact'))).lower()}, "
            f"useDefaultArtifact={str(bool(expected.get('useDefaultArtifact'))).lower()}, "
            f"defaultArtifact={describe(default) if default is not None else 'null'}, "
            f"id={expected.get('id') or ''}, boundArtifact=null)")


def resolve_expected_artifacts(expected: list[Mapping[str, Any]],
                               received: list[Mapping[str, Any]],
                               prior: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``ArtifactResolver.resolveExpectedArtifacts`` with ``requireUniqueMatches``: each
    expected artifact binds to the one received artifact matching it, else (with
    ``usePriorArtifact``) to one of ``prior()`` (the last execution's artifacts), else (with
    ``useDefaultArtifact``) to its ``defaultArtifact``; unmatched or ambiguous -> error.
    Returns (all artifacts: received then newly resolved, without duplicates; the bound
    expected artifacts)."""
    prior_cache: list[Mapping[str, Any]] | None = None

    def single(e: Mapping[str, Any], pool: list[Mapping[str, Any]]) -> dict[str, Any] | None:
        found = [a for a in pool if artifact_matches(e.get("matchArtifact"), a)]
        if len(found) > 1:
            raise ArtifactResolutionError(
                f"Expected artifact {describe_expected(e)} matches multiple artifacts "
                + "[" + ", ".join(describe(a) for a in found) + "]")
        return dict(found[0]) if found else None

    artifacts: list[dict[str, Any]] = []
    for a in received:  # an ImmutableSet: duplicates dropped, first occurrence kept
        if artifact_json(a) not in artifacts:
            artifacts.append(artifact_json(a))
    bound_list = []
    for e in expected:
        bound = single(e, list(received))
        if bound is None and e.get("usePriorArtifact"):
            if prior_cache is None:
                prior_cache = list(prior())
            bound = single(e, prior_cache)
        if bound is None and e.get("useDefaultArtifact") and \
                isinstance(e.get("defaultArtifact"), Mapping):
            bound = dict(e["defaultArtifact"])
        if bound is None:
            raise ArtifactResolutionError(
                f"Unmatched expected artifact {describe_expected(e)} could not be resolved.")
        if artifact_json(bound) not in artifacts:
            artifacts.append(artifact_json(bound))
        bound_list.append(expected_json(e, bound))
    return artifacts, bound_list


def execution_artifacts(execution: Any) -> list[dict[str, Any]]:
    """``ArtifactUtils.getAllArtifacts``: artifacts emitted by the stages (later stages
    first; the stored stage order stands in for Orca's topological sort), then the
    trigger's."""
    emitted = [a for s in execution.stages for a in (s.outputs.get("artifacts") or [])
               if isinstance(a, Mapping)]
    emitted.reverse()
    return [dict(a) for a in emitted] + [dict(a) for a in execution.trigger.get("artifacts")
                                         or [] if isinstance(a, Mapping)]
