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
reaches 443 and 8443 through the agent's proxy port with `--proxy` and `--cacert`. Then git,
kubectl and curl, started by a Python process of a `--block-unknown-hosts` session with nothing
but its environment, reach GHES, the target's API server and the mock.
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

from mockyard.devbridge.run import read_env_file
from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

ENV = os.environ.get("MOCKYARD_DEV_HTTPS_ENV", "tlsp4-dev")
SOLO = (
    ref.Target("target-a", "main", "release-app-a", "release-app-a"),
    ref.Target("target-b", "main", "release-app-b", "release-app-b"),
)
HOST = "audit.vendor.test"
MOCK = "release-audit"
REPO_URL = "https://ghes.acme.test/acme/release-app.git"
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


CHILDREN = r"""
import json, os, re, socket, subprocess, sys, tempfile
kubeconfig, repo = sys.argv[1:]
kubectl = ["kubectl", "--kubeconfig", kubeconfig, "--context", "target-a", "-n", "app"]
def run(*argv):
    r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    return [r.returncode, (r.stdout + r.stderr).strip()[-600:]]
out = {}
with tempfile.TemporaryDirectory() as d:
    out["git"] = run("git", "clone", "-q", repo, d + "/r")
    out["readme"] = os.path.exists(d + "/r/README.md")
out["get"] = run(*kubectl, "get", "service", "release-api", "-o", "name")
pod = "release-api-mockyard-dev"
out["exec"] = run(*kubectl, "exec", pod, "--", "echo", "from-the-pod")
pf = subprocess.Popen([*kubectl, "port-forward", "pod/" + pod, ":7070"], text=True,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
line = pf.stdout.readline()
try:
    port = int(re.search(r"127.0.0.1:(\d+) ->", line).group(1))
    out["port-forward"] = run("curl", "-sS", "-m", "20", f"http://127.0.0.1:{port}/healthz")
finally:
    pf.kill()
out["curl"] = run("curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                  "https://ghes.acme.test/api/v3/meta")
out["unknown name"] = run("curl", "-sS", "-m", "20", "https://laptop-only.invalid/")
out["unknown ip"] = run("curl", "-sS", "-m", "20", "https://203.0.113.9/")
try:
    socket.create_connection(("203.0.113.9", 443), 20)
except OSError as e:
    out["python"] = [type(e).__name__, str(e)]
print("CHILDREN " + json.dumps(out), flush=True)
"""


def test_programs_the_process_starts(stack: ref.Stack) -> None:
    env_file = stack.env.layout.root / "dev-children.env"
    app = LaptopApp(stack.env, STANDIN, tag="children",
                    extra=["--env-file", str(env_file), "--block-unknown-hosts"]).start()
    try:
        app.wait_listening()
        child_env = {**os.environ, **read_env_file(env_file)}
        config = app.session_dir / "files/etc/standin/kube/config"
        res = subprocess.run([sys.executable, "-c", CHILDREN, str(config), REPO_URL],
                             env=child_env, capture_output=True, text=True, timeout=300)
        line = next((x for x in res.stdout.splitlines() if x.startswith("CHILDREN ")), "")
        assert line, res.stdout + res.stderr + app.tail()
        out = json.loads(line.split(" ", 1)[1])
        assert out["git"][0] == 0 and out["readme"], out
        assert out["get"] == [0, "service/release-api"], out
        assert out["exec"][0] == 0 and "from-the-pod" in out["exec"][1], out
        assert out["port-forward"][0] == 0, out
        assert out["curl"] == [0, "200"], out
        for name in ("unknown name", "unknown ip"):
            assert out[name][0] != 0 and "403" in out[name][1], out
        assert out["python"][0] == "ConnectionRefusedError", out
        assert "--block-unknown-hosts" in out["python"][1], out
    finally:
        app.stop()


def test_teardown(stack: ref.Stack) -> None:
    env = stack.env
    assert env.dev_takeovers() == []
    if ref.KEEP:
        return
    stack.backend.stop()
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
