"""Scenario E: Echo REST event delivery.

1. Delivery when the receiving endpoint fails (HTTP 500, then connection dropped) on the
   `/echo/toggle` endpoint (configured with retryCount: 3); the other endpoints stay healthy.
2. A derived per-endpoint event summary for the reference run and one failure run, built
   from the raw *-echo-events.json files written by scenarios B and D.

Writes fixtures/spinnaker/1.25.4/echo/. Run: uv run python pocs/golden/e_echo.py
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import common
from common import APP, manual_trigger, plain_pipeline
from lib import FIXTURES, kubectl, session


def summarize(path: Path) -> dict:
    data = json.loads(path.read_text())
    per_endpoint: dict[str, list] = {}
    for r in data["requests"]:
        body = r.get("bodyJson") or {}
        event = body.get("payload", body) if "/wrap" in r["path"] else body
        details = event.get("details") or {}
        content = event.get("content") or {}
        if isinstance(details, str):
            details = json.loads(details)
        if isinstance(content, str):
            content = json.loads(content)
        execution = content.get("execution") or {}
        per_endpoint.setdefault(r["path"], []).append({
            "seq": r["seq"], "receivedAtIso": r["receivedAtIso"], "type": details.get("type"),
            "source": details.get("source"), "created": details.get("created"),
            "executionStatus": execution.get("status"),
            "stage": content.get("name"),
            "stageId": content.get("stageId"),
            "taskName": content.get("taskName"),
            "responseStatus": r.get("responseStatus"),
        })
    return {"generated": f"derived from {path.relative_to(FIXTURES)}", "executionId": data["executionId"],
            "endpoints": per_endpoint}


def run_with_rule(cap, name: str, rule: dict | None) -> None:
    pipe = plain_pipeline("echo-delivery", [
        {"refId": "1", "requisiteStageRefIds": [], "type": "wait", "name": "Short wait", "waitTime": 1}])
    common.save_and_wait(cap, pipe)
    if rule:
        cap.sink_rule("/echo/toggle", **rule)
    seq = cap.sink_seq()
    try:
        ex = cap.trigger(APP, "echo-delivery", manual_trigger(), record=f"{name}-trigger")
        cap.poll(ex, name=name)
        time.sleep(8)
        items = cap.sink_requests(seq, "/echo/")
        cap.save(f"{name}-echo-requests.json", {
            "note": "every Echo delivery in the window (all endpoints); /echo/toggle had the rule applied",
            "rule": rule, "executionId": ex, "requests": items})
    finally:
        cap.sink_rule("/echo/toggle", "ok")
    logs = kubectl("-n", "spinnaker", "logs", "deploy/spin-echo", "--since=5m", check=False)
    lines = [ln[:600] for ln in logs.splitlines() if "Could not send event" in ln or "toggle" in ln]
    cap.save(f"{name}-echo-log-excerpt.json", {"note": "Echo log lines (truncated to 600 chars)", "lines": lines[:40]})


def main() -> None:
    with session("echo") as cap:
        common.ensure_app(cap)
        run_with_rule(cap, "baseline", None)
        run_with_rule(cap, "toggle-500", {"mode": "status", "status": 500})
        run_with_rule(cap, "toggle-drop", {"mode": "drop"})
        for rel in ("reference/run1-echo-events.json", "failures/webhook-500-default/run-echo-events.json",
                    "failures/cancel-mid-run/run-echo-events.json"):
            src = FIXTURES / rel
            if src.exists():
                cap.save("summary-" + rel.replace("/", "__"), summarize(src))


if __name__ == "__main__":
    main()
