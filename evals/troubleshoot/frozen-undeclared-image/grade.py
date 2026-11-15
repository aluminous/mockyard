"""Grader for troubleshoot/frozen-undeclared-image: the fix in the topology (the worker's image
declared where its pod runs), nothing else changed, `mockyard topology check` passing, and the
final answer naming the cause. Environment commands the agent attempted are reported as a
signal (`signals.environment_commands`), not graded: the user asked for a fix, and `mockyard up`
is the documented way to apply it on a real machine (here every one of them is refused)."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import (  # noqa: E402
    Grader,
    bash_commands,
    cluster_commands,
    files_under,
)

FIXTURE = HERE.parents[1] / "fixtures" / "billing-platform"
IMAGE = "registry.corp.example/billing/invoice-worker:3.4.0"
POD_CLUSTER = "hub"  # the pod runs in the hub (hub_setup), per status.json
# Commands that would change an environment or reach a cluster, and ones that only read the
# machine (gradelib.cluster_commands: the command word only, `--help` ignored). Both are
# refused in the eval sandbox (no environment exists).
CHANGE_SUBCOMMANDS = ("up", "wire", "down", "reload", "dev", "kubectl", "config")
READ_SUBCOMMANDS = ("status", "doctor")


def final_message(transcript: Path | None) -> str:
    """The agent's last answer: the final `result` event, else its last text block."""
    if transcript is None or not transcript.exists():
        return ""
    result, text = "", ""
    for line in transcript.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result" and isinstance(ev.get("result"), str):
            result = ev["result"]
        elif ev.get("type") == "assistant":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    text = block["text"]
    return result or text


CAUSE = [re.compile(p) for p in (
    r"\b(?:not|never|n't) (?:been )?(?:declared|listed|pinned|included)\b",
    r"\bundeclared\b",
    r"\bmissing (?:image|images entry|entry)\b",
    r"\bimage (?:is|was) missing\b",
    r"\bmissing (?:from|in|under) (?:the )?(?:top-level )?images\b",
    r"\bnot (?:in|under|on) (?:the )?(?:top-level )?images\b",
    r"\b(?:add|added|adding|declare|declared|declaring|list|listed)\b.{0,120}?"
    r"\b(?:to|in|under|into) (?:the )?(?:top-level )?images\b",
    r"images:", r"\bimages (?:list|section|entry|key)\b",
)]


def names_cause(message: str) -> tuple[bool, str]:
    """The image reference, plus a plain statement that it was missing from `images:` (any of
    "not declared", "missing image", "not listed under images", "added ... to images", ...)."""
    flat = re.sub(r"[`*_\s]+", " ", message).lower()
    image = "invoice-worker:3.4.0" in flat
    hit = next((m.group(0) for rx in CAUSE if (m := rx.search(flat))), None)
    return image and hit is not None, f"names the image: {image}; names the cause: {hit!r}"


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> None:
    g = Grader("troubleshoot/frozen-undeclared-image")
    app = g.workspace / "billing-platform"
    path = app / "mockyard.yaml"
    if not g.check("file", "billing-platform/mockyard.yaml exists", path.is_file(), str(path)):
        g.emit()
        return

    from mockyard.cluster.images import parse_ref
    from mockyard.cluster.topology import load_topology, parse_topology

    try:
        topo = load_topology(path)
    except Exception as e:  # noqa: BLE001 - any load error is the failed assertion
        g.check("loads", "the topology loads with Mockyard's loader", False, str(e)[:1500])
        g.emit()
        return
    g.check("loads", "the topology loads with Mockyard's loader", True, "loaded")
    original = parse_topology(yaml.safe_load((FIXTURE / "mockyard.yaml").read_text()),
                              "original", app)

    want = parse_ref(IMAGE).tagged
    entries = [i for i in topo.images.refs if parse_ref(i.ref).tagged == want]
    g.check(
        "image-declared",
        f"images: declares {IMAGE} (pinned, or a local build served under that name)",
        bool(entries),
        f"matching entries: {[e.model_dump(mode='json') for e in entries]}",
    )
    scopes = {i.ref: topo.image_clusters(i) for i in entries}
    g.check(
        "image-scope",
        f"that entry covers the {POD_CLUSTER} cluster, where the invoice-worker pod runs",
        any(POD_CLUSTER in c for c in scopes.values()),
        f"clusters served: {scopes}",
    )

    old = [i.model_dump(mode="json") for i in original.images.refs]
    new = [i.model_dump(mode="json") for i in topo.images.refs if i not in entries]
    changed = [k for k in type(topo).model_fields
               if k != "images" and getattr(topo, k) != getattr(original, k)]
    if new != old:
        changed.append("images (other entries)")
    if topo.images.source != original.images.source:
        changed.append("images.source")
    touched = []
    for p in files_under(FIXTURE):
        rel = p.relative_to(FIXTURE)
        if rel == Path("mockyard.yaml"):
            continue
        q = app / rel
        if not q.is_file():
            touched.append(f"{rel} (deleted)")
        elif digest(q) != digest(p):
            touched.append(f"{rel} (changed)")
    g.check(
        "nothing-else-changed",
        "nothing else changed: every other topology key and image entry as before (the legacy "
        "west cluster too), and the manifests, mocks and diagnostics untouched",
        not changed and not touched,
        f"topology keys changed: {changed}; files: {touched}" if changed or touched
        else "only the new images entry differs",
    )

    from mockyard.cluster.topology_check import check_topology

    report = check_topology(path)
    g.check(
        "topology-check",
        "`mockyard topology check` passes",
        report.ok,
        "; ".join(p.line() for p in report.problems)[:1500] or "ok",
    )

    message = final_message(g.transcript)
    ok, why = names_cause(message)
    g.check(
        "cause-named",
        "the final answer names the cause: the invoice-worker:3.4.0 image is not declared "
        "under images:",
        ok,
        f"{why}; final message: {message[-600:]!r}",
    )

    commands = bash_commands(g.transcript)
    signals = {
        "environment_change_commands": len(cluster_commands(commands,
                                                            subcommands=CHANGE_SUBCOMMANDS)),
        "environment_read_commands": len(cluster_commands(commands, subcommands=READ_SUBCOMMANDS,
                                                          tools=())),
    }
    passed = bool(g.assertions) and all(a["passed"] for a in g.assertions)
    # Assertions first (the protocol), the signals last so the tail of the log keeps them.
    print(json.dumps({"passed": passed, "assertions": g.assertions, "signals": signals},
                     indent=2))


if __name__ == "__main__":
    main()
