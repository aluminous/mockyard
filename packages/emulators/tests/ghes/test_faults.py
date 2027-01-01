"""Faults and the call journal on the GHES emulator (``/__ghes/faults``, ``/__ghes/calls``)."""

from __future__ import annotations

import httpx
import pytest

from mockyard_emulators.core.service import InjectedFault
from mockyard_emulators.ghes.client import GhesAdmin

from .conftest import ALICE_TOKEN


def _shape(resp: httpx.Response) -> tuple[int, dict[str, str], set[str]]:
    keep = ("content-type", "server", "x-github-enterprise-version", "x-ratelimit-remaining",
            "x-ratelimit-limit", "x-oauth-scopes")
    return resp.status_code, resp.json(), {h for h in keep if h in resp.headers}


def test_bad_credentials_preset_is_the_native_401(ghes, admin: GhesAdmin) -> None:
    with ghes.http(token="ghs_" + "x" * 36) as bad:
        native = bad.get("/api/v3/repos/acme/app")
    assert native.status_code == 401
    fault = admin.fault(preset="bad_credentials", path="/api/v3/repos/{owner}/{repo}")
    assert isinstance(fault, InjectedFault) and fault["status"] == 401
    with ghes.http() as alice:
        injected = alice.get("/api/v3/repos/acme/app")
        assert alice.get("/api/v3/user").status_code == 200  # other paths unaffected
    assert _shape(injected) == _shape(native)
    assert injected.json() == {"message": "Bad credentials",
                               "documentation_url": native.json()["documentation_url"],
                               "status": "401"}


def test_rate_limited_preset_and_plain_status(ghes, admin: GhesAdmin) -> None:
    since = ghes.last_seq()
    admin.fault(preset="rate_limited", method="POST", times=1)
    with ghes.http() as alice:
        r = alice.post("/api/v3/repos/acme/app/statuses/" + "0" * 40, json={"state": "success"})
        assert r.status_code == 403
        assert r.json()["message"] == "API rate limit exceeded for alice."
        assert r.headers["x-ratelimit-remaining"] == "0"
        assert r.headers["x-ratelimit-used"] == r.headers["x-ratelimit-limit"]
        admin.fault(status=503, path="/api/v3/user")
        r = alice.get("/api/v3/user")
        assert r.status_code == 503 and r.headers["server"] == "GitHub.com"
        assert r.json()["message"] == "Service Unavailable" and r.json()["status"] == "503"
        assert "x-github-request-id" in r.headers
    calls = admin.calls()
    assert [c["response"]["status"] for c in calls[-2:]] == [403, 503]
    assert calls[-1]["fault"]["effect"] == "status"
    kinds = [e.kind for e in ghes.events("ghes.fault.injected", since)]
    assert kinds == ["ghes.fault.injected", "ghes.fault.injected"]


def test_handled_then_dropped_does_the_work(ghes, admin: GhesAdmin) -> None:
    """The double-trigger class: the repository is created, the client never hears so."""
    admin.fault(drop=True, method="POST", path="/api/v3/user/repos")
    with ghes.http() as alice, pytest.raises(httpx.RemoteProtocolError):
        alice.post("/api/v3/user/repos", json={"name": "dropped-once"})
    admin.clear_faults()
    with ghes.http() as alice:
        assert alice.get("/api/v3/repos/alice/dropped-once").status_code == 200
        retry = alice.post("/api/v3/user/repos", json={"name": "dropped-once"})
    assert retry.status_code == 422  # what a blind retry gets
    dropped = admin.calls(method="POST")[0]
    assert dropped["error"].startswith("handled") and dropped["request"]["body"] == {
        "name": "dropped-once"}


def test_reset_clears_faults_and_calls(ghes, admin: GhesAdmin) -> None:
    admin.fault(status=500)
    with ghes.http(token=ALICE_TOKEN) as alice:
        assert alice.get("/api/v3/user").status_code == 500
    admin.reset()
    assert admin.faults.faults() == [] and admin.calls() == []
    with ghes.http(token=ALICE_TOKEN) as alice:
        assert alice.get("/api/v3/user").status_code == 200
