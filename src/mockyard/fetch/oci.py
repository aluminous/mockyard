"""Small OCI distribution client on top of `Fetcher` (and so on the system curl).

- Pull by tag or digest for one platform from Docker Hub, quay.io, ghcr.io or any registry that
  speaks the distribution API. Anonymous token flow (401 + `WWW-Authenticate: Bearer`), Basic
  auth, and optional credentials from a docker-style auth file (`--auth-file`, or the
  `MOCKYARD_REGISTRY_AUTH_FILE` / `REGISTRY_AUTH_FILE` variables). Credentials go to the curl
  process on stdin and only to the registry (or its token realm); never to blob CDNs.
- Manifest lists and OCI indexes are resolved to one platform; attestation manifests
  (`vnd.docker.reference.type=attestation-manifest`, `unknown/unknown`) are skipped.
- Every manifest is checked against the digest it was requested by (and the registry's
  `Docker-Content-Digest`), every blob against its descriptor's digest and size.
- Layers download in parallel (`jobs`, 4 by default).
- Registry mirrors: `MOCKYARD_REGISTRY_MIRRORS="docker.io=mirror.corp/dockerhub,quay.io=..."`
  rewrites where requests go; image names and digests stay the upstream ones.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from mockyard.fetch.cache import normalize_digest, sha256_bytes
from mockyard.fetch.curl import CurlResponse
from mockyard.fetch.errors import DigestMismatchError, FetchError, OfflineMissError
from mockyard.fetch.fetcher import Fetcher

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = frozenset({OCI_INDEX, DOCKER_LIST})
MANIFEST_TYPES = frozenset({OCI_MANIFEST, DOCKER_MANIFEST})
ACCEPT = ", ".join([OCI_INDEX, DOCKER_LIST, OCI_MANIFEST, DOCKER_MANIFEST])

AUTH_FILE_ENVS = ("MOCKYARD_REGISTRY_AUTH_FILE", "REGISTRY_AUTH_FILE")
MIRRORS_ENV = "MOCKYARD_REGISTRY_MIRRORS"
DOCKER_HUB = "docker.io"
_DOCKER_HUB_ALIASES = {
    "docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com",
}

_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_REPO_RE = re.compile(rf"^{_COMPONENT}(?:/{_COMPONENT})*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# ------------------------------------------------------------------------------ references


@dataclass(frozen=True)
class ImageReference:
    registry: str
    repository: str
    tag: str | None = None
    digest: str | None = None

    @property
    def name(self) -> str:
        return f"{self.registry}/{self.repository}"

    @property
    def tagged(self) -> str:
        return f"{self.name}:{self.tag}" if self.tag else self.name

    @property
    def pinned(self) -> str:
        return f"{self.name}@{self.digest}" if self.digest else self.tagged

    @property
    def api_host(self) -> str:
        return "registry-1.docker.io" if self.registry == DOCKER_HUB else self.registry

    def with_digest(self, digest: str | None) -> ImageReference:
        return ImageReference(self.registry, self.repository, self.tag, digest)

    def __str__(self) -> str:
        return self.tagged + (f"@{self.digest}" if self.digest else "")


def parse_reference(value: str) -> ImageReference:
    """`[registry/]repo[:tag][@sha256:...]`; Docker Hub names are normalised
    (`nginx` -> `docker.io/library/nginx`). Without tag and digest the tag is `latest`."""
    rest, digest = value.strip(), None
    if "@" in rest:
        rest, digest = rest.split("@", 1)
        if not _DIGEST_RE.match(digest):
            raise FetchError(f"image {value!r}: digest must be sha256:<64 hex>")
    tag = None
    last = rest.rsplit("/", 1)[-1]
    if ":" in last:
        rest, tag = rest.rsplit(":", 1)
        if not _TAG_RE.match(tag):
            raise FetchError(f"image {value!r}: invalid tag {tag!r}")
    first, _, remainder = rest.partition("/")
    if remainder and ("." in first or ":" in first or first == "localhost"):
        registry, repo = first.lower(), remainder
    else:
        registry, repo = DOCKER_HUB, rest
    if registry in _DOCKER_HUB_ALIASES:
        registry = DOCKER_HUB
    if registry == DOCKER_HUB and "/" not in repo:
        repo = f"library/{repo}"
    if not _REPO_RE.match(repo):
        raise FetchError(f"image {value!r}: invalid repository name {repo!r}")
    if tag is None and digest is None:
        tag = "latest"
    return ImageReference(registry, repo, tag, digest)


@dataclass(frozen=True)
class Platform:
    os: str
    architecture: str
    variant: str | None = None

    def __str__(self) -> str:
        # arm64/v8 is the only arm64 variant in practice; the canonical name drops it.
        variant = None if (self.architecture, self.variant) == ("arm64", "v8") else self.variant
        return f"{self.os}/{self.architecture}" + (f"/{variant}" if variant else "")


def parse_platform(value: str) -> Platform:
    parts = value.strip().split("/")
    if len(parts) not in (2, 3) or not all(parts):
        raise FetchError(f"invalid platform {value!r}",
                         hint="use os/arch[/variant], e.g. linux/arm64")
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(parts[1], parts[1])
    return Platform(parts[0], arch, parts[2] if len(parts) == 3 else None)


def is_attestation(entry: dict[str, Any]) -> bool:
    ann = entry.get("annotations") or {}
    plat = entry.get("platform") or {}
    return (
        ann.get("vnd.docker.reference.type") == "attestation-manifest"
        or plat.get("os") == "unknown"
        or plat.get("architecture") == "unknown"
    )


def platform_entries(index: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(platform string, descriptor) for every real image in an index (attestations dropped)."""
    out = []
    for m in index.get("manifests", []):
        if is_attestation(m):
            continue
        p = m.get("platform") or {}
        if not p.get("os") or not p.get("architecture"):
            continue
        out.append((str(Platform(p["os"], p["architecture"], p.get("variant"))), m))
    return out


def select_platform(index: dict[str, Any], platform: str) -> dict[str, Any]:
    want = parse_platform(platform)
    exact, loose = [], []
    for _, m in platform_entries(index):
        p = m["platform"]
        if p.get("os") != want.os or p.get("architecture") != want.architecture:
            continue
        variant = p.get("variant")
        if want.variant is None or variant == want.variant:
            (loose if want.variant is None and variant else exact).append(m)
        elif want.architecture == "arm64" and want.variant == "v8" and variant is None:
            exact.append(m)
    if exact or loose:
        # No variant asked for: prefer the entry without a variant, then arm64/v8.
        return (exact or sorted(loose, key=lambda m: m["platform"].get("variant") != "v8"))[0]
    avail = sorted({s for s, _ in platform_entries(index)})
    raise FetchError(
        f"platform {platform} is not in the image index (available: {', '.join(avail) or 'none'})"
    )


# ------------------------------------------------------------------------------------- auth


def load_auth_file(path: Path) -> dict[str, tuple[str, str]]:
    """Read a docker-style auth file (`{"auths": {"host": {"auth": base64(user:pass)}}}`).

    Returns host -> (user, password). Values are never logged."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise FetchError(f"cannot read registry auth file {path}: {e.__class__.__name__}") from None
    out: dict[str, tuple[str, str]] = {}
    for key, entry in (data.get("auths") or {}).items():
        host = re.sub(r"^https?://", "", key).split("/", 1)[0].lower()
        if host in _DOCKER_HUB_ALIASES:
            host = DOCKER_HUB
        if not isinstance(entry, dict):
            continue
        if entry.get("auth"):
            try:
                user, _, password = base64.b64decode(entry["auth"]).decode().partition(":")
            except (ValueError, UnicodeDecodeError):
                raise FetchError(f"registry auth file {path}: bad `auth` for {host}") from None
            out[host] = (user, password)
        elif entry.get("username") and entry.get("password"):
            out[host] = (entry["username"], entry["password"])
        elif entry.get("identitytoken"):
            out[host] = ("<token>", entry["identitytoken"])
    return out


def _parse_challenge(header: str) -> tuple[str, dict[str, str]]:
    scheme, _, rest = header.strip().partition(" ")
    return scheme.lower(), dict(re.findall(r'(\w+)="([^"]*)"', rest))


@dataclass
class _BasicUser:
    user: str

    def apply(self, url: str) -> tuple[dict[str, str], str | None]:
        return {}, self.user

    def challenge(self, response: CurlResponse) -> bool:
        return False


class RegistryAuth:
    """Credentials for one repository on one registry (see `fetcher.Credentials`)."""

    def __init__(self, fetcher: Fetcher, host: str, repository: str,
                 login: tuple[str, str] | None) -> None:
        self.fetcher = fetcher
        self.host = host
        self.scope = f"repository:{repository}:pull"
        self.login = login
        self.token: str | None = None
        self.basic = False
        self._lock = threading.Lock()
        self._fetched_at = 0.0

    def apply(self, url: str) -> tuple[dict[str, str], str | None]:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}, None
        if self.basic and self.login:
            return {}, f"{self.login[0]}:{self.login[1]}"
        return {}, None

    def challenge(self, response: CurlResponse) -> bool:
        header = response.headers.get("www-authenticate", "")
        scheme, params = _parse_challenge(header)
        with self._lock:
            if time.monotonic() - self._fetched_at < 2.0:
                return True  # another thread just refreshed
            if scheme == "basic":
                if not self.login:
                    return False
                self.basic = True
            elif scheme == "bearer" and "realm" in params:
                self.token = self._fetch_token(params)
            else:
                raise FetchError(f"unsupported auth challenge from {self.host}: {scheme or '-'}")
            self._fetched_at = time.monotonic()
            return True

    def _fetch_token(self, params: dict[str, str]) -> str:
        query = {"service": params.get("service", ""), "scope": params.get("scope") or self.scope}
        url = params["realm"] + "?" + urlencode({k: v for k, v in query.items() if v})
        creds = _BasicUser(f"{self.login[0]}:{self.login[1]}") if self.login else None
        res = self.fetcher.request(url, credentials=creds, what=f"token for {self.host}")
        if res.status != 200:
            raise FetchError(
                f"token endpoint {params['realm']} returned HTTP {res.status}",
                hint="private image? pass a registry auth file (--auth-file)"
                if not self.login else "check the credentials in the registry auth file",
            )
        try:
            data = json.loads(res.body)
        except json.JSONDecodeError:
            raise FetchError(f"token endpoint {params['realm']} did not return JSON") from None
        token = data.get("token") or data.get("access_token")
        if not token:
            raise FetchError(f"no token in the response of {params['realm']}")
        return str(token)


# ------------------------------------------------------------------------------- the client


@dataclass
class ResolvedImage:
    ref: ImageReference
    digest: str
    media_type: str
    platforms: dict[str, str]  # platform -> platform manifest digest


@dataclass
class PulledImage:
    ref: ImageReference
    digest: str  # what the reference resolves to (index or manifest)
    media_type: str
    manifest_digest: str  # the platform manifest
    manifest: dict[str, Any]
    config: dict[str, Any]
    platform: str
    size: int = 0  # compressed config + layers
    downloaded: int = 0
    seconds: float = 0.0
    redirect_hosts: set[str] = field(default_factory=set)

    def names(self, *, digest_names: bool | None = None) -> list[str]:
        """Names an archive of this image should carry: the tag, and when pulled by digest
        (or asked), `name@<index digest>` and `name@<platform manifest digest>`."""
        names = [self.ref.tagged] if self.ref.tag else []
        if digest_names if digest_names is not None else self.ref.digest is not None:
            for d in dict.fromkeys([self.digest, self.manifest_digest]):
                names.append(f"{self.ref.name}@{d}")
        return names


def mirrors_from_env() -> dict[str, str]:
    out = {}
    for item in os.environ.get(MIRRORS_ENV, "").split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip().lower()] = v.strip().rstrip("/")
    return out


class RegistryClient:
    def __init__(
        self,
        fetcher: Fetcher,
        *,
        auth_file: Path | None = None,
        plain_http: frozenset[str] = frozenset({"localhost", "127.0.0.1"}),
        mirrors: dict[str, str] | None = None,
        jobs: int = 4,
    ) -> None:
        self.fetcher = fetcher
        self.cache = fetcher.cache
        if auth_file is None:
            env = next((os.environ[e] for e in AUTH_FILE_ENVS if os.environ.get(e)), None)
            auth_file = Path(env).expanduser() if env else None
        self.logins = load_auth_file(auth_file) if auth_file else {}
        self.plain_http = plain_http
        self.mirrors = mirrors_from_env() if mirrors is None else mirrors
        self.jobs = jobs
        self._auths: dict[tuple[str, str], RegistryAuth] = {}
        self._guard = threading.Lock()

    # -- endpoints --------------------------------------------------------------------------
    def _endpoint(self, ref: ImageReference) -> tuple[str, str]:
        """(base URL, repository path on that endpoint), mirrors applied."""
        host, repo = ref.api_host, ref.repository
        mirror = self.mirrors.get(ref.registry)
        if mirror:
            host, _, prefix = mirror.partition("/")
            if prefix:
                repo = f"{prefix}/{repo}"
        hostname = host.split(":", 1)[0]
        scheme = "http" if hostname in self.plain_http else "https"
        return f"{scheme}://{host}", repo

    def endpoint_host(self, ref: ImageReference) -> str:
        return self._endpoint(ref)[0].split("://", 1)[1]

    def _auth(self, ref: ImageReference) -> RegistryAuth:
        base, repo = self._endpoint(ref)
        key = (base, repo)
        with self._guard:
            if key not in self._auths:
                login = self.logins.get(ref.registry) or self.logins.get(base.split("://")[1])
                self._auths[key] = RegistryAuth(self.fetcher, base, repo, login)
            return self._auths[key]

    def blob_url(self, ref: ImageReference, digest: str) -> str:
        base, repo = self._endpoint(ref)
        return f"{base}/v2/{repo}/blobs/{digest}"

    # -- manifests --------------------------------------------------------------------------
    def get_manifest(
        self, ref: ImageReference, reference: str, expect: str | None
    ) -> tuple[str, str, bytes]:
        """(digest, media type, body) of a manifest; served from the cache when `expect`
        (a digest) is cached."""
        if expect and self.cache.has(expect):
            body = self.cache.read_bytes(expect)
            return normalize_digest(expect), _media_type(body, ""), body
        if self.fetcher.offline:
            raise OfflineMissError(f"manifest {ref.name}@{expect or reference}")
        base, repo = self._endpoint(ref)
        res = self.fetcher.request(
            f"{base}/v2/{repo}/manifests/{reference}",
            credentials=self._auth(ref),
            headers={"Accept": ACCEPT},
            what=f"manifest {ref.name}:{reference}",
        )
        if res.status != 200:
            raise FetchError(
                f"manifest {ref.name}:{reference}: HTTP {res.status} from {base.split('://')[1]}",
                hint={
                    404: "the tag or digest does not exist on the registry",
                    401: "access denied: private image? pass a registry auth file (--auth-file)",
                    403: "access denied: check the credentials or the proxy policy",
                    429: "rate limited (Docker Hub anonymous limit?): wait or use credentials",
                }.get(res.status),
            )
        digest = sha256_bytes(res.body)
        if expect and digest != normalize_digest(expect):
            raise DigestMismatchError(f"manifest {ref.name}@{expect}", expected=expect,
                                      actual=digest)
        header = res.headers.get("docker-content-digest")
        if header and header.startswith("sha256:") and header != digest:
            raise DigestMismatchError(f"manifest {ref.name}:{reference} (Docker-Content-Digest)",
                                      expected=header, actual=digest)
        self.cache.put_bytes(res.body)
        return digest, _media_type(res.body, res.headers.get("content-type", "")), res.body

    def _top(self, ref: ImageReference) -> tuple[str, str, bytes]:
        if ref.digest:
            return self.get_manifest(ref, ref.digest, ref.digest)
        assert ref.tag
        if self.fetcher.offline:
            known = self.cache.lookup_ref(ref.tagged)
            if not known or not self.cache.has(known):
                raise OfflineMissError(f"image {ref.tagged} (tag not resolved while online)")
            return self.get_manifest(ref, known, known)
        digest, mt, body = self.get_manifest(ref, ref.tag, None)
        self.cache.record_ref(ref.tagged, digest)
        return digest, mt, body

    def resolve(self, ref: str | ImageReference) -> ResolvedImage:
        """What a reference points at, with the per-platform manifest digests."""
        r = parse_reference(ref) if isinstance(ref, str) else ref
        digest, mt, body = self._top(r)
        doc = json.loads(body)
        if mt in INDEX_TYPES or "manifests" in doc:
            plats = {p: m["digest"] for p, m in platform_entries(doc)}
        else:
            cfg = self._blob_json(r, doc["config"])
            plats = {str(Platform(cfg.get("os", "?"), cfg.get("architecture", "?"),
                                  cfg.get("variant"))): digest}
        return ResolvedImage(r.with_digest(digest), digest, mt, plats)

    # -- pull -------------------------------------------------------------------------------
    def pull(self, ref: str | ImageReference, platform: str) -> PulledImage:
        r = parse_reference(ref) if isinstance(ref, str) else ref
        start = time.monotonic()
        _, bytes_before = self.fetcher.stats.snapshot()
        top_digest, top_type, body = self._top(r)
        mdigest, mbody, depth = top_digest, body, 0
        while _media_type(mbody, "") in INDEX_TYPES or "manifests" in json.loads(mbody):
            depth += 1
            if depth > 2:
                raise FetchError(f"{r}: index nesting too deep")
            entry = select_platform(json.loads(mbody), platform)
            mdigest, _, mbody = self.get_manifest(r, entry["digest"], entry["digest"])
        manifest = json.loads(mbody)
        mt = _media_type(mbody, "")
        if mt not in MANIFEST_TYPES and "layers" not in manifest:
            raise FetchError(f"{r}: unsupported manifest type {mt or '?'} (schema 1?)",
                             hint="only OCI and Docker v2 schema 2 images are supported")
        descs = [manifest["config"], *manifest.get("layers", [])]
        self._fetch_blobs(r, descs)
        config = self.cache.read_json(manifest["config"]["digest"])
        want = parse_platform(platform)
        if (config.get("os"), config.get("architecture")) != (want.os, want.architecture):
            raise FetchError(f"{r}: config says {config.get('os')}/{config.get('architecture')}, "
                             f"expected {platform}")
        _, bytes_after = self.fetcher.stats.snapshot()
        return PulledImage(
            ref=r,
            digest=top_digest,
            media_type=top_type,
            manifest_digest=mdigest,
            manifest=manifest,
            config=config,
            platform=platform,
            size=sum(int(d.get("size", 0)) for d in descs),
            downloaded=bytes_after - bytes_before,
            seconds=time.monotonic() - start,
            redirect_hosts=set(self.fetcher.stats.redirect_hosts),
        )

    def _blob_json(self, ref: ImageReference, desc: dict[str, Any]) -> Any:
        self._fetch_blobs(ref, [desc])
        return self.cache.read_json(desc["digest"])

    def _fetch_blobs(self, ref: ImageReference, descs: list[dict[str, Any]]) -> None:
        todo = [d for d in descs if not self.cache.has(d["digest"])]
        if not todo:
            return
        if self.fetcher.offline:
            raise OfflineMissError(f"blob {todo[0]['digest']} of {ref}")
        auth = self._auth(ref)

        def one(d: dict[str, Any]) -> None:
            self.fetcher.download(
                self.blob_url(ref, d["digest"]),
                sha256=d["digest"],
                size=int(d["size"]) if "size" in d else None,
                credentials=auth,
                what=f"{ref.name} blob {d['digest'][:19]}",
            )

        with ThreadPoolExecutor(max_workers=max(1, self.jobs)) as ex:
            futures = [ex.submit(one, d) for d in todo]
            done, pending = wait(futures, return_when=FIRST_EXCEPTION)
            for f in pending:
                f.cancel()
            for f in futures:
                if f.done() and not f.cancelled() and f.exception():
                    raise f.exception()  # type: ignore[misc]


def _media_type(body: bytes, header: str) -> str:
    try:
        mt = json.loads(body).get("mediaType")
    except (json.JSONDecodeError, AttributeError):
        mt = None
    return str(mt or header.split(";", 1)[0].strip())
