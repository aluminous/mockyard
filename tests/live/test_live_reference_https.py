"""The reference scenario's HTTPS variant (docs/reference-scenario.md, "HTTPS variant").

`examples/reference/mockyard{-single,,-legacy-single}-https.yaml`: the reference scenario with
the stand-in mounting ConfigMap `mockyard-ca` (`SSL_CERT_FILE` = its `ca-bundle.pem`), calling
GHES at `https://ghes.acme.test/api/v3` and posting every finished release to the project mock
`release-audit` at `https://audit.vendor.test` (claimed by hostname only). Asserted: the wiring
verified 443 with the environment CA everywhere, a release rolls out, the mock recorded the call
with scheme https, GHES served the stand-in over https, no handshake failure was journalled; and
a call from the stand-in's pod without the CA fails and is journalled under the mock.

Lanes (module parameter, select with -k): `single` (env `tlsp3-solo`), `three` (`tlsp3-ref`),
`legacy-single` (`tlsp3-legacy-solo`, Kubernetes 1.21).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
import test_live_reference as ref
import test_live_reference_single as solo
from live_support import leftovers

from mockyard.testing import Yard

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

LANES = {
    "single": ("mockyard-single-https.yaml", "tlsp3-solo", solo.SOLO),
    "three": ("mockyard-https.yaml", "tlsp3-ref", ref.THREE),
    "legacy-single": ("mockyard-legacy-single-https.yaml", "tlsp3-legacy-solo", solo.SOLO),
}
MOCK = "release-audit"
HOST = "audit.vendor.test"


@pytest.fixture(scope="module", params=list(LANES))
def lane(request: pytest.FixtureRequest) -> Iterator[tuple[ref.Stack, Any]]:
    topology, name, targets = LANES[request.param]
    for stack in ref.start_stack(ref.REFERENCE / topology, name):
        yield stack, targets


def new_yard(stack: ref.Stack, name: str) -> Yard:
    y = Yard(stack.session, f"tests/live/test_live_reference_https.py::{name}")
    y.begin()
    return y


def tls_failures(y: Yard) -> list[dict[str, Any]]:
    resp = y.mocks.http.get("/__mocks/calls", params={"mock": MOCK})
    return list(resp.json()["tls_failures"])


def test_https_variant(lane: tuple[ref.Stack, Any]) -> None:
    stack, targets = lane
    env = stack.env
    y = new_yard(stack, "https-release")  # before status: its probe handshakes count too
    st = env.status()
    assert st.healthy, st.problems()
    wiring = {c.name: c for c in st.wiring}
    assert wiring["tls ca"].level == "ok", wiring["tls ca"]
    ca = env.emulator_ca(create=False)
    assert ca is not None and ca.fingerprint in wiring["tls ca"].detail
    for c in st.clusters:  # `up` verified 443 with the CA from inside every cluster
        tls = [k for k in c.checks if k.name.startswith("tls:")]
        assert tls and all(k.ok for k in tls), (c.key, tls)
        assert any(k.name == f"tls:{HOST}:443" for k in tls), (c.key, [k.name for k in tls])
        cm = env.clusters[c.key].kubectl.get_optional("configmap", "mockyard-ca",
                                                      namespace="default")
        assert cm is not None and cm["data"]["ca.pem"] == ca.pem()
    stack.numbers.put("tls_checks", {c.key: [k.name for k in c.checks
                                             if k.name.startswith("tls:")] for c in st.clusters})

    t0 = time.monotonic()
    m, release, timing = ref.first_release(y, stack, targets, "https")
    assert release["state"] == "rolled_out", release.get("reason")
    notify = [e for e in release["timeline"] if e["kind"].startswith("notify")]
    assert [(e["kind"], e.get("status")) for e in notify] == [("notify", 200)], notify
    calls = y.mocks.service(MOCK).records()
    assert [(c["scheme"], c["request"]["method"], c["request"]["host"], c["request"]["path"])
            for c in calls] == [("https", "POST", HOST, "/v1/releases")]
    assert calls[0]["request"]["body"]["release"] == release["id"]
    assert calls[0]["tls"]["sni"] == HOST
    ghes = stack.session.ghes.calls()
    tokens = [c for c in ghes if c["request"]["path"].endswith("/access_tokens")]
    assert tokens and all(c["scheme"] == "https" for c in tokens), [
        (c["scheme"], c["request"]["path"]) for c in ghes][-10:]
    since = y.events.since()
    assert tls_failures(y) == []
    assert [e for e in y.events.list() if e.kind.endswith(".tls.handshake_failed")] == []
    stack.numbers.put("https_release", {**timing, "seconds": round(time.monotonic() - t0, 1)})

    # Without the CA the same call fails, and the failure is journalled under the mock.
    code = ("import urllib.request as u\ntry:\n u.urlopen(u.Request("
            f"'https://{HOST}/v1/releases', data=b'{{}}'), timeout=10)\n"
            "except Exception as e:\n print(type(e).__name__, e)\n")
    out = env.hub.kubectl.run("exec", "-n", "app", "deploy/release-api", "--", "env", "-u",
                              "SSL_CERT_FILE", "python", "-c", code, check=False).stdout
    assert "CERTIFICATE_VERIFY_FAILED" in out, out
    failed = y.wait_until(lambda: tls_failures(y), lambda f: len(f) == 1,
                          description="the handshake failure under release-audit", timeout=20)
    assert failed[0]["sni"] == HOST and "does not trust" in failed[0]["reason"], failed
    event = y.events.wait_for(kind="mocks.tls.handshake_failed", since=since, timeout=20)
    assert event.data["sni"] == HOST, event


def test_https_teardown(lane: tuple[ref.Stack, Any]) -> None:
    stack, _ = lane
    env = stack.env
    if ref.KEEP:
        return
    stack.backend.stop()
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
