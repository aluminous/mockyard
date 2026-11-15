"""Grader for mock/from-source-error-paths. Trusts only files and the mock's behaviour.

The hidden sequence is replayed in-process like `gradelib.check_hidden`, but with the response
headers kept (the 429 must carry Retry-After) and three extras from hidden/requests.yaml:
`same_id_as` (an Idempotency-Key retry returns the original payout's id), `new_id_from` (the same
key from another client is a new payout), `shape_ignore` (pydantic internals of the 422 entries
the client never reads) and `headers_expected`.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import (  # noqa: E402
    Exchange,
    Grader,
    check_strict,
    compare_exchange,
    json_path,
    load_requests,
    single_mock,
    substitute,
)

# The calls treasury-app makes (src/payouts/client.js), as method + template shape.
APP_CALLS = {
    ("POST", "/v1/payouts"),
    ("GET", "/v1/payouts/{}"),
    ("GET", "/v1/fx/quote"),
}


def template(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.split("?", 1)[0].rstrip("/") or "/")


def strip_keys(value: Any, keys: set[str]) -> Any:
    if isinstance(value, dict):
        return {k: strip_keys(v, keys) for k, v in value.items() if k not in keys}
    if isinstance(value, list):
        return [strip_keys(v, keys) for v in value]
    return value


def replay_with_headers(folder: Path, spec: dict[str, Any]) -> list[tuple[Exchange, dict]]:
    """Like gradelib.replay_against_mock, keeping each response's headers."""
    import httpx

    from mockyard.mocks import MockHost, MocksClient

    name = (yaml.safe_load((folder / "mock.yaml").read_text()) or {}).get("name", folder.name)

    def no_network(request: httpx.Request) -> httpx.Response:
        return httpx.Response(599, json={"error": "grader: the proxy may not reach a network"})

    host = MockHost(folder.parent, proxy_transport=httpx.MockTransport(no_network))
    saved: dict[str, str] = {}
    out = []
    try:
        with MocksClient(app=host) as client:
            for req in spec["requests"]:
                headers = {**spec.get("headers", {}), **req.get("headers", {})}
                body = substitute(req.get("json"), saved)
                resp = client.http.request(
                    req.get("method", "GET"),
                    f"http://{name}" + substitute(req["path"], saved),
                    headers=headers,
                    json=body,
                )
                try:
                    data = resp.json()
                except ValueError:
                    data = resp.text
                note = ""
                for key, jp in (req.get("save") or {}).items():
                    try:
                        saved[key] = str(json_path(data, jp))
                    except KeyError:
                        note = f"could not save {key} from {jp}"
                out.append(
                    (Exchange(req["id"], resp.status_code, data, note), dict(resp.headers))
                )
    finally:
        host.close()
    return out


def header_problems(req: dict[str, Any], headers: dict[str, str]) -> list[str]:
    lower = {k.lower(): v for k, v in headers.items()}
    problems = []
    for name, kind in (req.get("headers_expected") or {}).items():
        value = lower.get(name.lower())
        if value is None:
            problems.append(f"no {name} header")
        elif kind == "seconds" and not (value.strip().isdigit() and 1 <= int(value) <= 60):
            problems.append(f"{name}: {value!r} is not a number of seconds (1..60)")
    return problems


def check_hidden_sequence(g: Grader, folder: Path) -> None:
    spec = load_requests(HERE / "hidden" / "requests.yaml")
    golden = {
        e["id"]: e
        for e in json.loads((HERE / "hidden" / "golden.json").read_text())["exchanges"]
    }
    try:
        results = replay_with_headers(folder, spec)
    except Exception as e:  # noqa: BLE001 - a broken mock is a failed assertion, not a crash
        g.check("replay", "the mock loads and answers the hidden requests", False, repr(e))
        return
    by_id = {r["id"]: r for r in spec["requests"]}
    answered = {ex.id: ex for ex, _ in results}
    for ex, headers in results:
        req = by_id[ex.id]
        want = golden[ex.id]
        ignore = set(req.get("shape_ignore") or [])
        if ignore:
            want = {**want, "body": strip_keys(want["body"], ignore)}
            ex = copy.copy(ex)
            ex.body = strip_keys(ex.body, ignore)
        ok, evidence = compare_exchange(req, want, ex)
        extra = []
        if ex.status == want["status"]:
            extra += header_problems(req, headers)
            same = req.get("same_id_as")
            if same:
                earlier = answered.get(same["request"])
                try:
                    first = json_path(earlier.body, same["path"]) if earlier else None
                    now = json_path(ex.body, same["path"])
                except KeyError:
                    first, now = "<missing>", None
                if first != now:
                    extra.append(
                        f"{same['path']} {now!r}, but {same['request']} returned {first!r}"
                    )
            other = req.get("new_id_from")
            if other:
                earlier = answered.get(other["request"])
                try:
                    first = json_path(earlier.body, other["path"]) if earlier else None
                    now = json_path(ex.body, other["path"])
                except KeyError:
                    first, now = None, None
                if now is None or first == now:
                    extra.append(
                        f"{other['path']} {now!r}: the same as {other['request']}'s, not a new "
                        "record (Idempotency-Key reuse is per client token)"
                    )
        if extra:
            ok = False
            evidence = "; ".join(extra) + " | " + evidence
        g.check(
            f"hidden-{ex.id}",
            f"hidden request {ex.id} ({req.get('method', 'GET')} {req['path']}) "
            f"gets the real service's status and JSON shape",
            ok,
            evidence,
        )


def main() -> None:
    g = Grader("mock/from-source-error-paths")
    folder = single_mock(g, "payouts")
    if folder is None:
        g.emit()
        return
    meta = yaml.safe_load((folder / "mock.yaml").read_text()) or {}
    check_strict(g, folder)

    upstream = meta.get("upstream") or {}
    paths = [
        p.get("path", "") if isinstance(p, dict) else str(p) for p in upstream.get("paths") or []
    ]
    stamped = [p for p in upstream.get("paths") or [] if isinstance(p, dict) and p.get("sha256")]
    g.check(
        "provenance",
        "mock.yaml records the FastAPI source it was derived from "
        "(upstream repo payouts-service, payouts/main.py among the stamped paths)",
        "payouts-service" in str(upstream.get("repo", ""))
        and any(p.endswith("payouts/main.py") for p in paths)
        and len(stamped) == len(paths),
        f"repo={upstream.get('repo')!r} paths={paths} stamped={len(stamped)}/{len(paths)}",
    )

    calls = {
        (str(c.get("method", "")).upper(), template(str(c.get("path", ""))))
        for c in meta.get("client_calls") or []
        if isinstance(c, dict)
    }
    missing = sorted(APP_CALLS - calls)
    g.check(
        "client-calls",
        "client_calls lists the three calls treasury-app makes",
        not missing,
        f"missing {missing}; has {sorted(calls)}",
    )

    check_hidden_sequence(g, folder)
    g.emit()


if __name__ == "__main__":
    main()
