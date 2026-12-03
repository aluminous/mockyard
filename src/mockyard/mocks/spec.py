"""Declarative pieces shared by the host, the client and the CLI.

``mock.yaml`` (:class:`MockConfig`), ``stubs.yaml`` (:class:`Stub`), response specs, request
patterns and path templates. Validation errors are :class:`MockSpecError` with a message that
says which file/field is wrong and what to write instead.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks import jsonpath

NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOSTNAME_RE = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
UNCLAIMED = "_unclaimed"
"""Pseudo-mock name under which calls to hostnames that no mock claims are recorded."""

REDACTED_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)
REDACTED = "<redacted>"


class MockSpecError(ValueError):
    """A mock folder, stub, expectation or response spec is invalid."""


# ------------------------------------------------------------------------------- names, hosts


def check_name(name: str, *, what: str = "mock name") -> str:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise MockSpecError(
            f"invalid {what} {name!r}: use lowercase letters, digits and '-' (a DNS label), "
            "for example 'scanner' or 'billing-api'"
        )
    return name


def normalize_host(value: str) -> str:
    """Host header value -> comparison form: port dropped, lowercased, trailing dot removed."""
    host = value.strip().lower()
    if host.startswith("["):  # IPv6 literal
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0].rstrip(".") if ":" in host else host.rstrip(".")


def check_hostname(host: str) -> str:
    norm = normalize_host(host) if isinstance(host, str) else ""
    if not HOSTNAME_RE.match(norm):
        raise MockSpecError(
            f"invalid hostname {host!r}: use a DNS name such as 'scanner' or 'scanner.corp.test'"
        )
    return norm


def check_method(method: str) -> str:
    upper = str(method).upper()
    if upper not in METHODS:
        raise MockSpecError(f"invalid HTTP method {method!r}: use one of {', '.join(METHODS)}")
    return upper


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Credentials replaced by the journal's key rule, their kind kept: ``Authorization: Bearer
    <redacted>`` (also ``Basic``, ...), ``Cookie: sid=<redacted>``, ``X-Api-Key: <redacted>``,
    ``X-Auth-Token: <redacted>``."""
    from mockyard.runtime.journal import is_sensitive_key, redact_value

    return {k: (redact_value(k, v) if v and is_sensitive_key(k) else v)
            for k, v in headers.items()}


def redact_query(query: str) -> str:
    """A raw query string with the value of each parameter whose name matches the journal's key
    rule (``access_token``, ``client_secret``, ``password``, ...) replaced by ``<redacted>``;
    everything else is kept byte for byte."""
    from mockyard.runtime.journal import is_sensitive_key

    if not query:
        return query
    parts = []
    for part in query.split("&"):
        name, eq, value = part.partition("=")
        if eq and value and value != REDACTED and is_sensitive_key(urllib.parse.unquote_plus(name)):
            part = f"{name}={REDACTED}"
        parts.append(part)
    return "&".join(parts)


def is_redacted_header(value: str) -> bool:
    """A header value redaction produced (``<redacted>``, ``Bearer <redacted>``, ...)."""
    from mockyard.runtime.journal import is_redacted

    return is_redacted(value)


# ----------------------------------------------------------------------------- path templates

_PARAM = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)(?::[a-z]+)?\}$")


def template_segments(path: str) -> list[str | None]:
    """``/v1/scans/{id}`` -> ``['v1', 'scans', None]`` (None = any single segment)."""
    path = path.split("?", 1)[0]
    return [None if _PARAM.match(s) else s for s in path.strip("/").split("/")]


def is_template(path: str) -> bool:
    return any(s is None for s in template_segments(path))


def path_matches(template: str, path: str) -> bool:
    """Does a concrete ``path`` match ``template`` (``{param}`` = one non-empty segment)?"""
    want = template_segments(template)
    got = urllib.parse.unquote(path.split("?", 1)[0]).strip("/").split("/")
    if len(want) != len(got):
        return False
    return all(w is None and g != "" or w == g for w, g in zip(want, got, strict=True))


def templates_overlap(a: str, b: str) -> bool:
    """True when some concrete path matches both templates."""
    sa, sb = template_segments(a), template_segments(b)
    if len(sa) != len(sb):
        return False
    return all(x is None or y is None or x == y for x, y in zip(sa, sb, strict=True))


def normalize_template(path: str) -> str:
    return "/" + "/".join("{}" if s is None else s for s in template_segments(path))


# ------------------------------------------------------------------------------ responses

RESPONSE_KEYS = ("status", "json", "body", "headers", "delay_ms")


@dataclass(frozen=True)
class ResponseSpec:
    status: int = 200
    json: Any = None
    has_json: bool = False
    body: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    delay_ms: int = 0

    @classmethod
    def parse(cls, raw: Any, *, where: str = "response") -> ResponseSpec:
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise MockSpecError(f"{where} must be a mapping with keys {', '.join(RESPONSE_KEYS)}")
        unknown = sorted(set(raw) - set(RESPONSE_KEYS))
        if unknown:
            raise MockSpecError(
                f"{where}: unknown key(s) {', '.join(map(repr, unknown))}; "
                f"allowed keys are {', '.join(RESPONSE_KEYS)}"
            )
        status = raw.get("status", 200)
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            raise MockSpecError(f"{where}.status must be an integer HTTP status, got {status!r}")
        if "json" in raw and "body" in raw:
            raise MockSpecError(f"{where}: give either 'json' or 'body', not both")
        body = raw.get("body")
        if body is not None and not isinstance(body, str):
            raise MockSpecError(f"{where}.body must be a string; use 'json' for structured bodies")
        headers = raw.get("headers") or {}
        if not isinstance(headers, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str | int) for k, v in headers.items()
        ):
            raise MockSpecError(f"{where}.headers must map header names to string values")
        delay = raw.get("delay_ms", 0)
        if isinstance(delay, bool) or not isinstance(delay, int | float) or delay < 0:
            raise MockSpecError(f"{where}.delay_ms must be a non-negative number of milliseconds")
        if "json" in raw:
            try:
                json.dumps(raw["json"])
            except (TypeError, ValueError) as exc:
                raise MockSpecError(f"{where}.json is not JSON-serializable: {exc}") from exc
        return cls(
            status=status,
            json=raw.get("json"),
            has_json="json" in raw,
            body=body,
            headers={str(k): str(v) for k, v in headers.items()},
            delay_ms=int(delay),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        if self.has_json:
            out["json"] = self.json
        if self.body is not None:
            out["body"] = self.body
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.delay_ms:
            out["delay_ms"] = self.delay_ms
        return out

    def render(self) -> tuple[int, list[tuple[str, str]], bytes]:
        headers = dict(self.headers)
        lower = {k.lower() for k in headers}
        if self.has_json:
            content = json.dumps(self.json).encode()
            if "content-type" not in lower:
                headers["Content-Type"] = "application/json"
        else:
            content = (self.body or "").encode()
            if self.body is not None and "content-type" not in lower:
                headers["Content-Type"] = "text/plain; charset=utf-8"
        return self.status, list(headers.items()), content

    async def wait(self) -> None:
        if self.delay_ms:
            await asyncio.sleep(self.delay_ms / 1000)


# ------------------------------------------------------------------------------ patterns


@dataclass(frozen=True)
class RequestPattern:
    """What a stub or expectation matches. ``path`` is exact (stubs may use ``{param}``)."""

    path: str
    method: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    json_paths: dict[str, Any] = field(default_factory=dict)
    templates: bool = False

    @classmethod
    def parse(
        cls,
        *,
        path: Any,
        method: Any = None,
        headers: Any = None,
        json_paths: Any = None,
        templates: bool = False,
        where: str = "request",
    ) -> RequestPattern:
        if not isinstance(path, str) or not path.startswith("/"):
            raise MockSpecError(f"{where}.path must start with '/', got {path!r}")
        if "?" in path:
            raise MockSpecError(
                f"{where}.path {path!r} contains a query string; paths match without the query"
            )
        if not templates and is_template(path):
            raise MockSpecError(
                f"{where}.path {path!r} is a template; expectations match exact paths only"
            )
        headers = headers or {}
        if not isinstance(headers, Mapping):
            raise MockSpecError(f"{where}.headers must map header names to exact values")
        json_paths = json_paths or {}
        if not isinstance(json_paths, Mapping):
            raise MockSpecError(f"{where}.json_paths must map JSON paths to expected values")
        for jp in json_paths:
            try:
                jsonpath.parse(jp)
            except jsonpath.JsonPathError as exc:
                raise MockSpecError(f"{where}.json_paths: {exc}") from exc
        return cls(
            path=path,
            method=check_method(method) if method else None,
            headers={str(k).lower(): str(v) for k, v in headers.items()},
            json_paths=dict(json_paths),
            templates=templates,
        )

    def matches(self, method: str, path: str, headers: Mapping[str, str], body: Any) -> bool:
        if self.method and self.method != method:
            return False
        if self.templates:
            if not path_matches(self.path, path):
                return False
        elif urllib.parse.unquote(path) != urllib.parse.unquote(self.path):
            return False
        for name, value in self.headers.items():
            if headers.get(name) != value:
                return False
        return not self.json_paths or jsonpath.matches(body, self.json_paths)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.method:
            out["method"] = self.method
        out["path"] = self.path
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.json_paths:
            out["json_paths"] = dict(self.json_paths)
        return out


@dataclass(frozen=True)
class Stub:
    pattern: RequestPattern
    response: ResponseSpec

    @classmethod
    def parse(cls, raw: Any, *, where: str) -> Stub:
        if not isinstance(raw, Mapping):
            raise MockSpecError(f"{where} must be a mapping with method, path and response")
        unknown = sorted(set(raw) - {"method", "path", "headers", "json_paths", "response"})
        if unknown:
            raise MockSpecError(
                f"{where}: unknown key(s) {', '.join(map(repr, unknown))}; "
                "allowed keys are method, path, headers, json_paths, response"
            )
        pattern = RequestPattern.parse(
            path=raw.get("path"),
            method=raw.get("method"),
            headers=raw.get("headers"),
            json_paths=raw.get("json_paths"),
            templates=True,
            where=where,
        )
        return cls(pattern, ResponseSpec.parse(raw.get("response"), where=f"{where}.response"))


def load_stubs(path: Path) -> list[Stub]:
    if not path.is_file():
        return []
    raw = _load_yaml(path)
    if raw is None:
        return []
    items = raw.get("stubs") if isinstance(raw, Mapping) else None
    if items is None and isinstance(raw, Mapping) and not raw:
        return []
    if not isinstance(items, list):
        raise MockSpecError(f"{path}: expected a top-level 'stubs:' list")
    return [Stub.parse(item, where=f"{path.name}: stubs[{i}]") for i, item in enumerate(items)]


# ------------------------------------------------------------------------------ mock.yaml


RECORDED_SOURCE = "recorded"
"""``client_calls[].source`` of a call observed through the mock host (``mock capture``)
rather than found in the application's source."""
TEST_SOURCE = "test"
"""``client_calls[].source`` of a **test lever**: a route the tests call (``PUT /__scenario``,
``yard.mocks.service(name).state``), never the application; it counts as used and has no
call site to find."""


@dataclass(frozen=True)
class ClientCall:
    method: str
    path: str
    source: str
    note: str | None = None

    @property
    def recorded(self) -> bool:
        return self.source == RECORDED_SOURCE

    @property
    def lever(self) -> bool:
        """A test lever (``source: test``): called by the tests, not by the application."""
        return self.source == TEST_SOURCE


@dataclass(frozen=True)
class UpstreamFile:
    path: str
    sha256: str | None


@dataclass(frozen=True)
class MockConfig:
    name: str
    hostnames: tuple[str, ...]
    description: str = ""
    client_calls: tuple[ClientCall, ...] = ()
    upstream_repo: str | None = None
    upstream_paths: tuple[UpstreamFile, ...] = ()
    openapi: str | None = None
    openapi_source: str | None = None
    openapi_sha256: str | None = None
    spec_fallback: bool = False
    proxy: str | None = None
    ports: tuple[int, ...] = ()
    """Ports besides 80 the mock is reached on, from `hostnames` entries `host:port` (in a
    cluster the mocks Service opens them; `serve all` listens on them)."""
    tls_ports: tuple[int, ...] = ()
    """Ports besides 443 the mock is reached on over TLS, from `hostnames` entries
    `https://host:port` (`serve all` listens on them with TLS)."""

    @classmethod
    def load(cls, folder: Path) -> MockConfig:
        path = folder / "mock.yaml"
        if not path.is_file():
            raise MockSpecError(
                f"{folder}: no mock.yaml; create one with `mockyard mock new {folder.name}`"
            )
        raw = _load_yaml(path)
        if not isinstance(raw, Mapping):
            raise MockSpecError(f"{path}: expected a mapping with at least 'name'")
        return cls.parse(raw, where=str(path), folder_name=folder.name)

    @classmethod
    def parse(cls, raw: Mapping[str, Any], *, where: str, folder_name: str | None) -> MockConfig:
        allowed = {
            "name", "hostnames", "description", "client_calls", "upstream", "openapi", "proxy",
            "spec_fallback",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise MockSpecError(
                f"{where}: unknown key(s) {', '.join(map(repr, unknown))}; "
                f"allowed keys are {', '.join(sorted(allowed))}"
            )
        name = check_name(raw.get("name", folder_name))
        hosts = raw.get("hostnames") or []
        if not isinstance(hosts, list):
            raise MockSpecError(f"{where}: hostnames must be a list of DNS names")
        entries = [_host_entry(h, where) for h in hosts]
        hostnames = [name] + [h for h, _, _ in entries]
        ports = sorted({p for _, p, tls in entries if p is not None and not tls})
        tls_ports = sorted({p for _, p, tls in entries if p is not None and tls})
        both = sorted(set(ports) & set(tls_ports))
        if both:
            raise MockSpecError(f"{where}: port {both[0]} is claimed both as plain HTTP "
                                f"(host:{both[0]}) and as TLS (https://host:{both[0]}); a port "
                                "speaks one of the two")
        calls = []
        for i, item in enumerate(raw.get("client_calls") or []):
            w = f"{where}: client_calls[{i}]"
            if not isinstance(item, Mapping) or not {"method", "path", "source"} <= set(item):
                raise MockSpecError(
                    f"{w} needs method, path and source (e.g. source: src/app/client.py:42)"
                )
            p = item["path"]
            if not isinstance(p, str) or not p.startswith("/"):
                raise MockSpecError(f"{w}.path must start with '/'")
            calls.append(
                ClientCall(check_method(item["method"]), p, str(item["source"]), item.get("note"))
            )
        upstream = raw.get("upstream") or {}
        if not isinstance(upstream, Mapping):
            raise MockSpecError(f"{where}: upstream must be a mapping with repo and paths")
        files = []
        for i, item in enumerate(upstream.get("paths") or []):
            if isinstance(item, str):
                item = {"path": item}
            if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
                raise MockSpecError(f"{where}: upstream.paths[{i}] needs a 'path'")
            digest = item.get("sha256")
            files.append(UpstreamFile(item["path"], None if digest is None else str(digest)))
        proxy = raw.get("proxy")
        if proxy is not None:
            proxy = check_upstream_url(proxy)
        openapi, openapi_source, openapi_sha = _parse_openapi(raw.get("openapi"), where)
        fallback = raw.get("spec_fallback", False)
        if not isinstance(fallback, bool):
            raise MockSpecError(f"{where}: spec_fallback must be true or false")
        if fallback and not openapi:
            raise MockSpecError(
                f"{where}: spec_fallback: true needs 'openapi' (the API description to answer "
                "from); add it or remove spec_fallback"
            )
        return cls(
            name=name,
            hostnames=tuple(dict.fromkeys(hostnames)),
            description=str(raw.get("description") or ""),
            client_calls=tuple(calls),
            upstream_repo=upstream.get("repo"),
            upstream_paths=tuple(files),
            openapi=openapi,
            openapi_source=openapi_source,
            openapi_sha256=openapi_sha,
            spec_fallback=fallback,
            proxy=proxy,
            ports=tuple(ports),
            tls_ports=tuple(tls_ports),
        )


def hostname_claim(text: str) -> str:
    """A `hostnames` entry for what a user typed (``mock new --hostname``): a hostname, a
    ``host:port``, or a URL whose path and query are dropped. ``https://api.vendor.com``
    becomes ``api.vendor.com`` (a claimed hostname answers HTTPS on 443 anyway);
    ``https://api.vendor.com:8443`` stays a TLS port claim."""
    value = text.strip()
    if "://" in value:
        scheme, _, rest = value.partition("://")
        value = f"{scheme}://{rest.split('/', 1)[0].split('?', 1)[0]}"
    host, port, tls = _host_entry(value, "--hostname")
    if port is None:
        return host
    return f"https://{host}:{port}" if tls else f"{host}:{port}"


def _host_entry(entry: Any, where: str) -> tuple[str, int | None, bool]:
    """A `hostnames` entry -> (hostname, extra port or None, TLS). ``host`` and ``host:port``
    are plain HTTP (every claimed hostname also answers HTTPS on 443); ``https://host:port``
    claims a TLS port; ``https://host`` and ``http://host[:port]`` mean what the bare forms
    mean."""
    text = str(entry).strip()
    tls = False
    if "://" in text:
        scheme, _, rest = text.partition("://")
        if scheme.lower() not in ("http", "https") or not rest or "/" in rest.rstrip("/"):
            raise MockSpecError(f"{where}: hostnames entry {entry!r}: write host, host:port or "
                                "https://host:port (no path)")
        tls = scheme.lower() == "https"
        text = rest.rstrip("/")
    port: int | None = None
    if not text.startswith("[") and text.count(":") == 1:
        raw = text.rsplit(":", 1)[1]
        if not raw.isdigit() or not 0 < int(raw) < 65536:
            raise MockSpecError(f"{where}: hostnames entry {entry!r}: the port must be 1-65535")
        port = int(raw)
    host = check_hostname(text)
    if port == (80 if tls else 443):
        raise MockSpecError(
            f"{where}: hostnames entry {entry!r}: port {port} is the "
            f"{'plain HTTP' if tls else 'HTTPS'} port of every claimed hostname; write "
            f"{host!r} alone (it answers http:// on 80 and https:// on 443)")
    if port == (443 if tls else 80):
        port = None
    return host, port, tls


def _parse_openapi(value: Any, where: str) -> tuple[str | None, str | None, str | None]:
    """``openapi: file`` or ``openapi: {path, source?, sha256?}``."""
    if value is None:
        return None, None, None
    if isinstance(value, str):
        return value, None, None
    if not isinstance(value, Mapping) or not isinstance(value.get("path"), str):
        raise MockSpecError(
            f"{where}: openapi must be a file name (openapi: openapi.yaml) or a mapping with "
            "'path' and optional 'source' and 'sha256'"
        )
    unknown = sorted(set(value) - {"path", "source", "sha256"})
    if unknown:
        raise MockSpecError(
            f"{where}: openapi: unknown key(s) {', '.join(map(repr, unknown))}; allowed keys "
            "are path, source, sha256"
        )
    source = value.get("source")
    digest = value.get("sha256")
    return (value["path"], None if source is None else str(source),
            None if digest is None else str(digest))


def check_upstream_url(url: Any) -> str:
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        raise MockSpecError(f"proxy target {url!r} must be an absolute http:// or https:// URL")
    if parts.username or parts.password:
        raise MockSpecError("proxy target must not contain credentials; send them as headers")
    if parts.query or parts.fragment:
        raise MockSpecError(f"proxy target {url!r} must not have a query string or fragment")
    return url.rstrip("/")


def _load_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise MockSpecError(_yaml_error(path, exc)) from exc


def _yaml_error(path: Path, exc: yaml.YAMLError) -> str:
    """The parse error, plus "quote the value" when an unquoted ``: `` inside a value broke it
    (``description: Fulfilment: ships orders``)."""
    msg = f"{path}: not valid YAML: {exc}"
    mark = getattr(exc, "problem_mark", None)
    problem = str(getattr(exc, "problem", "") or "")
    if mark is None or "mapping values are not allowed" not in problem:
        return msg
    try:
        line = path.read_text().splitlines()[mark.line]
    except (OSError, IndexError):
        return msg
    key, sep, value = line.partition(": ")
    if not sep or not value.strip() or value.lstrip().startswith(("'", '"')):
        return msg
    quoted = json.dumps(value.strip())
    return (f"{path}: line {mark.line + 1}: the value contains ': ', so YAML reads it as a "
            f"nested key; quote the value: {key.rstrip()}: {quoted}  (parser: {problem})")
