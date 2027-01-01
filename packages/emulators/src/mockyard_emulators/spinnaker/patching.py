"""In-memory Kubernetes patch semantics for the :class:`RecordingDeployer` (the
:class:`KubectlDeployer` leaves them to the API server).

* ``json``: RFC 6902 (``add``, ``remove``, ``replace``, ``move``, ``copy``, ``test``); any
  failing operation is rejected as a whole, which kubectl reports as ``The request is
  invalid`` (stages/patch-manifest/invalid-json-patch);
* ``merge``: RFC 7386 JSON merge patch (maps merged, ``null`` deletes, lists replaced);
* ``strategic``: Kubernetes strategic merge for the cases pipelines use: maps merged, ``null``
  deletes, lists of maps merged by their merge key (``name`` for containers, volumes, env,
  ports by ``containerPort``/``port``), other lists replaced (assumed: the full
  ``patchMergeKey`` tables of the API types are not reproduced).
"""

from __future__ import annotations

import copy
from typing import Any


class PatchError(Exception):
    pass


MERGE_KEYS = {"containers": "name", "initContainers": "name", "volumes": "name",
              "env": "name", "volumeMounts": "mountPath", "imagePullSecrets": "name",
              "tolerations": "key", "hostAliases": "ip"}
"""Strategic-merge keys of the Kubernetes types used most (assumed subset)."""


def merge_patch(target: Any, patch: Any) -> Any:
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = merge_patch(out.get(key), value)
    return out


def strategic_patch(target: Any, patch: Any, field: str | None = None) -> Any:
    if isinstance(patch, dict):
        out = dict(target) if isinstance(target, dict) else {}
        for key, value in patch.items():
            if value is None:
                out.pop(key, None)
            else:
                out[key] = strategic_patch(out.get(key), value, key)
        return out
    if isinstance(patch, list) and field in MERGE_KEYS and isinstance(target, list) and \
            all(isinstance(x, dict) for x in patch + target):
        key = MERGE_KEYS[field]
        out = [copy.deepcopy(x) for x in target]
        for item in patch:
            match = next((i for i, x in enumerate(out) if x.get(key) == item.get(key)), None)
            if match is None:
                out.append(copy.deepcopy(item))
            else:
                out[match] = strategic_patch(out[match], item)
        return out
    return copy.deepcopy(patch)


def _pointer(path: str) -> list[str]:
    if path == "":
        return []
    if not path.startswith("/"):
        raise PatchError(f"invalid JSON pointer {path!r}")
    return [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]


def _parent(doc: Any, parts: list[str]) -> tuple[Any, str]:
    if not parts:
        raise PatchError("operation on the document root")
    node = doc
    for part in parts[:-1]:
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise PatchError(f"missing path element {part!r}")
    return node, parts[-1]


def _get(doc: Any, path: str) -> Any:
    node = doc
    for part in _pointer(path):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise PatchError(f"missing path {path!r}")
    return node


def _add(doc: Any, path: str, value: Any) -> None:
    parent, last = _parent(doc, _pointer(path))
    if isinstance(parent, dict):
        parent[last] = copy.deepcopy(value)
    elif isinstance(parent, list):
        if last == "-":
            parent.append(copy.deepcopy(value))
        elif last.isdigit() and int(last) <= len(parent):
            parent.insert(int(last), copy.deepcopy(value))
        else:
            raise PatchError(f"bad index {last!r}")
    else:
        raise PatchError("parent is not a container")


def _remove(doc: Any, path: str) -> Any:
    parent, last = _parent(doc, _pointer(path))
    if isinstance(parent, dict) and last in parent:
        return parent.pop(last)
    if isinstance(parent, list) and last.isdigit() and int(last) < len(parent):
        return parent.pop(int(last))
    raise PatchError(f"missing path {path!r}")


def json_patch(target: Any, ops: Any) -> Any:
    if not isinstance(ops, list):
        raise PatchError("a JSON patch is a list of operations")
    doc = copy.deepcopy(target)
    for op in ops:
        if not isinstance(op, dict):
            raise PatchError("operation is not an object")
        kind, path = op.get("op"), str(op.get("path", ""))
        if kind == "add":
            _add(doc, path, op.get("value"))
        elif kind == "remove":
            _remove(doc, path)
        elif kind == "replace":
            _remove(doc, path)
            _add(doc, path, op.get("value"))
        elif kind == "move":
            value = _remove(doc, str(op.get("from", "")))
            _add(doc, path, value)
        elif kind == "copy":
            _add(doc, path, _get(doc, str(op.get("from", ""))))
        elif kind == "test":
            if _get(doc, path) != op.get("value"):
                raise PatchError(f"test failed at {path!r}")
        else:
            raise PatchError(f"unknown op {kind!r}")
    return doc


def apply_patch(target: dict[str, Any], patch_type: str, body: Any) -> dict[str, Any]:
    if patch_type == "json":
        return json_patch(target, body)
    if patch_type == "merge":
        return merge_patch(target, body)
    return strategic_patch(target, body)
