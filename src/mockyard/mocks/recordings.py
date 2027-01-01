"""``recordings.yaml``: real responses captured through the proxy, kept in the mock folder.

They are the mock's provenance (what the real service answered, when, from which base URL) and
its replay data: ``mockyard mock check`` sends every recorded request to the mock in-process,
in file order, and compares the answer with the recorded one (:func:`replay`).

Comparison rules (also in docs/mocks.md):

* status differs                                   -> ``replay_status`` (error; bodies are
  then not compared)
* recorded JSON, mock answered no JSON              -> ``replay_body`` (error)
* recorded field missing from the mock's answer     -> ``replay_missing_field`` (error)
* type differs (string/number/boolean/object/list)  -> ``replay_type`` (error; warning when one
  side is null)
* field the real service did not return             -> ``replay_extra_field`` (warning)
* list length differs                               -> ``replay_length`` (warning)
* value differs                                     -> ``replay_value`` (warning), or
  ``replay_volatile`` (info) when the field looks volatile: its name is id/uuid/token/etag-like
  or ends in time/date/_at, or both values look like ids, UUIDs or timestamps
* paths listed under ``ignore`` (per recording or for the whole file) are not compared at all.

Volatile string values the mock answered differently (a created id) are substituted into the
later requests' paths, queries and JSON bodies, so a create-then-get sequence replays against a
mock that generates its own ids.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from mockyard.mocks.spec import (
    REDACTED_HEADERS,
    MockSpecError,
    check_method,
    is_redacted_header,
)
from mockyard_emulators.core.journal import redact_query

if TYPE_CHECKING:
    from mockyard.mocks.loader import LoadedMock

RECORDINGS_FILE = "recordings.yaml"
REQUEST_HEADERS = ("accept", "content-type", "if-match", "if-none-match")
RESPONSE_HEADERS = ("content-type", "etag", "link", "location", "retry-after")

HEADER = """\
# Real responses recorded through the proxy by `mockyard mock capture {name}`.
# Provenance for the mock and replay data: `mockyard mock check` sends each request to the
# mock (in this order) and compares the answers. Reference: docs/mocks.md (Recordings).
# Authorization, cookie and API-key headers are redacted; bodies are NOT: replace tokens and
# personal data with fake values here (and in stubs.yaml) before committing.
# ignore: JSON paths ($.a.b, $.items[*].id) the replay does not compare; per recording or
# for the whole file.
"""


@dataclass
class Recording:
    id: int
    at: str
    base_url: str | None
    method: str
    path: str
    query: str
    request_headers: dict[str, str]
    request_body: Any
    status: int
    response_headers: dict[str, str]
    response_body: Any
    ignore: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        q = f"?{self.query}" if self.query else ""
        return f"#{self.id} {self.method} {self.path}{q}"

    def identity(self) -> str:
        """Equal for the same exchange (used to de-duplicate)."""
        return json.dumps([self.method, self.path, self.query, self.request_body, self.status,
                           self.response_body], sort_keys=True, default=str)

    def request_key(self) -> str:
        return json.dumps([self.query, self.request_body], sort_keys=True, default=str)

    def response_key(self) -> str:
        return json.dumps([self.status, self.response_body], sort_keys=True, default=str)

    def to_dict(self) -> dict[str, Any]:
        req: dict[str, Any] = {"method": self.method, "path": self.path}
        if self.query:
            req["query"] = self.query
        if self.request_headers:
            req["headers"] = dict(sorted(self.request_headers.items()))
        if self.request_body is not None:
            req["body"] = self.request_body
        resp: dict[str, Any] = {"status": self.status}
        if self.response_headers:
            resp["headers"] = dict(sorted(self.response_headers.items()))
        if self.response_body is not None:
            resp["body"] = self.response_body
        out: dict[str, Any] = {"id": self.id, "at": self.at}
        if self.base_url:
            out["base_url"] = self.base_url
        out["request"] = req
        out["response"] = resp
        if self.ignore:
            out["ignore"] = list(self.ignore)
        return out

    @classmethod
    def parse(cls, raw: Any, *, where: str) -> Recording:
        if not isinstance(raw, dict):
            raise MockSpecError(f"{where} must be a mapping with id, at, request and response")
        unknown = sorted(set(raw) - {"id", "at", "base_url", "request", "response", "ignore"})
        if unknown:
            raise MockSpecError(f"{where}: unknown key(s) {', '.join(map(repr, unknown))}; "
                                "allowed keys are id, at, base_url, request, response, ignore")
        req, resp = raw.get("request"), raw.get("response")
        if not isinstance(req, dict) or not isinstance(req.get("path"), str):
            raise MockSpecError(f"{where}.request needs method and path")
        if not isinstance(resp, dict) or not isinstance(resp.get("status"), int):
            raise MockSpecError(f"{where}.response needs an integer status")
        ignore = raw.get("ignore") or []
        if not isinstance(ignore, list) or not all(isinstance(i, str) for i in ignore):
            raise MockSpecError(f"{where}.ignore must be a list of JSON paths like $.createdAt")
        for pattern in ignore:
            _ignore_regex(pattern, where)
        return cls(
            id=int(raw.get("id") or 0),
            at=str(raw.get("at") or ""),
            base_url=raw.get("base_url"),
            method=check_method(req.get("method", "GET")),
            path=req["path"],
            query=str(req.get("query") or ""),
            request_headers={str(k).lower(): str(v) for k, v in (req.get("headers") or {}).items()},
            request_body=req.get("body"),
            status=resp["status"],
            response_headers={str(k).lower(): str(v)
                              for k, v in (resp.get("headers") or {}).items()},
            response_body=resp.get("body"),
            ignore=list(ignore),
        )

    @classmethod
    def from_call(cls, record: dict[str, Any]) -> Recording:
        """From a host call record (``GET /__mocks/calls``); headers are already redacted."""
        req, resp = record["request"], record["response"]
        req_headers = {k: v for k, v in req["headers"].items()
                       if k in REQUEST_HEADERS or (k in REDACTED_HEADERS and is_redacted_header(v))}
        resp_headers = {k: v for k, v in resp["headers"].items() if k in RESPONSE_HEADERS}
        return cls(
            id=0,
            at=str(record.get("at") or ""),
            base_url=record.get("target"),
            method=req["method"],
            path=req["path"],
            query=redact_query(req.get("query") or ""),
            request_headers=req_headers,
            request_body=req.get("body"),
            status=resp["status"],
            response_headers=resp_headers,
            response_body=resp.get("body"),
        )


@dataclass
class Recordings:
    items: list[Recording] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)

    @property
    def newest(self) -> str | None:
        dates = sorted(r.at for r in self.items if r.at)
        return dates[-1] if dates else None

    def merge(self, new: list[Recording]) -> list[Recording]:
        """Append recordings not already present (same exchange); returns the added ones."""
        seen = {r.identity() for r in self.items}
        next_id = max((r.id for r in self.items), default=0) + 1
        added = []
        for rec in new:
            if rec.identity() in seen:
                continue
            seen.add(rec.identity())
            rec.id = next_id
            next_id += 1
            self.items.append(rec)
            added.append(rec)
        return added

    def dump(self, name: str) -> str:
        data: dict[str, Any] = {}
        if self.ignore:
            data["ignore"] = list(self.ignore)
        data["recordings"] = [r.to_dict() for r in self.items]
        body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100,
                              default_flow_style=False)
        return HEADER.format(name=name) + body


def load_recordings(folder: Path) -> Recordings | None:
    """``recordings.yaml`` of a mock folder, or None when there is none."""
    path = folder / RECORDINGS_FILE
    if not path.is_file():
        return None
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise MockSpecError(f"{path}: not valid YAML: {exc}") from exc
    if raw is None:
        return Recordings()
    if not isinstance(raw, dict) or not isinstance(raw.get("recordings", []), list):
        raise MockSpecError(f"{path}: expected a top-level 'recordings:' list")
    unknown = sorted(set(raw) - {"recordings", "ignore"})
    if unknown:
        raise MockSpecError(f"{path}: unknown key(s) {', '.join(map(repr, unknown))}; "
                            "allowed keys are recordings, ignore")
    ignore = raw.get("ignore") or []
    if not isinstance(ignore, list):
        raise MockSpecError(f"{path}: ignore must be a list of JSON paths")
    for pattern in ignore:
        _ignore_regex(pattern, path.name)
    items = [Recording.parse(item, where=f"{path.name}: recordings[{i}]")
             for i, item in enumerate(raw.get("recordings") or [])]
    return Recordings(items, list(ignore))


# ------------------------------------------------------------------------------ comparison

_VOLATILE_KEY = re.compile(
    r"(?:^|[_\-.])(?:id|ids|uuid|guid|etag|token|nonce|cursor|version|revision)$"
    r"|(?:Id|ID|Uuid|Token|Etag)$"
    r"|(?:time|Time|date|Date|timestamp|Timestamp|_at|At|_on|created|updated|modified|expires)$",
)
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?"
                        r"(?:Z|[+-]\d{2}:?\d{2})?$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_IDISH = re.compile(r"^(?:[A-Za-z]+[-_])*[A-Za-z]*[-_]?\d+$|^[0-9a-f]{8,}$", re.I)
_SIMPLE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class Diff:
    level: str
    code: str
    where: str
    message: str


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    return "object"


def _child(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    return f"{path}.{key}" if _SIMPLE_KEY.match(key) else f"{path}[{json.dumps(key)}]"


def _ignore_regex(pattern: Any, where: str) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern.startswith("$"):
        raise MockSpecError(f"{where}: ignore entry {pattern!r} must be a JSON path such as "
                            "$.createdAt or $.items[*].id")
    rx = re.escape(pattern).replace(r"\[\*\]", r"\[\d+\]").replace(r"\.\*", r"\.[^.\[]+")
    return re.compile(rx + r"(?:$|[.\[])")


def _volatile(key: str, recorded: Any, actual: Any) -> bool:
    if key and _VOLATILE_KEY.search(key):
        return True
    if isinstance(recorded, str) and isinstance(actual, str):
        return all(_TIMESTAMP.match(v) or _UUID.match(v) or _IDISH.match(v)
                   for v in (recorded, actual))
    return False


def compare(recorded: Any, actual: Any, ignore: list[re.Pattern[str]],
            mapping: dict[str, str] | None = None) -> list[Diff]:
    """Differences between a recorded and an actual JSON body (rules: module docstring).
    Volatile string differences are added to ``mapping`` (recorded -> actual)."""
    out: list[Diff] = []

    def ignored(path: str) -> bool:
        return any(rx.match(path) for rx in ignore)

    def walk(rec: Any, act: Any, path: str, key: str) -> None:
        if ignored(path):
            return
        rk, ak = _kind(rec), _kind(act)
        if rk != ak:
            level = "warning" if "null" in (rk, ak) else "error"
            out.append(Diff(level, "replay_type", path,
                            f"{path} is {ak} ({_short(act)}), the real service returned {rk} "
                            f"({_short(rec)})"))
            return
        if rk == "object":
            for k in rec:
                if k not in act:
                    if not ignored(_child(path, k)):
                        out.append(Diff("error", "replay_missing_field", _child(path, k),
                                        f"{_child(path, k)} is missing (the real service "
                                        f"returned {_short(rec[k])})"))
                else:
                    walk(rec[k], act[k], _child(path, k), k)
            for k in act:
                if k not in rec and not ignored(_child(path, k)):
                    out.append(Diff("warning", "replay_extra_field", _child(path, k),
                                    f"{_child(path, k)} ({_short(act[k])}) is not in the real "
                                    "service's response"))
        elif rk == "list":
            if len(rec) != len(act):
                out.append(Diff("warning", "replay_length", path,
                                f"{path} has {len(act)} item(s), the real service returned "
                                f"{len(rec)}"))
            for i, (r, a) in enumerate(zip(rec, act, strict=False)):
                walk(r, a, _child(path, i), key)
        elif rec != act:
            if _volatile(key, rec, act):
                if mapping is not None and isinstance(rec, str) and isinstance(act, str) \
                        and len(rec) >= 3:
                    mapping[rec] = act
                out.append(Diff("info", "replay_volatile", path,
                                f"{path} is {_short(act)}, recorded {_short(rec)} (looks "
                                "volatile: id or time)"))
            else:
                out.append(Diff("warning", "replay_value", path,
                                f"{path} is {_short(act)}, the real service returned "
                                f"{_short(rec)}"))

    walk(recorded, actual, "$", "")
    return out


def _short(v: Any) -> str:
    text = json.dumps(v, default=str)
    return text if len(text) <= 60 else text[:57] + "..."


# ------------------------------------------------------------------------------ replay


@dataclass
class ReplayResult:
    recording: Recording
    path: str
    status: int
    body: Any
    matched_by: str
    diffs: list[Diff]


def _substitute(value: Any, mapping: dict[str, str]) -> Any:
    if not mapping:
        return value
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [_substitute(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, mapping) for k, v in value.items()}
    return value


def _substitute_path(path: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return path
    segments = path.split("/")
    return "/".join(urllib.parse.quote(mapping.get(urllib.parse.unquote(s),
                                                   urllib.parse.unquote(s)), safe=":@!$&'()*+,;=")
                    if s else s for s in segments)


def _substitute_query(query: str, mapping: dict[str, str]) -> str:
    if not mapping or not query:
        return query
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    return urllib.parse.urlencode([(k, mapping.get(v, v)) for k, v in pairs])


def replay(loaded: LoadedMock, recordings: Recordings,
           after: Callable[[Any, list[ReplayResult]], None] | None = None) -> list[ReplayResult]:
    """Send every recording to the mock (handlers, stubs, spec fallback; never the proxy, never
    the network), in order, from a fresh state; compare each answer with the recording.
    ``after(client, results)`` runs with the same client and state once all are replayed."""
    from starlette.testclient import TestClient

    from mockyard.mocks.host import offline_host

    host = offline_host(loaded)
    loaded.reset()
    mapping: dict[str, str] = {}
    results = []
    global_ignore = [_ignore_regex(p, RECORDINGS_FILE) for p in recordings.ignore]
    try:
        client = TestClient(host, base_url=f"http://{loaded.name}")
        for rec in recordings.items:
            path = _substitute_path(rec.path, mapping)
            query = _substitute_query(rec.query, mapping)
            headers = {k: v for k, v in rec.request_headers.items()}
            body = _substitute(rec.request_body, mapping)
            kwargs: dict[str, Any] = {"headers": headers}
            if isinstance(body, dict | list):
                kwargs["content"] = json.dumps(body).encode()
                headers.setdefault("content-type", "application/json")
            elif isinstance(body, str):
                kwargs["content"] = body.encode()
            elif body is not None:
                kwargs["content"] = json.dumps(body).encode()
            resp = client.request(rec.method, path + (f"?{query}" if query else ""), **kwargs)
            call = host._calls[-1]
            ignore = global_ignore + [_ignore_regex(p, rec.label) for p in rec.ignore]
            diffs = _compare_response(rec, resp.status_code, call.response_body,
                                      resp.headers.get("content-type", ""), ignore, mapping)
            results.append(ReplayResult(rec, path, resp.status_code, call.response_body,
                                        call.matched_by, diffs))
        if after is not None:
            after(client, results)
    finally:
        loaded.reset()
    return results


def _compare_response(rec: Recording, status: int, body: Any, ctype: str,
                      ignore: list[re.Pattern[str]], mapping: dict[str, str]) -> list[Diff]:
    diffs = []
    if status != rec.status:  # the bodies of different statuses are not comparable
        return [Diff("error", "replay_status", "status",
                     f"status {status} ({_short(body)}), the real service returned "
                     f"{rec.status}")]
    recorded = rec.response_body
    if isinstance(recorded, dict | list):
        if not isinstance(body, dict | list) or "json" not in ctype.lower():
            diffs.append(Diff("error", "replay_body", "$",
                              f"answered {'no body' if body is None else _short(body)} "
                              f"({ctype or 'no content type'}); the real service returned JSON"))
        else:
            diffs += compare(recorded, body, ignore, mapping)
    elif recorded is not None and recorded != body and not any(rx.match("$") for rx in ignore):
        diffs.append(Diff("warning", "replay_value", "$",
                          f"body is {_short(body)}, the real service returned {_short(recorded)}"))
    return diffs
