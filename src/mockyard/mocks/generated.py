"""``generated.yaml``: the handlers ``mockyard mock capture`` generated into ``mock.py``.

Each entry holds the route and a digest of the handler as generated: the function (decorator
included) and the module-level helpers it calls (``_lookup``, ``_replay``), compared as
``ast.unparse`` text, so comments and formatting do not count and any change to code or data
does.

A handler stays *generated* (a tape) while it still has its generated digest, or while it still
answers through the generated replay helpers (``_replay``, ``_lookup_recorded``: the recorded
tables), directly or through a module-level function it calls, whatever else changed in it: a
header check added in front of ``return _replay(...)`` does not make it a model.
``mockyard mock check`` reports ``capture_review_left`` for every generated handler that is not
accepted; ``mockyard mock accept <name> [ROUTE ...]`` accepts one on purpose, as it is (an
accepted handler edited later, still replaying, is reported again until re-accepted).
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks.spec import MockSpecError

GENERATED_FILE = "generated.yaml"
REPLAY_HELPERS = ("_replay", "_lookup_recorded")
"""The module-level helpers `capture` writes into mock.py; they answer from recorded tables."""
HEADER = """\
# Handlers `mockyard mock capture` generated into mock.py, with a digest of each as generated
# (the function and the helpers it calls; comments and layout do not count).
# `mockyard mock check --strict` warns (capture_review_left) while a handler is unchanged or
# still answers through _replay/_lookup_recorded: replace the recorded tables with the
# service's behaviour, or accept a handler as it is with
# `mockyard mock accept {name} "<METHOD> <path>"` (sets accepted: true).
"""


def _route_of(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    routes = []
    for dec in fn.decorator_list:
        if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and dec.func.attr in ("get", "post", "put", "patch", "delete")
                and dec.args and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)):
            routes.append(f"{dec.func.attr.upper()} {dec.args[0].value}")
    return routes


def handler_digests(source: str) -> dict[str, str]:
    """``{"GET /path": sha256}`` for every ``@mock.<method>("<path>")`` handler in ``source``
    (empty when it does not parse)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    functions = {n.name: n for n in tree.body
                 if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    out: dict[str, str] = {}
    for fn in functions.values():
        routes = _route_of(fn)
        if not routes:
            continue
        called = sorted({n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call)
                         and isinstance(n.func, ast.Name) and n.func.id in functions
                         and not _route_of(functions[n.func.id])})
        text = ast.unparse(fn) + "".join("\n" + ast.unparse(functions[c]) for c in called)
        digest = hashlib.sha256(text.encode()).hexdigest()
        for route in routes:
            out[route] = digest
    return out


def replaying_routes(source: str) -> set[str]:
    """Routes whose handler still answers through :data:`REPLAY_HELPERS`: it calls one, or
    calls (at any depth) a module-level function that does."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    functions = {n.name: n for n in tree.body
                 if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}

    def calls(fn: ast.AST) -> set[str]:
        return {n.func.id for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}

    def replays(name: str, seen: set[str]) -> bool:
        if name in seen:
            return False
        seen.add(name)
        called = calls(functions[name])
        return bool(called & set(REPLAY_HELPERS)) or any(
            replays(c, seen) for c in called
            if c in functions and c not in REPLAY_HELPERS and not _route_of(functions[c]))

    out: set[str] = set()
    for name, fn in functions.items():
        routes = _route_of(fn)
        if routes and name not in REPLAY_HELPERS and replays(name, set()):
            out.update(routes)
    return out


def load_generated(folder: Path) -> list[dict[str, Any]]:
    path = folder / GENERATED_FILE
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise MockSpecError(f"{path}: not valid YAML: {exc}") from exc
    items = raw.get("handlers") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not all(
            isinstance(i, dict) and isinstance(i.get("route"), str) for i in items):
        raise MockSpecError(f"{path}: expected `handlers:` entries with route and sha256 "
                            "(written by `mockyard mock capture`)")
    return items


def save_generated(folder: Path, name: str, items: list[dict[str, Any]]) -> None:
    body = yaml.safe_dump({"handlers": items}, sort_keys=False, default_flow_style=False)
    (folder / GENERATED_FILE).write_text(HEADER.format(name=name) + body)


def record_generated(folder: Path, name: str, routes: list[str]) -> None:
    """Note the current digest of ``routes`` in mock.py as generated (not accepted)."""
    digests = handler_digests((folder / "mock.py").read_text())
    items = [i for i in load_generated(folder) if i["route"] not in routes]
    items += [{"route": r, "sha256": digests[r], "accepted": False} for r in routes
              if r in digests]
    save_generated(folder, name, items)


def generated_handlers(folder: Path) -> tuple[list[str], list[str], list[str]]:
    """``(unreviewed, accepted, edited)`` over the routes `generated.yaml` lists whose handler
    is still generated (unchanged digest, or still answering through the replay helpers):
    ``accepted`` were accepted as they are now; ``unreviewed`` were not (or were changed since);
    ``edited`` is the subset of ``unreviewed`` changed since capture wrote them."""
    items = load_generated(folder)
    source = folder / "mock.py"
    if not items or not source.is_file():
        return [], [], []
    text = source.read_text()
    digests = handler_digests(text)
    replaying = replaying_routes(text)
    unreviewed, accepted, edited = [], [], []
    for item in items:
        route = item["route"]
        if route not in digests:
            continue  # the handler is gone (deleted or moved to another route)
        same = digests[route] == item.get("sha256")
        if not (same or route in replaying):
            continue  # rewritten: no longer answers from the recorded tables
        if same and item.get("accepted"):
            accepted.append(route)
        else:
            unreviewed.append(route)
            if not same:
                edited.append(route)
    return unreviewed, accepted, edited


def unchanged_generated(folder: Path) -> tuple[list[str], list[str]]:
    """``(unreviewed, accepted)`` of :func:`generated_handlers`."""
    unreviewed, accepted, _ = generated_handlers(folder)
    return unreviewed, accepted


def accept(folder: Path, name: str, routes: list[str]) -> dict[str, Any]:
    """Accept generated handlers as they are (all unreviewed ones when ``routes`` is empty)."""
    items = load_generated(folder)
    unreviewed, _ = unchanged_generated(folder)
    known = {i["route"] for i in items}
    unknown = [r for r in routes if r not in known]
    if unknown:
        raise MockSpecError(
            f"{name}: no generated handler {', '.join(unknown)} in {GENERATED_FILE}; "
            f"generated: {', '.join(sorted(known)) or 'none'} (routes are \"METHOD /path\")")
    wanted = set(routes) if routes else set(unreviewed)
    digests = handler_digests((folder / "mock.py").read_text())
    accepted = []
    for item in items:
        if item["route"] in wanted and item["route"] in digests:
            item["sha256"], item["accepted"] = digests[item["route"]], True
            accepted.append(item["route"])
    if items:
        save_generated(folder, name, items)
    return {"mock": name, "accepted": accepted, "file": str(folder / GENERATED_FILE)}
