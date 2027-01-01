"""Mock faults through the shared model (``mockyard_emulators.core.service``): effects beyond the
original delay/status, count limits, a mock's own error renderer, the legacy payloads."""

from __future__ import annotations

import httpx
import pytest

from mockyard_emulators.core.service import InjectedFault

from .conftest import SIMPLE, write_mock

THROTTLING = SIMPLE + '''

@mock.fault_response(presets={{"throttled": 429}})
def error(request, status, preset):
    return {{"code": preset or "unavailable", "path": request.url.path}}, status, {{
        "retry-after": "7"}}
'''


def test_handled_then_dropped_and_count_limited(mocks_dir, make_host):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    host, mocks = make_host()
    items = mocks.service("items")
    fault = items.fault(drop=True, method="POST", times=1)
    assert isinstance(fault, InjectedFault) and fault["mock"] == "items"
    with pytest.raises(httpx.RemoteProtocolError):
        mocks.http.post("http://items/v1/items", json={"n": 1})
    assert host.entry("items").loaded.mock.state["items"] == {"item-1": {"id": "item-1", "n": 1}}
    assert mocks.http.post("http://items/v1/items", json={}).status_code == 201  # used up
    dropped, ok = items.requests()
    assert dropped.raw["error"].startswith("handled") and dropped.matched_by == "handler"
    assert ok.status == 201 and "fault" not in ok.raw
    assert fault.refresh().hits == 1
    items.fault(reset=True, path="/v1/items/{item_id}")
    with pytest.raises(httpx.ReadError):
        mocks.http.get("http://items/v1/items/item-1")
    mocks.reset()
    assert mocks.http.get("/__mocks/faults").json() == {"faults": []}


def test_a_mock_renders_its_own_fault_errors(mocks_dir, make_host):
    write_mock(mocks_dir, "api", THROTTLING.format(name="api"))
    _, mocks = make_host()
    api = mocks.service("api")
    api.fault(preset="throttled", path="/v1/items/{item_id}")
    r = mocks.http.get("http://api/v1/items/x")
    assert r.status_code == 429 and r.headers["retry-after"] == "7"
    assert r.json() == {"code": "throttled", "path": "/v1/items/x"}
    api.fault(status=503, method="POST", body="down for maintenance")
    r = mocks.http.post("http://api/v1/items", json={})
    assert r.status_code == 503 and r.text == "down for maintenance"
    with pytest.raises(ValueError, match="not known"):
        api.fault(preset="nope")


def test_legacy_payload_keys_and_errors(mocks_dir, make_host):
    write_mock(mocks_dir, "items", SIMPLE.format(name="items"))
    _, mocks = make_host()
    r = mocks.http.put("/__mocks/faults", json={"mock": "items", "path": "/v1/items",
                                                 "delay_ms": 0, "status": 500})
    assert r.status_code == 200
    got = r.json()
    assert {k: got[k] for k in ("mock", "method", "path", "delay_ms", "status")} == {
        "mock": "items", "method": None, "path": "/v1/items", "delay_ms": 0, "status": 500}
    bad = mocks.http.put("/__mocks/faults", json={"mock": "nope", "status": 500})
    assert bad.status_code == 422 and "unknown mock" in bad.json()["error"]
    bad = mocks.http.put("/__mocks/faults", json={"mock": "items", "colour": "red"})
    assert bad.status_code == 422 and "unknown key" in bad.json()["error"]
    mocks.http.delete("/__mocks/faults", params={"mock": "items"})
    assert mocks.http.get("/__mocks/faults").json() == {"faults": []}


def test_proxy_delay_before_or_after_forwarding(make_host):
    """``delay_ms`` holds the call before it is forwarded; ``delay_after_ms`` forwards at once
    and holds the answer (the upstream did the work: the double-trigger case)."""
    import time

    forwarded: list[float] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        forwarded.append(time.perf_counter())
        return httpx.Response(202, json={"ref": "/pipelines/01"})

    _, mocks = make_host(proxy_transport=httpx.MockTransport(upstream))
    gate = mocks.proxy("gate", target="http://gate.upstream")
    for key, forwarded_late in (("delay_ms", True), ("delay_after_ms", False)):
        gate.fault(**{key: 200}, method="POST")
        started = time.perf_counter()
        r = mocks.http.post("http://gate/pipelines/app/deploy", json={})
        answered = time.perf_counter() - started
        assert r.status_code == 202 and answered >= 0.2
        assert (forwarded[-1] - started >= 0.2) is forwarded_late, key
        gate.clear_faults()


def test_every_service_returns_the_same_fault_type():
    from mockyard.mocks.client import MockEndpoint
    from mockyard.testing.facades import Spinnaker
    from mockyard_emulators.ghes.client import GhesAdmin

    for cls in (GhesAdmin, Spinnaker, MockEndpoint):
        assert cls.fault.__annotations__["return"] in ("InjectedFault", InjectedFault)
