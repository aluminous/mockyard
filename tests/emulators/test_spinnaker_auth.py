"""``yard.spinnaker`` with Gate's authentication on (the emulator's own tests:
packages/emulators/tests/spinnaker/test_auth.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mockyard_emulators.spinnaker import x509
from spinnaker.harness import Harness
from spinnaker.test_auth import certs, client, deploy_pipeline, h, needs_openssl, x509_gate

__all__ = ["certs", "h"]  # fixtures


def test_judgment_roles(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    h.save_pipeline({"application": "open", "name": "j", "stages": [{
        "refId": "1", "requisiteStageRefIds": [], "type": "manualJudgment", "name": "Approve",
        "requiredJudgmentRoles": ["releasers"]}]})
    eid = h.trigger("open", "j", {"type": "manual"})
    dep = Spinnaker(h.url, auth=("deployer", "deployer-pw"))
    dep.wait_for_judgment(eid, "Approve")
    dep.judge(eid, "Approve", "continue")
    waiting = dep.wait_for_judgment(eid, "Approve")  # ignored: still RUNNING, status reset
    h.wait(lambda: dep.execution(eid).stage("Approve")["context"].get("judgmentStatus") == "",
           "judgment reset")
    assert waiting["status"] == "RUNNING"
    assert dep.auth_denials()[-1]["upstream"] == "Orca ManualJudgmentAuthorization.isAuthorized"
    Spinnaker(h.url, auth=("runner", "runner-pw")).judge(eid, "Approve", "continue")
    assert h.finish(eid)["status"] == "SUCCEEDED"


def test_whoami_and_state(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    me = spin.whoami("dev")
    assert me["roles"] == ["devs"] and me["admin"] is False
    assert me["applications"] == {"checkout": ["READ"], "legacy": ["READ", "EXECUTE"],
                                  "open": ["READ", "WRITE", "EXECUTE"]}
    assert me["accounts"] == {"target-a": ["READ"], "target-b": []}
    assert spin.whoami("bot")["kind"] == "serviceAccount"
    assert spin.whoami("bot")["roles"] == ["deployers"]
    with client(h, "dev") as dev:
        dev.post("/pipelines/v2/checkout/x", json={})
    h.runtime.sink("t").flush(5)
    denial = spin.auth_denials()[-1]
    assert denial["user"] == "dev" and denial["required"] == "EXECUTE on application checkout"
    assert denial["roles"] == ["devs"] and denial["answer"] == 403
    store = h.runtime.store
    h.emu.sink.flush(5)
    n = denial["n"]
    assert store.get(f"spinnaker/auth/denials/{n}").state["reason"] == denial["reason"]
    assert store.get("spinnaker/auth/users/dev").state["authenticatedBy"] == "basic"
    h.reset()
    assert spin.auth_denials() == []


@needs_openssl
def test_facade_speaks_x509(certs: dict[str, Any], tmp_path: Path) -> None:
    """promoter N3: with x509-only auth every ``yard.spinnaker`` helper failed (403). With a
    client certificate the facade calls Gate on the x509 port and the admin API on the plain
    one."""
    from mockyard.testing.facades import Spinnaker, SpinnakerError

    with x509_gate(certs) as (h, url):
        plain = Spinnaker(h.url)
        with pytest.raises(SpinnakerError, match="403"):
            plain.executions("open", pipeline="d")
        spin = plain.as_cert(certs["promoter"])
        assert spin.x509_url == url
        spin.save_pipeline(deploy_pipeline("d", "target-a"))
        ex = spin.trigger("open", "d", {})
        assert ex.wait().status == "SUCCEEDED"
        assert ex.data["authentication"]["user"] == "promoter@acme.test"
        assert [e.data["id"] for e in spin.executions("open", pipeline="d")] == [ex.data["id"]]
        assert spin.whoami("promoter@acme.test")["roles"]  # admin path, plain port
        # the files of `x509 issue`, or a folder as the environment writes them
        folder = tmp_path / "ns.secret"
        folder.mkdir()
        p: x509.ClientCert = certs["promoter"]
        for src, name in ((p.cert, "client.pem"), (p.key, "client-key.pem"),
                          (p.ca, "ca.pem")):
            (folder / name).write_bytes(src.read_bytes())
        assert plain.as_cert(folder, url=url).executions("open", pipeline="d")
        assert plain.as_cert(p.cert, p.key, p.ca).executions("open", pipeline="d")
        spin.close()
        plain.close()
