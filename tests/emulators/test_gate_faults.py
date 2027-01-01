"""Faults and the call journal in front of Gate (``/__spinnaker/faults``, ``/calls``)."""

from __future__ import annotations

import httpx
import pytest

from mockyard.testing.facades import Spinnaker
from mockyard_emulators.core.service import FaultsClient
from spinnaker.harness import running

PIPELINE = {"application": "refapp", "name": "waits", "keepWaitingPipelines": False,
            "limitConcurrent": False, "stages": [
                {"refId": "1", "type": "wait", "name": "Wait", "waitTime": 1,
                 "requisiteStageRefIds": []}]}


def test_gate_shaped_status_and_the_lost_trigger_response() -> None:
    with running() as h:
        h.ensure_app()
        h.save_pipeline(PIPELINE)
        gate = Spinnaker(h.url)
        try:
            fault = gate.fault(status=503, method="GET", path="/applications/{app}")
            r = h.gate.get("/applications/refapp")
            assert r.status_code == 503
            body = r.json()
            assert set(body) == {"timestamp", "status", "error", "message"}
            assert body["status"] == 503 and body["error"] == "Service Unavailable"
            assert r.headers["x-frame-options"] == "DENY" and "x-spinnaker-request-id" in \
                r.headers
            fault.clear()
            assert h.gate.get("/applications/refapp").status_code == 200
            # handled, then the answer is lost: the execution starts, the caller times out
            gate.fault(delay_after_ms=2000, method="POST", path="/pipelines/{app}/{name}",
                       times=1)
            with pytest.raises(httpx.ReadTimeout):
                h.gate.post("/pipelines/refapp/waits", json={}, timeout=0.5)
            executions = h.wait(lambda: h.gate.get("/applications/refapp/pipelines").json(),
                                "the execution the lost answer started")
            assert len(executions) == 1
            calls = h.wait(lambda: gate.calls(method="POST", path="/pipelines/{app}/{name}"),
                           "the call, recorded once its late answer went out")
            assert calls[-1]["fault"]["effect"] == "delay_after"
            # a delay before handling while the caller gives up: Gate still handles the
            # received request (shipwatch bug 1); the record is the 202 nobody received
            gate.fault(delay_ms=1000, method="POST", path="/pipelines/{app}/{name}", times=1)
            with httpx.Client(base_url=h.url) as quick, pytest.raises(httpx.ReadTimeout):
                quick.post("/pipelines/refapp/waits", json={}, timeout=0.3)
            h.wait(lambda: len(h.gate.get("/applications/refapp/pipelines").json()) == 2,
                   "the execution the delayed trigger started")
            delayed = h.wait(lambda: [c for c in gate.calls(method="POST")
                                      if (c.get("fault") or {}).get("effect") == "delay"],
                             "the delayed call")
            assert delayed[-1]["response"]["status"] == 202
            assert "not received" in delayed[-1]["error"]
            assert [c["response"]["status"] for c in gate.calls(status=503)] == [503]
            h.reset()  # reset clears faults and calls
            assert FaultsClient(h.gate, "/__spinnaker").faults() == []
            assert gate.calls() == []
            with pytest.raises(ValueError, match="not known"):
                gate.fault(preset="bad_credentials")
        finally:
            gate.close()
