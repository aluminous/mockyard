"""Normalisation and comparison of emulator output with the Spinnaker 1.25.4 recordings.

What is normalised (identical rules on both sides):

* ULIDs (execution/stage ids), UUIDs (event, kato task and pipeline ids), sha256 hex request
  ids -> placeholders, also inside strings;
* epoch-millisecond timestamps (``startTime``, ``endTime``, ``buildTime``, ``timestamp``,
  ``created``, ``updateTs``, ``receivedAt``) and ISO timestamps -> ``<TS>``;
* host names of the capture (the in-cluster sink, Gitea, Front50/Orca/Clouddriver services,
  the GHES proxy) and ``127.0.0.1:<port>`` -> ``<HOST>``;
* the sink's ``seq`` counters and the HTTP ``Date``/``Server``/``Content-Length`` values;
* map key order (JSON objects are unordered; Java HashMap order is checked separately).

Everything else must match. Fields that cannot match (live-object server fields such as
``uid`` or ``managedFields``) are waived in ``cases/spinnaker.yaml`` with a reason.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

ULID = re.compile(r"(?<![0-9A-Za-z])0[0-9A-HJKMNP-TV-Z]{25}(?![0-9A-Za-z])")
UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                  r"(?![0-9a-f])")
EPOCH_MS = re.compile(r"(?<=_)1[0-9]{12}(?![0-9])")
"""Epoch milliseconds joined by ``_`` (a child pipeline's ``correlationId``)."""
SHA = re.compile(r"\b[0-9a-f]{64}\b")
ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")
GIT_SHA = re.compile(r"\b[0-9a-f]{40}\b")
GIT = re.compile(r"https?://(?:gitea\.harness-system\.svc\.cluster\.local:3000"
                 r"|127\.0\.0\.1:\d+)/(?:harness|acme)/[\w-]+")
HOST_IP = re.compile(r"[\w.-]+/\d+\.\d+\.\d+\.\d+:\d+")
HOSTS = re.compile(
    r"https?://(?:golden-sink(?:-down)?\.golden\.svc\.cluster\.local:8080"
    r"|host\.containers\.internal:\d+"
    r"|(?:rosco|clouddriver)-proxy\.golden\.svc\.cluster\.local:8080"
    r"|spin-[a-z0-9]+\.spinnaker\.svc\.cluster\.local:\d+"
    r"|127\.0\.0\.1:\d+)")
BARE_HOSTS = re.compile(r"golden-sink(?:-down)?\.golden\.svc\.cluster\.local"
                        r"|gitea\.harness-system\.svc\.cluster\.local|127\.0\.0\.1")
TS_KEYS = {"startTime", "endTime", "buildTime", "timestamp", "created", "updateTs",
           "receivedAt", "applied_at", "appliedAt", "lastModifiedTime"}
DROP_KEYS = {"seq"}
HEADER_KEYS = {"Date": "<DATE>", "Server": "<SERVER>", "Content-Length": "<LEN>"}


def norm_text(text: str) -> str:
    text = GIT.sub("<GIT>", text)
    text = HOST_IP.sub("<HOST>", text)
    text = HOSTS.sub("<HOST>", text)
    text = BARE_HOSTS.sub("<HOST>", text)
    text = ULID.sub("<ULID>", text)
    text = UUID.sub("<UUID>", text)
    text = SHA.sub("<SHA>", text)
    text = GIT_SHA.sub("<GITSHA>", text)
    text = ISO.sub("<TS>", text)
    text = EPOCH_MS.sub("<TS>", text)
    text = re.sub(r'"timestamp":\d{13}', '"timestamp":<TS>', text)  # a relayed error body
    text = re.sub(r"\d{2}:\d{2}:\d{2} GMT", "<TIME>", text)
    text = re.sub(r'"seq": \d+', '"seq": <N>', text)
    # elapsed time of Orca's TimeoutException ("5 minutes 2 seconds"): wall clock
    text = re.sub(r"(timed out after|elapsedTime:) \d+ minutes?( \d+ seconds?)?", r"\1 <DUR>",
                  text)  # sink counters inside fetched text
    text = re.sub(r"at index \d+:", "at index <N>:", text)  # position shifts with host length
    return text


def normalize(value: Any, key: str | None = None) -> Any:
    if isinstance(value, Mapping):
        out = {}
        for k, v in value.items():
            if k in DROP_KEYS:
                continue
            if k in HEADER_KEYS:
                out[k] = HEADER_KEYS[k]
                continue
            out[norm_text(str(k))] = normalize(v, str(k))
        return out
    if isinstance(value, list):
        return [normalize(v, key) for v in value]
    if key in TS_KEYS and isinstance(value, int | float | str) and not isinstance(value, bool):
        return "<TS>"
    if key == "stackTrace" and isinstance(value, str):
        value = value.split("\n", 1)[0]  # the exception; the frames are Java's
    if isinstance(value, str):
        return norm_text(value)
    return value


@dataclass
class Diff:
    path: str
    expected: Any
    actual: Any

    def __str__(self) -> str:
        return f"{self.path}: expected {_short(self.expected)}, got {_short(self.actual)}"


def _short(v: Any, n: int = 160) -> str:
    t = repr(v)
    return t if len(t) <= n else t[:n] + "..."


@dataclass
class Comparison:
    leaves: int = 0
    matched: int = 0
    diffs: list[Diff] = field(default_factory=list)
    waived: list[str] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        return self.matched / self.leaves if self.leaves else 1.0


SETS = {"createdArtifacts", "outputs.createdArtifacts", "artifacts", "boundArtifacts",
        "outputs.boundArtifacts", "optionalArtifacts", "allArtifacts", "outputs.manifests",
        "resultObjects.manifests"}
"""Java ``HashSet<Artifact>`` and ``Set<KubernetesManifest>`` in Clouddriver: the order depends
on object hash codes (it differs between the two recorded accounts), so they are compared as
sets."""


def sort_sets(value: Any, parent: str = "") -> Any:
    if isinstance(value, Mapping):
        return {k: sorted((sort_sets(x) for x in v), key=_identity)
                if isinstance(v, list) and (k in SETS or f"{parent}.{k}" in SETS)
                else sort_sets(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [sort_sets(v, parent) for v in value]
    return value


def _identity(item: Any) -> tuple[str, ...]:
    if not isinstance(item, Mapping):
        return ("", str(item))
    meta = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    return (str(item.get("kind")), str(meta.get("name")),
            *(str(item.get(k)) for k in ("type", "name", "location")))


def compare(expected: Any, actual: Any, *, waivers: Iterable[tuple[str, str]] = (),
            path: str = "$") -> Comparison:
    """Leaf-by-leaf comparison of Spinnaker's answers, normalised as above."""
    return differences(normalize(sort_sets(expected)), normalize(sort_sets(actual)),
                       waivers=waivers, path=path)


def differences(expected: Any, actual: Any, *, waivers: Iterable[tuple[str, str]] = (),
                path: str = "$") -> Comparison:
    """Leaf-by-leaf comparison of two trees as they are. ``waivers`` are ``(regex, reason)``
    matched against paths (``$.stages[deployA].context.kato.tasks``)."""
    result = Comparison()
    _walk(expected, actual, path, [(re.compile(p), r) for p, r in waivers], result)
    return result


def _waived(path: str, rules: list[tuple[re.Pattern[str], str]]) -> str | None:
    for rx, reason in rules:
        if rx.search(path):
            return reason
    return None


def _differs(diff: Diff, rules: list[tuple[re.Pattern[str], str]], out: Comparison) -> bool:
    """Note a difference; True when it is waived."""
    reason = _waived(diff.path, rules)
    if reason is None:
        out.diffs.append(diff)
        return False
    out.waived.append(f"{diff.path}: {reason}")
    return True


def _label(item: Any, index: int) -> str:
    if isinstance(item, Mapping):
        for k in ("refId", "key", "name", "id"):
            if isinstance(item.get(k), str) and "<" not in str(item.get(k)):
                return f"[{item[k]}]"
    return f"[{index}]"


def _walk(exp: Any, act: Any, path: str, rules: list[tuple[re.Pattern[str], str]],
          out: Comparison) -> None:
    reason = _waived(path, rules)
    if reason is not None:
        out.waived.append(f"{path}: {reason}")
        return
    if isinstance(exp, Mapping):
        if not isinstance(act, Mapping):
            out.leaves += 1
            out.diffs.append(Diff(path, "<object>", act))
            return
        for k, v in exp.items():
            sub = f"{path}.{k}"
            if k not in act:
                if not _differs(Diff(sub, v, "<missing>"), rules, out):
                    out.leaves += max(1, _count(v))
                continue
            _walk(v, act[k], sub, rules, out)
        for k in act:
            if k not in exp:
                _differs(Diff(f"{path}.{k}", "<absent>", act[k]), rules, out)
        return
    if isinstance(exp, list):
        if not isinstance(act, list):
            out.leaves += 1
            out.diffs.append(Diff(path, "<list>", act))
            return
        labels_e = [_label(x, i) for i, x in enumerate(exp)]
        labels_a = [_label(x, i) for i, x in enumerate(act)]
        keyed = len(set(labels_e)) == len(labels_e) and all(not lb[1:-1].isdigit()
                                                             for lb in labels_e)
        if keyed and len(set(labels_a)) == len(labels_a):
            by_a = dict(zip(labels_a, act, strict=True))
            for lb, item in zip(labels_e, exp, strict=True):
                if lb in by_a:
                    _walk(item, by_a[lb], path + lb, rules, out)
                elif not _differs(Diff(path + lb, item, "<missing>"), rules, out):
                    out.leaves += max(1, _count(item))
            for lb in labels_a:
                if lb not in labels_e:
                    _differs(Diff(path + lb, "<absent>", by_a[lb]), rules, out)
            both = [[lb for lb in one if lb in other] for one, other in (
                (labels_e, labels_a), (labels_a, labels_e))]
            if both[0] != both[1]:
                _differs(Diff(path + ".order", *both), rules, out)
            return
        if len(exp) != len(act):
            if not _differs(Diff(path + ".length", len(exp), len(act)), rules, out):
                out.leaves += max(1, _count(exp))
            return
        for i, (e, a) in enumerate(zip(exp, act, strict=True)):
            _walk(e, a, f"{path}[{i}]", rules, out)
        return
    out.leaves += 1
    if exp == act or (isinstance(exp, int | float) and isinstance(act, int | float)
                      and not isinstance(exp, bool) and float(exp) == float(act)
                      and type(exp) is type(act)):
        out.matched += 1
    else:
        out.diffs.append(Diff(path, exp, act))


def _count(v: Any) -> int:
    if isinstance(v, Mapping):
        return sum(_count(x) for x in v.values()) or 1
    if isinstance(v, list):
        return sum(_count(x) for x in v) or 1
    return 1
