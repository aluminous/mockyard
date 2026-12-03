"""``mockyard mock capture``: turn calls the mock host recorded into files of the mock folder.

Input is the host's call records (``GET /__mocks/calls?mock=<name>``). Proxied calls
(``matched_by: proxy``) become ``recordings.yaml`` entries; from all recordings the command
proposes ``stubs.yaml`` entries and, where one stub cannot be faithful, replay handlers for
``mock.py``; every observed call becomes a ``client_calls`` entry (``source: recorded``).
Nothing is written without ``write=True``.
"""

from __future__ import annotations

import json
import pprint
import re
import textwrap
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks import jsonpath, skeleton
from mockyard.mocks.loader import LoadedMock, load_mock
from mockyard.mocks.openapi import sanitize_template
from mockyard.mocks.recordings import RECORDINGS_FILE, Recording, Recordings, load_recordings
from mockyard.mocks.spec import (
    RECORDED_SOURCE,
    REDACTED,
    MockConfig,
    MockSpecError,
    path_matches,
)
from mockyard.mocks.yamledit import append_list_items, remove_top_key

_SIMPLE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KEPT_RESPONSE_HEADERS = ("location", "etag", "retry-after", "link")
GENERATED_MARKER = "# mockyard capture: generated handlers below"

MOCK_PY = '''\
"""Mock of the {name} service, started by `mockyard mock capture {name}`.

The handlers below replay responses recorded from the real service (recordings.yaml). Replace
each with the minimum real behaviour (state in mock.state); `mockyard mock check {name}` replays
every recording against the mock and reports where it is no longer faithful.
"""

import json

from mockyard.mocks import Mock

mock = Mock("{name}")


def _body_key(raw: bytes) -> str:
    """Canonical form of a request body, used to look up recorded responses."""
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.dumps(json.loads(text), sort_keys=True)
    except ValueError:
        return text


def _replay(route: str, key: str, table: dict):
    """The recorded (body, status) responses for `key`, in order; the last one repeats.
    A key that was never recorded is unhandled: forwarded and recorded while mock.yaml has
    `proxy:`, else a 501 naming the key and the recorded keys."""
    if key not in table:
        return mock.unhandled(f"{{route}}: {{key!r}} was not recorded", request_key=key,
                              recorded=list(table))
    responses = table[key]
    seen = mock.state["_captured"]
    n = seen.get((route, key), 0)
    seen[(route, key)] = n + 1
    return responses[min(n, len(responses) - 1)]


{lookup}
{marker}
'''

LOOKUP_HELPER = '''\
def _lookup_recorded(route: str, key: str, table: dict, default=None, derived=None):
    """The recorded (body, status) for a path segment value. Any other value is unhandled:
    forwarded and recorded while mock.yaml has `proxy:`; else a value in `derived` gets the
    list item it was built from, any other value `default` (the recorded error), and without
    one a 501."""
    if key in table:
        return table[key]
    otherwise = default
    if derived and key in derived:
        body, status, source = derived[key]
        otherwise = mock.derived(body, status, source=source)
    return mock.unhandled(f"{route}: {key!r} was not recorded", value=key,
                          recorded=list(table), otherwise=otherwise)

'''

_OLD_REPLAY = '''\
def _replay(route: str, key: str, table: dict):
    """The recorded (body, status) responses for `key`, in order; the last one repeats.
    A key that was never recorded gets the first key's responses."""
    responses = table.get(key) or next(iter(table.values()))
'''


def _upgrade_helpers(text: str) -> str:
    """Replace the `_replay` helper of an older capture (it answered an unrecorded key with
    the first recorded response) with the current one; same signature, so its handlers keep
    working."""
    if _OLD_REPLAY not in text:
        return text
    new = MOCK_PY[MOCK_PY.index("def _replay("):MOCK_PY.index("    seen = mock.state")]
    return text.replace(_OLD_REPLAY, new)


STUBS_HEADER = """\
# Static responses (lower priority than handlers in mock.py). Reference: docs/mocks.md
stubs: []
"""


def _body_key(body: Any) -> str:
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    return json.dumps(body, sort_keys=True)


def _leaves(body: Any, path: str = "$") -> dict[str, str]:
    """Scalar leaves of a JSON body as ``{json path: comparison string}``."""
    out: dict[str, str] = {}
    if isinstance(body, dict):
        for k, v in body.items():
            step = f".{k}" if _SIMPLE_KEY.match(k) else f"[{json.dumps(k)}]"
            out.update(_leaves(v, path + step))
    elif isinstance(body, list):
        for i, v in enumerate(body):
            out.update(_leaves(v, f"{path}[{i}]"))
    elif path != "$":
        out[path] = jsonpath.as_string(body)
    return out


def _function_of(recs: list[Recording], key: Callable[[Recording], str]) -> bool:
    seen: dict[str, str] = {}
    for r in recs:
        if seen.setdefault(key(r), r.response_key()) != r.response_key():
            return False
    return True


def _discriminating_path(recs: list[Recording]) -> str | None:
    """A request-body JSON path whose value alone decides the response (fewest distinct
    values first, then the shortest path)."""
    leaves = [_leaves(r.request_body) for r in recs]
    if not leaves or not all(leaves):
        return None
    common = set(leaves[0]).intersection(*leaves[1:])
    candidates = []
    for path in common:
        idx = {id(r): leaf[path] for r, leaf in zip(recs, leaves, strict=True)}
        if _function_of(recs, lambda r, idx=idx: idx[id(r)]):  # type: ignore[misc]
            candidates.append((len(set(idx.values())), len(path), path))
    return min(candidates)[2] if candidates else None


def stub_response(rec: Recording) -> dict[str, Any]:
    resp: dict[str, Any] = {"status": rec.status}
    body = rec.response_body
    ctype = rec.response_headers.get("content-type", "")
    if isinstance(body, dict | list) or (body is not None and "json" in ctype):
        resp["json"] = body
    elif body is not None:
        resp["body"] = body if isinstance(body, str) else json.dumps(body)
    headers = {k: v for k, v in rec.response_headers.items() if k in KEPT_RESPONSE_HEADERS}
    if "body" in resp and ctype:
        headers["content-type"] = ctype
    if headers:
        resp["headers"] = headers
    return resp


def _literal(value: Any, indent: int) -> str:
    text = pprint.pformat(value, width=96 - indent, sort_dicts=False)
    return textwrap.indent(text, " " * indent).lstrip()


def handler_code(method: str, path: str, recs: list[Recording], key: str, reason: str) -> str:
    """A replay handler returning the recorded responses keyed by what differed."""
    table: dict[str, list[tuple[Any, int]]] = {}
    for r in recs:
        k = {"none": "", "query": r.query, "body": _body_key(r.request_body),
             "request": f"{r.query} {_body_key(r.request_body)}"}[key]
        table.setdefault(k, []).append((r.response_body, r.status))
    expr = {"none": '""', "query": "request.url.query",
            "body": "_body_key(await request.body())",
            "request": 'request.url.query + " " + _body_key(await request.body())'}[key]
    is_async = key in ("body", "request")
    name = skeleton.function_name(method, path)
    ids = ", ".join(f"#{r.id}" for r in recs)
    lines = [
        f"# captured {method} {path} (recordings.yaml {ids}):",
        f"# {reason}.",
        "# Replays the recorded responses; replace with real behaviour in mock.state.",
        f'@mock.{method.lower()}("{path}")',
        f"{'async ' if is_async else ''}def {name}(request):",
        f'    return _replay("{method} {path}", {expr}, {{',
    ]
    for k, responses in table.items():
        lines.append(f"        {json.dumps(k)}: [")
        for body, status in responses:
            lines.append(f"            ({_literal(body, 13)}, {status}),")
        lines.append("        ],")
    lines.append("    })")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------ families

_VERSION = re.compile(r"^v\d+(?:\.\d+)*$")


def _segments(path: str) -> list[str]:
    return path.strip("/").split("/") if path.strip("/") else []


def _shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return "null" if value is None else type(value).__name__.replace("float", "int")


def _compatible(a: Any, b: Any) -> bool:
    """Same JSON shape: same keys, same kinds; null and empty lists match anything."""
    if a == "null" or b == "null":
        return True
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_compatible(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return not a or not b or _compatible(a[0], b[0])
    return a == b


def _describe_shape(shape: Any) -> str:
    if isinstance(shape, dict):
        return "object with " + (", ".join(sorted(shape)) or "no keys")
    if isinstance(shape, list):
        return "list"
    return str(shape)


def _echo_paths(body: Any, value: str) -> set[str]:
    return {p for p, v in _leaves(body).items() if v == value}


def _identifier(name: str) -> str:
    out = re.sub(r"\W+", "_", name).strip("_").lower() or "key"
    return "_" + out if out[0].isdigit() else out


def find_families(cands: list[tuple[str, str, Recording, bool]]) -> list[dict[str, Any]]:
    """Recorded paths that differ in exactly one segment (never the first, never a version
    like ``v1``), judged as one ``{param}`` route or declined with the reason.

    ``cands`` are ``(method, path, recording, served_by_stub)`` of calls that always got the
    same answer. Accepted: the 2xx responses all have the same JSON shape, and the segment is
    id-like, or echoed in every 2xx response, or there are at least three of them."""
    by_key: dict[tuple[Any, ...], list[tuple[str, str, Recording, bool]]] = {}
    for c in cands:
        segs = _segments(c[1])
        for i in range(1, len(segs)):
            if _VERSION.match(segs[i]):
                continue
            key = (c[0], len(segs), i, tuple(segs[:i] + ["*"] + segs[i + 1:]))
            by_key.setdefault(key, []).append(c)
    ranked = sorted(((k, m) for k, m in by_key.items() if len({x[1] for x in m}) >= 2),
                    key=lambda km: (-len(km[1]), -km[0][2]))
    taken: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for (method, _, i, pattern), members in ranked:
        members = [m for m in members if (m[0], m[1]) not in taken]
        if len(members) < 2:
            continue
        verdict = _judge(method, i, list(pattern), members)
        if verdict["accepted"]:
            taken.update((m[0], m[1]) for m in members)
        out.append(verdict)
    accepted_paths = {(f["method"], p) for f in out if f["accepted"] for p in f["paths"]}
    return [f for f in out if f["accepted"] or not all(
        (f["method"], p) in accepted_paths for p in f["paths"])]


def _judge(method: str, i: int, pattern: list[str], members: list[Any]) -> dict[str, Any]:
    values = [_segments(m[1])[i] for m in members]
    ok = [(v, m) for v, m in zip(values, members, strict=True) if 200 <= m[2].status < 300]
    errors = [(v, m) for v, m in zip(values, members, strict=True) if not 200 <= m[2].status < 300]
    idlike = bool(ok) and all(skeleton._ID_LIKE.match(v) for v, _ in ok)
    echo: set[str] | None = None
    for v, m in ok:
        found = _echo_paths(m[2].response_body, v)
        echo = found if echo is None else echo & found
    echo_path = min(echo, key=len) if echo else None
    if idlike:
        param = skeleton.guess_template("/" + "/".join(pattern[:i] + [ok[0][0]]))[1][-1]
    elif echo_path and _SIMPLE_KEY.match(echo_path.rsplit(".", 1)[-1]):
        param = _identifier(echo_path.rsplit(".", 1)[-1])
    else:
        prev = pattern[i - 1]
        param = _identifier(prev[:-1] if prev.endswith("s") and len(prev) > 1 else prev)
    template = "/" + "/".join(pattern[:i] + ["{" + param + "}"] + pattern[i + 1:])
    fallback = next((m for _, m in errors if m[2].status == 404), errors[0][1] if errors else None)
    family: dict[str, Any] = {
        "method": method, "template": template, "param": param,
        "paths": [m[1] for m in members], "values": values,
        "fallback": fallback[2].id if fallback else None,
        "fallback_status": fallback[2].status if fallback else None,
        "echo_path": echo_path,
        "members": members, "accepted": False, "evidence": [], "reason": None,
    }
    if len(ok) < 2:
        family["reason"] = (f"only {len(ok)} successful response(s) among {len(members)} paths; "
                            "record at least two")
        return family
    shapes = [_shape(m[2].response_body) for _, m in ok]
    for (v, _), shape in zip(ok[1:], shapes[1:], strict=True):
        if not _compatible(shapes[0], shape):
            family["reason"] = (f"the responses have different JSON shapes ({ok[0][0]}: "
                                f"{_describe_shape(shapes[0])}; {v}: {_describe_shape(shape)}), "
                                "so these are probably different endpoints")
            return family
    evidence = [f"{len(ok)} successful responses with the same JSON shape"]
    if idlike:
        evidence.append("the segment is id-like")
    if echo_path:
        evidence.append(f"the segment is echoed in the response at {echo_path}")
    if errors:
        evidence.append(f"{len(errors)} error response(s) for unknown values")
    if not (idlike or echo_path or len(ok) >= 3):
        family["reason"] = ("the segment is not id-like, not echoed in the responses, and only "
                            f"{len(ok)} successful paths were recorded; record a third, or write "
                            "the handler by hand")
        return family
    family["accepted"] = True
    family["evidence"] = evidence
    return family


def lookup_code(family: dict[str, Any]) -> str:
    """A handler answering the recorded responses by segment value; values listed in another
    recorded response get that list item when the family's ``coverage`` allows it (derived);
    other values get the recorded error response of the family, else a 501."""
    method, template, param = family["method"], family["template"], family["param"]
    recs = [m[2] for m in family["members"]]
    fallback = next((r for r in recs if r.id == family["fallback"]), None)
    coverage = family.get("coverage") or {}
    derived = coverage.get("derived") or {}
    ids = ", ".join(f"#{r.id}" for r in recs)
    other = (f"the recorded {fallback.status} (#{fallback.id})" if fallback
             else "a 501 (no error response was recorded)")
    review = f"# REVIEW: answers the recorded {param} values"
    if derived:
        review += (f"; {len(derived)} more from the {coverage['source']} list items (derived, "
                   "not recorded)")
    lines = [
        f"# captured {method} {template} (recordings.yaml {ids}), generalised because:",
        *[f"#   - {e}" for e in family["evidence"]],
        f"{review}; any other value gets {other}.",
        "# While mock.yaml has `proxy:`, values that were not recorded are forwarded instead.",
        f'@mock.{method.lower()}("{template}")',
        f"def {skeleton.function_name(method, template)}(request, {param}: str):",
        f'    return _lookup_recorded("{method} {template}", {param}, {{',
    ]
    for value, r in zip(family["values"], recs, strict=True):
        key = urllib.parse.unquote(value)
        lines.append(f"        {json.dumps(key)}: ({_literal(r.response_body, 9)}, {r.status}),")
    tail = (f"({_literal(fallback.response_body, 8)}, {fallback.status})" if fallback is not None
            else "None")
    if derived:
        lines.append(f"    }}, {tail}, derived={{")
        for value, (body, status, source) in derived.items():
            lines.append(f"        {json.dumps(value)}: ({_literal(body, 9)}, {status}, "
                         f"{json.dumps(source)}),")
        lines.append("    })")
    elif fallback is not None:
        lines.append(f"    }}, {tail})")
    else:
        lines.append("    })")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------ list coverage


def _list_items(body: Any, path: str = "$") -> list[tuple[str, str, dict[str, Any]]]:
    """``(list path, item path, item)`` for every object in every list of a JSON body, e.g.
    ``("$.items", "$.items[3]", {...})``."""
    out: list[tuple[str, str, dict[str, Any]]] = []
    if isinstance(body, dict):
        for k, v in body.items():
            step = f".{k}" if _SIMPLE_KEY.match(k) else f"[{json.dumps(k)}]"
            out += _list_items(v, path + step)
    elif isinstance(body, list):
        for i, v in enumerate(body):
            if isinstance(v, dict):
                out.append((path, f"{path}[{i}]", v))
            out += _list_items(v, f"{path}[{i}]")
    return out


def list_coverage(family: dict[str, Any], recs: list[Recording]) -> dict[str, Any] | None:
    """Which values of a ``{param}`` family other recorded GET responses list (``$.items[*].sku``
    in ``GET /v2/products`` for ``GET /v2/products/{sku}``), which of them were never looked
    up, and whether the lookup can answer those from the list items.

    A list field is the family's key when it holds a recorded value of the family (and has
    the name of the field that echoes the value in the detail, when there is one). The items
    stand in for the detail only when, for every value both listed and looked up, the recorded
    detail equals the list item restricted to the detail's fields: the detail has no field the
    list lacks and no value differs. That compares data, not just shapes, so a list that
    abbreviates or reformats the detail is never used."""
    members = family["members"]
    member_ids = {m[2].id for m in members}
    looked_up = {urllib.parse.unquote(v) for v in family["values"]}
    ok = {urllib.parse.unquote(v): m[2] for v, m in zip(family["values"], members, strict=True)
          if 200 <= m[2].status < 300}
    echo = family.get("echo_path")
    last = echo.rsplit(".", 1)[-1] if echo else ""
    want_key = last if _SIMPLE_KEY.match(last) else None
    groups: dict[tuple[str, str, str, str], dict[str, tuple[Recording, str, dict[str, Any]]]] = {}
    for r in recs:
        if r.id in member_ids or not 200 <= r.status < 300 or r.method != "GET":
            continue
        for list_path, item_path, item in _list_items(r.response_body):
            for k, v in item.items():
                if isinstance(v, dict | list) or v is None or not _SIMPLE_KEY.match(k):
                    continue
                if want_key and k != want_key:
                    continue
                groups.setdefault((r.method, r.path, list_path, k), {}).setdefault(
                    jsonpath.as_string(v), (r, item_path, item))
    best: tuple[tuple[int, int], tuple[str, str, str, str], dict[str, Any]] | None = None
    for key, items in groups.items():
        hits = len(set(items) & set(ok))
        if hits and (want_key or hits >= min(2, len(ok))) and (
                best is None or (hits, len(items)) > best[0]):
            best = ((hits, len(items)), key, items)
    if best is None:
        return None
    _, (method, path, list_path, k), items = best
    unlooked = [v for v in items if v not in looked_up]
    out: dict[str, Any] = {
        "source": f"{method} {path}", "field": f"{list_path}[*].{k}", "listed": len(items),
        "unlooked": unlooked, "recordings": sorted({items[v][0].id for v in items}),
        "derivable": False, "derive_reason": None, "derived": {},
    }
    compared = [(v, rec) for v, rec in ok.items() if v in items]
    if not compared:
        out["derive_reason"] = "no looked-up value is in the list to compare with"
        return out
    for value, rec in compared:
        detail, item = rec.response_body, items[value][2]
        if not isinstance(detail, dict):
            out["derive_reason"] = f"the {value} detail is not a JSON object"
            return out
        missing = [f for f in detail if f not in item]
        if missing:
            out["derive_reason"] = ("the detail has fields the list items lack: "
                                    + ", ".join(missing[:4]))
            return out
        differ = [f for f in detail if detail[f] != item[f]]
        if differ:
            out["derive_reason"] = (f"the {value} detail differs from its list item in "
                                    + ", ".join(differ[:4]))
            return out
    out["derivable"] = True
    fields = list(compared[0][1].response_body)
    for value in unlooked:
        rec, item_path, item = items[value]
        if all(f in item for f in fields):
            out["derived"][value] = ({f: item[f] for f in fields}, 200,
                                     f"{RECORDINGS_FILE} #{rec.id} {item_path}")
    return out


def coverage_note(offer: dict[str, Any], name: str) -> str | None:
    """What `capture` says about a family whose list shows values that were never looked up."""
    cov = offer.get("coverage")
    if not cov or not cov["unlooked"]:
        return None
    n = len(cov["unlooked"])
    shown = ", ".join(cov["unlooked"][:4]) + (f", +{n - 4} more" if n > 4 else "")
    key = cov["field"].rsplit(".", 1)[-1]
    head = (f"{offer['method']} {offer['template']}: {n} of {cov['listed']} {key} values in "
            f"{cov['source']} responses ({cov['field']}) were never looked up ({shown})")
    example = offer["template"].replace("{" + offer["param"] + "}", cov["unlooked"][0])
    record = (f"look them up through the proxy (`curl <mock run URL>/_/{name}{example}`), "
              "then capture again")
    if cov["derived"] and offer["applied"]:
        return (f"{head}. The lookup answers them from the list items (marked `derived` in "
                f"the call records; REVIEW), or {record}.")
    fallback = (f"the recorded {offer['fallback_status']} (#{offer['fallback']})"
                if offer.get("fallback") else "a 501")
    if cov["derivable"]:
        return (f"{head}; a lookup of the recorded values alone would answer them with "
                f"{fallback}. Either {record}, or rerun with --generalise: the list items "
                "carry the detail's fields and values, so the lookup answers them from the "
                "list items.")
    return (f"{head}; the lookup answers them with {fallback}, so the mock is a tape. Either "
            f"{record}, or model the collection in mock.py (the list items cannot stand in "
            f"for the detail: {cov['derive_reason']}).")


def _answered_locally(mine: list[dict[str, Any]], recs: list[Recording]) -> list[dict[str, Any]]:
    """Calls a mock.py handler answered while the mock had `proxy:`: not forwarded, so not
    recorded (a handler that does not know a value can return `mock.unhandled()`)."""
    recorded = {(r.method, r.path, r.query) for r in recs}
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for c in mine:
        req = c["request"]
        key = (req["method"], req["path"], req.get("query") or "")
        if c.get("matched_by") == "handler" and key not in recorded:
            out.setdefault(key, {"method": key[0], "path": key[1], "query": key[2],
                                 "route": c.get("route"), "status": c["response"]["status"],
                                 "derived": bool(c.get("derived"))})
    return list(out.values())


def _coverage_json(cov: dict[str, Any] | None) -> dict[str, Any] | None:
    if cov is None:
        return None
    return {k: v for k, v in cov.items() if k != "derived"} | {"derived": list(cov["derived"])}


def _note(paths: list[str]) -> str:
    shown = ", ".join(paths[:3]) + (f" (+{len(paths) - 3} more)" if len(paths) > 3 else "")
    return f"observed: {shown}"


def _served(loaded: LoadedMock, rec: Recording) -> str | None:
    if loaded.handler_route(rec.method, rec.path) is not None:
        return "handler"
    if loaded.stub_for(rec.method, rec.path, rec.request_headers, rec.request_body):
        return "stub"
    return None


def calls_from_state(path: Path, name: str, *, unmatched: bool = False) -> list[dict[str, Any]]:
    """Call records of mock ``name`` from journal files, which outlive host restarts and resets.

    ``path`` is a ``.jsonl`` journal, or a directory: ``mock run``'s ``--state-dir`` (its
    ``journal.jsonl`` and ``state/``) or a projected state directory (an environment's
    ``share/state``: ``events.jsonl`` and ``history/epoch-*/events.jsonl``). Records found in
    several files are read once; large bodies stored under ``bodies/`` are resolved. With
    ``unmatched``, only unmatched calls (``mocks.unmatched`` events, with their suggestion)."""
    if not path.exists():
        raise MockSpecError(f"--from-state {path} does not exist; pass `mock run`'s --state-dir "
                            "(default .mockyard/mocks-local) or an environment's share/state")
    if path.is_file():
        files = [path]
    else:
        files = []
        for base in (path, path / "state"):
            files.append(base / "journal.jsonl")
            files += sorted(base.glob("history/epoch-*/events.jsonl"),
                            key=lambda f: int(f.parent.name.rsplit("-", 1)[-1]))
            files.append(base / "events.jsonl")
        files = [f for f in dict.fromkeys(files) if f.is_file()]
    if not files:
        raise MockSpecError(f"no journal.jsonl or events.jsonl under {path}; pass `mock run`'s "
                            "--state-dir or an environment's share/state")
    out, seen = [], set()
    kind = "mocks.unmatched" if unmatched else "mocks.call"
    for file in files:
        for line in file.read_text(errors="replace").splitlines():
            if f'"{kind}"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            record = call_record(event, name, unmatched=unmatched)
            if record is None:
                continue
            record = _resolve_bodies(record, file.parent)
            key = json.dumps(record, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                out.append(record)
    out.sort(key=lambda r: str(r.get("at") or ""))  # stable: same-second calls keep file order
    return out


def call_record(event: dict[str, Any], name: str, *,
                unmatched: bool = False) -> dict[str, Any] | None:
    """Mock ``name``'s call record in one journal event (its ``mocks.call`` events, or with
    ``unmatched`` its ``mocks.unmatched`` ones), else None. Also used by `mockyard calls
    --since`, which reads the events from control."""
    kind = "mocks.unmatched" if unmatched else "mocks.call"
    prefix = f"mocks/{name}/{'unmatched' if unmatched else 'calls'}/"
    record = event.get("state")
    if event.get("kind") != kind or not isinstance(record, dict) or not str(
            event.get("entity", "")).startswith(prefix):
        return None
    return record


def _resolve_bodies(value: Any, base: Path) -> Any:
    if isinstance(value, dict):
        ref = value.get("body_ref")
        if isinstance(ref, str) and set(value) <= {"body_ref", "bytes"}:
            target = base / ref
            if target.is_file():
                text = target.read_text(errors="replace")
                try:
                    return json.loads(text)
                except ValueError:
                    return text
        return {k: _resolve_bodies(v, base) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_bodies(v, base) for v in value]
    return value


def capture(
    folder: Path,
    calls: list[dict[str, Any]],
    *,
    write: bool = False,
    drop_proxy: bool = False,
    generalise: bool = False,
) -> dict[str, Any]:
    loaded = load_mock(folder)
    try:
        return _capture(loaded, calls, write=write, drop_proxy=drop_proxy, generalise=generalise)
    finally:
        loaded.unload()


def _capture(
    loaded: LoadedMock,
    calls: list[dict[str, Any]],
    *,
    write: bool,
    drop_proxy: bool,
    generalise: bool,
) -> dict[str, Any]:
    folder, name, config = loaded.folder, loaded.name, loaded.config
    mine = [c for c in calls if c.get("mock") == name and c.get("matched_by") != "expectation"]
    proxied = [c for c in mine if c.get("matched_by") == "proxy" and not c.get("error")]
    recordings = load_recordings(folder) or Recordings()
    added = recordings.merge([Recording.from_call(c) for c in proxied])
    recs = recordings.items
    if not mine and not recs:
        return {
            "ok": False, "mock": name,
            "error": f"no calls recorded for {name!r} and no {RECORDINGS_FILE}; if the host "
                     f"was restarted or reset, read its journal: `mockyard mock capture {name} "
                     "--from-state .mockyard/mocks-local` (`mock run`'s --state-dir, or an "
                     "environment's share/state); otherwise serve it (`mockyard mock run`), "
                     "point the application at it and drive its flows first",
        }

    # ---- stubs and handlers from recordings the mock does not serve yet
    groups: dict[tuple[str, str], list[Recording]] = {}
    stub_served: dict[tuple[str, str], list[Recording]] = {}
    already: dict[str, str] = {}
    for r in recs:
        how = _served(loaded, r)
        if how:
            already[f"{r.method} {r.path}"] = how
            if how == "stub":  # still evidence for a {param} family
                stub_served.setdefault((r.method, r.path), []).append(r)
            continue
        groups.setdefault((r.method, r.path), []).append(r)

    exact: list[tuple[str, str, Recording, list[Recording]]] = []
    stubs: list[dict[str, Any]] = []
    stub_items: list[tuple[list[str], dict[str, Any]]] = []
    handlers: list[dict[str, Any]] = []
    on_redacted: list[str] = []  # generated matches keyed on a value redaction replaced

    def add_stub(entry: dict[str, Any], recs_: list[Recording], kind: str, review: bool,
                 comment: str) -> None:
        stubs.append({"method": entry["method"], "path": entry["path"],
                      "status": entry["response"]["status"], "kind": kind, "review": review,
                      "recordings": [r.id for r in recs_], "note": comment})
        first = recs_[0]
        where = f"recordings.yaml {', '.join(f'#{r.id}' for r in recs_)}"
        src = f" from {first.base_url}" if first.base_url else ""
        stub_items.append(([f"captured: {where} ({first.at[:10]}{src})"]
                           + ([f"REVIEW: {comment}"] if review else []), entry))

    for (method, path), rs in groups.items():
        responses = {r.response_key() for r in rs}
        if len(responses) == 1:
            exact.append((method, path, rs[0], rs))
            continue
        queries = {r.query for r in rs}
        bodies = {_body_key(r.request_body) for r in rs}
        jp = None
        if len(queries) == 1 and len(bodies) > 1 and _function_of(
                rs, lambda r: _body_key(r.request_body)):
            jp = _discriminating_path(rs)
        if jp is not None:
            by_value: dict[str, Recording] = {}
            for r in rs:
                by_value.setdefault(_leaves(r.request_body)[jp], r)
            for value, r in by_value.items():
                if REDACTED in value:
                    on_redacted.append(f"stubs.yaml {method} {path} (json_paths {jp})")
                entry = {"method": method, "path": path, "json_paths": {jp: value},
                         "response": stub_response(r)}
                add_stub(entry, [x for x in rs if _leaves(x.request_body)[jp] == value],
                         "json_paths", True,
                         f"the response depends on the request body; matched on {jp}")
            continue
        key = ("request" if len(queries) > 1 and len(bodies) > 1 else
               "query" if len(queries) > 1 else "body" if len(bodies) > 1 else "none")
        stateful = not _function_of(rs, Recording.request_key)
        reason = {
            "none": "the same request got different responses (state changed between calls)",
            "query": "the response depends on the query string (stubs ignore it)",
            "body": "the response depends on the request body and no single JSON field "
                    "decides it",
            "request": "the response depends on the query string and the request body",
        }[key]
        if stateful and key != "none":
            reason += "; the same request also got different responses (state changed)"
        if any(REDACTED in r.query for r in rs if key in ("query", "request")) or any(
                REDACTED in _body_key(r.request_body) for r in rs if key in ("body", "request")):
            on_redacted.append(f"mock.py handler {method} {path} (keyed on the {key})")
        handlers.append({"method": method, "path": path, "reason": reason, "key": key,
                         "recordings": [r.id for r in rs],
                         "code": handler_code(method, path, rs, key, reason)})

    # ---- {param} families: paths that differ in one segment
    cands = [(m, p, r, False) for m, p, r, _ in exact]
    cands += [(m, p, rs[0], True) for (m, p), rs in stub_served.items()
              if len({r.response_key() for r in rs}) == 1]
    families = find_families(cands)
    offers, declined, in_family = [], [], set()
    for fam in families:
        if not fam["accepted"]:
            declined.append({k: fam[k] for k in ("method", "template", "paths", "reason")})
            continue
        in_family.update((fam["method"], p) for p in fam["paths"])
        shadowed = [m[1] for m in fam["members"] if m[3]]
        coverage = list_coverage(fam, recs)
        if coverage is not None and not generalise:
            coverage["derived"] = {}
        fam["coverage"] = coverage
        offers.append({k: fam[k] for k in ("method", "template", "param", "paths", "evidence",
                                           "fallback", "fallback_status")}
                      | {"applied": generalise, "shadowed_stubs": shadowed if generalise else [],
                         "coverage": _coverage_json(coverage)})
        if generalise:
            recs_ = [m[2] for m in fam["members"]]
            handlers.append({"method": fam["method"], "path": fam["template"],
                             "reason": "generalised: " + "; ".join(fam["evidence"]),
                             "key": "path", "recordings": [r.id for r in recs_],
                             "code": lookup_code(fam)})
    for m, p, r, rs in exact:
        if generalise and (m, p) in in_family:
            continue
        add_stub({"method": m, "path": p, "response": stub_response(r)}, rs, "exact", False, "")

    # ---- client_calls from everything observed
    family_template = {(f["method"], p): f["template"] for f in families if f["accepted"]
                       for p in f["paths"]}

    def template_of(method: str, path: str, route: str | None = None) -> str:
        if (method, path) in family_template:
            return family_template[(method, path)]
        if route and "{" in route:
            return sanitize_template(route)
        return skeleton.guess_template(path)[0]

    observed: dict[tuple[str, str], list[str]] = {}
    for c in mine:
        req = c["request"]
        route = c.get("route") if c.get("matched_by") in ("handler", "stub", "spec") else None
        observed.setdefault((req["method"], template_of(req["method"], req["path"], route)),
                            []).append(req["path"])
    for r in recs:
        observed.setdefault((r.method, template_of(r.method, r.path)), []).append(r.path)
    calls_out = []
    for (method, template), paths in observed.items():
        paths = list(dict.fromkeys(paths))
        if any(cc.method == method and (path_matches(cc.path, paths[0])
                                        or cc.path == template) for cc in config.client_calls):
            continue
        calls_out.append({"method": method, "path": template, "source": RECORDED_SOURCE,
                          "note": _note(paths)})

    success_notes = _success_notes(loaded, recs, template_of)

    order = sorted(range(len(stubs)), key=lambda i: min(stubs[i]["recordings"]))
    stubs = [stubs[i] for i in order]
    stub_items = [stub_items[i] for i in order]
    handlers.sort(key=lambda h: min(h["recordings"]))
    stubs_yaml = "".join(
        "".join(f"# {c}\n" for c in comments)
        + yaml.safe_dump([entry], sort_keys=False, default_flow_style=False, allow_unicode=True,
                         width=100)
        for comments, entry in stub_items
    )
    result: dict[str, Any] = {
        "ok": True,
        "mock": name,
        "folder": str(folder),
        "calls_seen": len(mine),
        "proxied": len(proxied),
        "recordings": {"file": str(folder / RECORDINGS_FILE), "new": len(added),
                       "total": len(recs)},
        "already_served": [f"{k} ({v})" for k, v in already.items()],
        "stubs": stubs,
        "stubs_yaml": stubs_yaml,
        "handlers": handlers,
        "generalise": offers,
        "generalise_declined": declined,
        "client_calls": calls_out,
        "auth_failures": [{"id": r.id, "method": r.method, "path": r.path, "status": r.status}
                          for r in recs if r.status in (401, 403)],
        "proxy": config.proxy,
        "coverage_notes": [n for o in offers if (n := coverage_note(o, name))],
        "success_notes": success_notes,
        "scan_suggested": all(c.recorded or c.lever for c in config.client_calls),
        "answered_locally": _answered_locally(mine, recs) if config.proxy else [],
        "keyed_on_redacted": on_redacted,
    }
    if write:
        result["write"] = _write(folder, name, recordings, stub_items, handlers, calls_out,
                                 drop_proxy=drop_proxy and bool(config.proxy))
    result["next"] = _next_steps(result, write=write, drop_proxy=drop_proxy)
    return result


def _write(
    folder: Path,
    name: str,
    recordings: Recordings,
    stub_items: list[tuple[list[str], dict[str, Any]]],
    handlers: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    *,
    drop_proxy: bool,
) -> dict[str, Any]:
    from mockyard.mocks.scan import add_client_calls

    out: dict[str, Any] = {"files": [], "handlers_written": True, "comments_kept": True}
    if recordings.items:
        (folder / RECORDINGS_FILE).write_text(recordings.dump(name))
        out["files"].append(RECORDINGS_FILE)
    if stub_items:
        path = folder / "stubs.yaml"
        text = path.read_text() if path.is_file() else STUBS_HEADER
        new_text = append_list_items(text, "stubs", stub_items)
        if new_text is None:
            raw = yaml.safe_load(text) or {}
            raw["stubs"] = list(raw.get("stubs") or []) + [e for _, e in stub_items]
            new_text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
            out["comments_kept"] = False
        path.write_text(new_text)
        out["files"].append("stubs.yaml")
    if handlers:
        mock_py = folder / "mock.py"
        code = "\n\n".join(h["code"] for h in handlers)
        if not mock_py.is_file():
            mock_py.write_text(MOCK_PY.format(name=name, marker=GENERATED_MARKER,
                                              lookup=LOOKUP_HELPER) + "\n" + code)
            out["files"].append("mock.py")
        elif GENERATED_MARKER in mock_py.read_text():
            text = _upgrade_helpers(mock_py.read_text())
            if "def _lookup_recorded(" not in text:
                text = text.replace(GENERATED_MARKER, LOOKUP_HELPER + "\n" + GENERATED_MARKER)
            mock_py.write_text(text.rstrip("\n") + "\n\n\n" + code)
            out["files"].append("mock.py")
        else:
            out["handlers_written"] = False
        if out["handlers_written"]:
            from mockyard.mocks.generated import GENERATED_FILE, record_generated

            record_generated(folder, name, [f"{h['method']} {h['path']}" for h in handlers])
            out["files"].append(GENERATED_FILE)
    if calls:
        merged = add_client_calls(folder, calls)
        out["comments_kept"] &= merged["comments_kept"]
        if merged["added"]:
            out["files"].append("mock.yaml")
    if drop_proxy:
        path = folder / "mock.yaml"
        path.write_text(remove_top_key(path.read_text(), "proxy"))
        if "mock.yaml" not in out["files"]:
            out["files"].append("mock.yaml")
        out["proxy_removed"] = True
    try:
        MockConfig.load(folder)
        load_mock(folder).unload()
    except MockSpecError as exc:
        out["load_error"] = str(exc)
    return out


def auth_note(a: dict[str, Any]) -> str:
    """The note for a recorded 401/403: capture cannot tell a probe from the application."""
    return (f"recording #{a['id']} ({a['method']} {a['path']}) is an authentication failure "
            f"({a['status']}): if it was a probe (your own call without credentials) rather "
            f"than the application's, delete recording #{a['id']} from {RECORDINGS_FILE} and "
            "the stub made from it")


def _success_notes(loaded: LoadedMock, recs: list[Recording],
                   template_of: Callable[[str, str], str]) -> list[str]:
    """Calls with recordings that are all errors: the mock will not know a success."""
    groups: dict[tuple[str, str], list[Recording]] = {}
    for r in recs:
        groups.setdefault((r.method, template_of(r.method, r.path)), []).append(r)
    templates = {t for _, t in groups} | {c.path for c in loaded.config.client_calls}
    out = []
    for (method, template), rs in groups.items():
        if any(200 <= r.status < 300 for r in rs):
            continue
        if any(s.pattern.method in (method, None) and path_matches(s.pattern.path, rs[0].path)
               and 200 <= s.response.status < 300 for s in loaded.stubs):
            continue
        statuses = ", ".join(str(x) for x in sorted({r.status for r in rs}))
        gets = (f"every request gets the recorded {rs[0].status}"
                if len({r.response_key() for r in rs}) == 1 else "a valid request gets a 501")
        detail = next((t for t in sorted(templates) if t.rstrip("/").rpartition("/")[0]
                       == template.rstrip("/") and t.rstrip("/").endswith("}")), None)
        model = f"model it from the {detail} detail shape" if detail else (
            "model it from the service's documentation or source")
        out.append(f"{method} {template}: only error responses were recorded ({statuses}); "
                   f"{gets}. Record one success through the proxy (a clearly labelled test "
                   f"record; say so in your report), or {model} and the recorded errors")
    return out


def _next_steps(result: dict[str, Any], *, write: bool, drop_proxy: bool) -> list[str]:
    name = result["mock"]
    steps = [auth_note(a) for a in result["auth_failures"]]
    steps += result["coverage_notes"]
    steps += result["success_notes"]
    if result["keyed_on_redacted"]:
        steps.append("matches keyed on a redacted value (`<redacted>`): "
                     + ", ".join(result["keyed_on_redacted"]) + ". A real request never "
                     "carries `<redacted>`, so they never match it (the replay in `mock check` "
                     "sends the placeholder and passes): key them on another field, or replace "
                     "`<redacted>` with the fake value your tests send, here and in "
                     f"{RECORDINGS_FILE}")
    local = result["answered_locally"]
    if local:
        shown = ", ".join(f"{c['method']} {c['path']}" + (f"?{c['query']}" if c["query"] else "")
                          for c in local[:3]) + (f" (+{len(local) - 3} more)"
                                                 if len(local) > 3 else "")
        steps.append(f"{len(local)} call(s) were answered by mock.py handlers, not forwarded, "
                     f"so they were not recorded: {shown}. To record them, make the handler "
                     "return `mock.unhandled()` for what it does not know (generated handlers "
                     "do), or drive those flows before writing the handler")
    if not write:
        if result["stubs"] or result["handlers"] or result["client_calls"] or result[
                "recordings"]["new"]:
            steps.append(f"review the proposal, then `mockyard mock capture {name} --write`")
        return steps
    w = result["write"]
    if w.get("load_error"):
        steps.append(f"fix the mock: {w['load_error']}")
    if not w["handlers_written"]:
        steps.append("paste the handlers above into mock.py (it was not generated by capture, "
                     "so it was left untouched)")
    if any(s["review"] for s in result["stubs"]):
        steps.append("review the stubs.yaml entries marked REVIEW")
    if result["handlers"] and w["handlers_written"]:
        steps.append("make the handlers marked REVIEW in mock.py a mock, not a tape: model the "
                     "collection (e.g. one product table for the list and the lookup), or record "
                     "every value the application can ask for; `mockyard mock check --strict` "
                     "warns (capture_review_left) until they are changed or accepted "
                     f"(`mockyard mock accept {name}`)")
    if result["generalise"] and not any(o["applied"] for o in result["generalise"]):
        steps.append("recorded paths differ only in one segment ("
                     + ", ".join(o["template"] for o in result["generalise"])
                     + "): rerun with --generalise to answer them with a lookup handler; "
                     "until then a value that was not recorded gets a 501")
    shadowed = [p for o in result["generalise"] for p in o.get("shadowed_stubs", [])]
    if shadowed:
        steps.append("remove the stubs.yaml entries now shadowed by the lookup handler(s): "
                     + ", ".join(shadowed))
    if result["scan_suggested"]:
        steps.append("calls the application's flows never made are not in the recordings: "
                     f"`mockyard mock scan . --name {name}` (from the application's root) lists "
                     "its call sites; add the ones the mock lacks to client_calls and model them")
    if result["recordings"]["total"]:
        steps.append(f"replace secrets and personal data in {RECORDINGS_FILE} and stubs.yaml "
                     "(only credential headers and query parameters are always redacted; "
                     "bodies read from a running host are not, bodies read with --from-state "
                     "only under credential-like keys)")
        steps.append(f"`mockyard mock check {name}` replays the recordings against the mock")
    else:
        steps.append(f"`mockyard mock check {name}`")
    if result["proxy"] and not drop_proxy:
        steps.append(f"once every flow is captured, delete `proxy:` from mock.yaml (or rerun "
                     f"with --drop-proxy): until then unmatched calls still reach "
                     f"{result['proxy']}")
    return steps
