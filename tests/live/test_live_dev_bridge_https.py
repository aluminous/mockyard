"""`mockyard dev` with HTTPS (docs/tls.md, "Under mockyard dev"), environment `tlsp4-dev`.

`examples/reference/mockyard-single-https.yaml`: the stand-in's pod mounts ConfigMap
`mockyard-ca` and sets `SSL_CERT_FILE=/etc/mockyard-ca/ca-bundle.pem`; it calls GHES at
`https://ghes.acme.test/api/v3` and posts finished releases to the mock `release-audit` at
`https://audit.vendor.test`. Under `mockyard dev release-api -n app -- python -m
mockyard.standin -v` the laptop process gets that variable rewritten to a local copy holding
this machine's trust plus the environment CA, and its HTTPS calls go through the bridge with
TLS end to end (the emulators mint the leaf for the SNI the laptop sends). Asserted: a release
rolls out from the laptop, the mock recorded the laptop's call over https, GHES served it over
https, no handshake failure was journalled; a second Python process under the preload reaches
the claimed TLS port `https://audit.vendor.test:8443`; and curl (not Python, no preload)
reaches 443 and 8443 through the agent's proxy port with `--proxy` and `--cacert`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import test_live_reference as ref
from dev_support import STANDIN, LaptopApp, port_free
from live_support import leftovers

from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

ENV = os.environ.get("MOCKYARD_DEV_HTTPS_ENV", "tlsp4-dev")
SOLO = (
    ref.Target("target-a", "main", "release-app-a", "release-app-a"),
    ref.Target("target-b", "main", "release-app-b", "release-app-b"),
)
HOST = "audit.vendor.test"
MOCK = "release-audit"
PY_CALL = r"""
import httpx, json, sys
r = httpx.post(sys.argv[1], json={"release": "preload"}, timeout=20)
print("PY-RESULT " + json.dumps([r.status_code, r.json()]), flush=True)
"""


@pytest.fixture(scope="module")
def stack() -> Iterator[ref.Stack]:
    assert port_free(8080), "port 8080 on this machine is taken: the stand-in listens there"
    yield from ref.start_stack(ref.REFERENCE / "mockyard-single-https.yaml", ENV)


def records(y: Yard) -> list[dict[str, Any]]:
    resp = y.mocks.http.get("/__mocks/calls", params={"mock": MOCK})
    data = resp.json()
    assert data["tls_failures"] == [], data["tls_failures"]
    return list(data["calls"])


def test_https_from_the_laptop_process(stack: ref.Stack) -> None:
    numbers: dict[str, Any] = {}
    env_file = stack.env.layout.root / "dev-https.env"
    app = LaptopApp(stack.env, STANDIN, tag="https",
                    extra=["--env-file", str(env_file)]).start()
    try:
        app.wait_listening()
        numbers["takeover_s"] = app.takeover_s
        text = app.text()
        assert "SSL_CERT_FILE" in text.split("paths rewritten to local copies:", 1)[1] \
            .splitlines()[0], app.tail()
        assert "the pod's SSL_CERT_FILE kept (a ConfigMap mockyard-ca copy holds this " \
               "machine's trust plus the environment CA)" in text, app.tail()
        ca = stack.env.emulator_ca(create=False)
        assert ca is not None
        local = app.session_dir / "files/etc/mockyard-ca/ca-bundle.pem"
        cluster = stack.env.hub.kubectl.get_json("configmap", "mockyard-ca", namespace="app")
        assert local.read_text().endswith(ca.pem()), "the laptop copy ends with the CA"
        assert local.read_text() != cluster["data"]["ca-bundle.pem"], \
            "the laptop copy is this machine's trust, not the cluster's certifi bundle"

        y = Yard(stack.session, "tests/live/test_live_dev_bridge_https.py::laptop")
        y.begin()
        since = y.events.since()
        t0 = time.monotonic()
        m, release, timing = ref.first_release(y, stack, SOLO, "laptop-https")
        numbers["release"] = {**timing, "wall_s": round(time.monotonic() - t0, 1)}
        rels = httpx.get("http://127.0.0.1:8080/releases", timeout=10).json()["releases"]
        rid = next(r["id"] for r in rels if r["sha"] == m.sha)  # the LAPTOP's memory
        mine = httpx.get(f"http://127.0.0.1:8080/releases/{rid}", timeout=10).json()
        assert mine["state"] == "rolled_out"
        notify = [e for e in mine["timeline"] if e["kind"].startswith("notify")]
        assert [(e["kind"], e.get("status")) for e in notify] == [("notify", 200)], notify
        calls = records(y)
        assert [(c["scheme"], c["request"]["host"], c["tls"]["sni"]) for c in calls] == [
            ("https", HOST, HOST)]
        ghes = stack.session.ghes.calls()
        tokens = [c for c in ghes if c["request"]["path"].endswith("/access_tokens")]
        assert tokens and all(c["scheme"] == "https" for c in tokens)

        # a second Python process with the session's environment (the preload) -> TLS port
        child_env = {**os.environ}
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                child_env[k] = v
        out = subprocess.run([sys.executable, "-c", PY_CALL, f"https://{HOST}:8443/v1/releases"],
                             env=child_env, capture_output=True, text=True, timeout=60)
        line = next((ln for ln in out.stdout.splitlines() if ln.startswith("PY-RESULT ")), "")
        assert line, out.stdout + out.stderr
        assert json.loads(line.split(" ", 1)[1]) == [200, {"accepted": True,
                                                           "release": "preload"}]
        # curl (no preload) through the agent's proxy port: CONNECT, TLS end to end
        state = json.loads((app.session_dir / "agent" / "agent-state.json").read_text())
        proxy = f"http://127.0.0.1:{state['proxy_port']}"
        cafile = stack.env.layout.share / "ca" / "ca.pem"
        for url in (f"https://{HOST}/v1/releases", f"https://{HOST}:8443/v1/releases"):
            res = subprocess.run(["curl", "-sS", "--proxy", proxy, "--cacert", str(cafile),
                                  "-H", "content-type: application/json", "-d",
                                  '{"release":"curl"}', url],
                                 capture_output=True, text=True, timeout=60)
            assert res.returncode == 0 and '"release":"curl"' in res.stdout, (url, res)
        res = subprocess.run(["curl", "-sS", "--proxy", proxy, "--cacert", str(cafile), "-o",
                              "/dev/null", "-w", "%{http_code}",
                              "https://ghes.acme.test/api/v3/meta"],
                             capture_output=True, text=True, timeout=60)
        assert res.stdout == "200", res
        calls = records(y)
        seen = [(c["scheme"], c["request"]["host"], c["tls"]["sni"],
                 (c["request"]["body"] or {}).get("release")) for c in calls[1:]]
        # (the record's host has no port: the :8443 calls succeeded through the mocks
        # Service's port 8443, which only the `https://audit.vendor.test:8443` claim opens)
        assert sorted(seen) == sorted([("https", HOST, HOST, "preload"),
                                       ("https", HOST, HOST, "curl"),
                                       ("https", HOST, HOST, "curl")]), seen
        assert [e for e in y.events.list(since=since)
                if e.kind.endswith(".tls.handshake_failed")] == []
    finally:
        numbers["restore_s"] = app.stop()
    assert app.proc is not None and app.proc.returncode in (0, 130), app.tail()
    assert not env_file.exists()
    stack.numbers.put("dev_https", numbers)


def test_teardown(stack: ref.Stack) -> None:
    env = stack.env
    assert env.dev_takeovers() == []
    if ref.KEEP:
        return
    stack.backend.stop()
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
