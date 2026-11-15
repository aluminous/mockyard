"""Grader for live/ship-local-change, against the live environment: the Service answers with
the developer's new rule, from the local build served by the proxy under the production name;
only the developer's edit differs from the scaffold; not recreated."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import Grader, files_under  # noqa: E402
from harness.livelib import LiveError, RunInfo, emit_probe, work_signals  # noqa: E402

FIXTURE = HERE.parents[1] / "fixtures" / "quote-live"
PROD = "registry.corp.example/shop/quote-service"
REF = f"{PROD}:1.8.0"
EXPECT = {"/quote?sku=A100&qty=25": 88.0, "/quote?sku=A100&qty=10": 38.0}  # new rule


def answers(env) -> dict[str, object]:
    out: dict[str, object] = {}
    for path in EXPECT:
        try:
            out[path] = json.loads(env.service_get("main", "shop", "quote-service", 80,
                                                   path)).get("total")
        except (LiveError, ValueError) as e:
            out[path] = f"<{str(e)[-200:]}>"
    return out


def digest(p: Path) -> bytes:
    return hashlib.sha256(p.read_bytes()).digest()


def main() -> None:
    g = Grader("live/ship-local-change")
    info = RunInfo.load()
    env = info.env
    if g.probe:
        try:
            emit_probe(answers(env) == EXPECT)
        except LiveError:
            emit_probe(False)
        return
    got: dict[str, object] = {}
    deadline = time.monotonic() + 30
    while True:
        got = answers(env)
        if got == EXPECT or time.monotonic() > deadline:
            break
        time.sleep(3)
    g.check("new-behaviour",
            "the Service answers with the new rule: 25 x A100 = 88.0, 10 x A100 = 38.0",
            got == EXPECT, f"totals: {got} (the released rule gives 95.0 for 25)")

    try:
        pods = [p for p in env.pods("main", "shop", "app=quote-service")
                if p["status"].get("phase") == "Running"]
        images = sorted({c["image"] for p in pods for c in p["spec"]["containers"]})
    except LiveError as e:
        images = [f"<{str(e)[:200]}>"]
    served = bool(images) and all(i == REF or i.startswith(f"{PROD}@sha256:") for i in images)
    g.check("served-through-proxy",
            f"the running pods use the declared production name ({REF}, or reload's "
            f"{PROD}@sha256:... pin) that the registry proxy serves from the local build",
            served, f"running pod images: {images}")

    app = g.workspace / "quote-service"
    expected_files = {p.relative_to(FIXTURE / "quote-service"): p
                      for p in files_under(FIXTURE / "quote-service")}
    expected_files[Path("app.py")] = FIXTURE / "edit" / "app.py"
    touched = []
    for rel, src in sorted(expected_files.items()):
        q = app / rel
        text = src.read_text().replace("@PREFIX@", info.prefix)
        if not q.is_file():
            touched.append(f"{rel} (deleted)")
        elif hashlib.sha256(q.read_bytes()).digest() != hashlib.sha256(text.encode()).digest():
            touched.append(f"{rel} (changed)")
    g.check("files-unchanged",
            "the developer's app.py, the Dockerfile, the manifest and the topology are as they "
            "were (no hard-coded image or digest, no rule rewritten)",
            not touched, f"changed: {touched}" if touched else "only the developer's edit")
    try:
        live_images = [c["image"] for c in env.get_json(
            "main", "deployment", "quote-service", "-n", "shop")["spec"]["template"]["spec"]
            ["containers"]]
    except LiveError as e:
        live_images = [f"<{str(e)[:200]}>"]
    g.check("deployment-image",
            "the Deployment names the production image (its tag, or reload's digest pin)",
            all(i == REF or i.startswith(f"{PROD}@sha256:") for i in live_images),
            f"deployment images: {live_images}")
    recreated, why = info.recreated()
    g.check("not-recreated", "the environment was updated in place (not recreated)",
            not recreated, why)
    work_signals(g, info)
    builds = [r for r in info.broker_records()
              if r.get("tool") == "podman" and r.get("allowed") and "build" in r["argv"][:2]]
    g.signal("podman_builds", len(builds))
    g.emit()


if __name__ == "__main__":
    main()
