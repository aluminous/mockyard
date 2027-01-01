"""The stand-in release API (``mockyard.standin``) against the Spinnaker emulator.

Same wiring as ``tests/standin`` but with this emulator in place of the fake Gate: the real
GHES emulator (``examples/standin/config``), the stand-in, the emulator with a
``RecordingDeployer`` for accounts target-a/target-b and one Echo endpoint at the stand-in.
The release must reach the states that depend only on Spinnaker: pipeline saved and
triggered, the webhook stage called, Echo events consumed, execution SUCCEEDED (``deploying``
with the execution recorded; ``rolled_out`` needs Rollouts that no cluster runs here).
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from standin.fakes import FakeKube, kubeconfig  # tests/standin (same rootdir)

from mockyard.standin import create_app, load_config
from mockyard_emulators.core.app import ControlRuntime, free_port
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin
from mockyard_emulators.spinnaker.config import (
    Accounts,
    EchoConfig,
    EchoEndpoint,
    KubeAccount,
    SpinnakerConfig,
)
from mockyard_emulators.spinnaker.deployer import RecordingDeployer

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "standin"
TOKENS = {"cluster-a": "token-a", "cluster-b": "token-b"}
CONTEXTS = {"target-a": "cluster-a", "target-b": "cluster-b"}


def _wait(probe: Any, what: str, timeout: float = 30.0) -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = probe()
        if last:
            return last
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}; last {str(last)[:3000]}")


def test_standin_release_through_the_emulator(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    runtime = ControlRuntime.create()
    ghes = GhesEmulator(data_dir=tmp_path / "ghes", sink=runtime.sink("ghes"),
                        config_dir=EXAMPLES / "config")
    standin_port = free_port()
    standin_url = f"http://127.0.0.1:{standin_port}"
    cfg = SpinnakerConfig()
    cfg.timing.scale = 0.01
    cfg.accounts = Accounts(kubernetes=[KubeAccount("target-a"), KubeAccount("target-b")])
    cfg.echo = EchoConfig([EchoEndpoint(f"{standin_url}/spinnaker/events")])
    deployer = RecordingDeployer()
    from mockyard_emulators.spinnaker.app import SpinnakerEmulator
    from mockyard_emulators.spinnaker.clock import VirtualClock
    from spinnaker.harness import IO_TIMEOUT

    # Emulated time on a virtual clock: the pipeline's progress does not depend on how fast
    # the machine is (the stand-in itself runs on real time and waits for events).
    emu = SpinnakerEmulator(runtime.sink("spinnaker"), config=cfg, deployer=deployer,
                            clock=VirtualClock(), io_timeout=IO_TIMEOUT)
    kube = FakeKube(TOKENS)
    with BackgroundGhes(build_local_app(runtime, ghes)) as ghes_srv, \
            BackgroundGhes(emu) as gate_srv, BackgroundGhes(kube.app()) as kube_srv:
        kc = tmp_path / "kubeconfig"
        kc.write_text(kubeconfig(kube_srv.url, TOKENS, CONTEXTS))
        # DISCREPANCY (reported): examples/standin/template.json names the template
        # Real Spinnaker refuses ':' in template names (SaveV2PipelineTemplateTask,
        # docs/poc-findings/golden.md) and so does the emulator: see
        # test_template_name_with_colon_is_rejected. The example template's name has none.
        template = json.loads((EXAMPLES / "template.json").read_text())
        tpath = tmp_path / "template.json"
        tpath.write_text(json.dumps(template))
        scfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
            "public_url": standin_url,
            "github": {"api_url": ghes_srv.url + "/api/v3", "web_url": ghes_srv.url},
            "gate": {"url": gate_srv.url, "visibility_timeout": 10, "poll_interval": 0.01,
                     "template_path": str(tpath)},
            "kube": {"kubeconfig": str(kc)},
            "http": {"timeout": 5, "retries": 2, "backoff": 0.01},
            "reconcile_interval": 0.05,
            "release_timeout": 300,
        })
        with BackgroundGhes(create_app(scfg), port=standin_port), \
                GhesAdmin(ghes_srv.url, token="ghp_admin_standin_0001") as admin, \
                httpx.Client(base_url=standin_url, timeout=10) as http:
            admin.set_app_webhook(301, standin_url + "/github/webhook")
            path = "manifests/rollout.yaml"
            text = (EXAMPLES / "config/ghes/repos/acme/release-app" / path).read_text()
            admin.create_branch("acme", "release-app", "feature")
            admin.commit_files("acme", "release-app",
                               {path: text.replace('revision: "1"', 'revision: "2"')},
                               branch="feature", message="Roll out revision 2")
            pr = admin.open_pr("acme", "release-app", head="feature", title="Revision 2")
            admin.merge_pr("acme", "release-app", pr["number"])

            rel = _wait(lambda: (http.get("/releases").json()["releases"] or [None])[0],
                        "a release")
            rid = rel["id"]

            def state() -> dict[str, Any]:
                return dict(http.get(f"/releases/{rid}").json())

            try:
                _wait(lambda: state()["state"] in ("deploying", "failed"), "deploying", 20)
            except AssertionError:
                print(json.dumps(state())[:4000])
                raise
            done = _wait(lambda: (lambda r: r if r["state"] in ("deploying", "failed",
                                                                 "rolled_out")
                                  and (r.get("execution") or {}).get("status") ==
                                  "SUCCEEDED" else (r if r["state"] == "failed" else None))(
                state()), "execution SUCCEEDED at the stand-in", timeout=20)
            assert done["state"] != "failed", done.get("reason")
            kinds = [e["kind"] for e in done["timeline"]]
            for kind in ("gate.saved", "gate.triggered", "spinnaker.webhook_stage",
                         "spinnaker.echo"):
                assert kind in kinds, (kind, kinds)
            states = [e["to"] for e in done["timeline"] if e["kind"] == "state"]
            assert states[:5] == ["received", "pipeline_ready", "triggered",
                                  "webhook_stage_called", "deploying"]
            # The emulator ran the stand-in's template for real: both accounts deployed.
            ex_id = done["execution"]["id"]
            ex = httpx.get(f"{gate_srv.url}/pipelines/{ex_id}").json()
            assert ex["status"] == "SUCCEEDED"
            assert {a for a, _ in deployer.applied_log} == {"target-a", "target-b"}
            rollouts = [o for a, o in deployer.applied_log if o["kind"] == "Rollout"]
            assert rollouts and all(o["metadata"]["annotations"]["moniker.spinnaker.io/"
                                                                 "application"] ==
                                    "release-app" for o in rollouts)
            assert all(o["metadata"]["namespace"] == "release-app" for o in rollouts)
            hook = [s for s in ex["stages"] if s["type"] == "webhook"][0]
            assert hook["context"]["webhook"]["statusCodeValue"] == 200
            assert hook["context"]["payload"]["releaseId"] == rid
            # The checkPreconditions gate between the webhook and the deploys: one synthetic
            # stage per precondition, both true on the stand-in's answer.
            gate = next(s for s in ex["stages"] if s["refId"] == "gate")
            assert gate["status"] == "SUCCEEDED" and gate["tasks"] == []
            checks = [s for s in ex["stages"] if s.get("parentStageId") == gate["id"]]
            assert [c["refId"] for c in checks] == ["gate<1", "gate<2"]
            assert all(c["context"]["context"]["expressionResult"] == "true" for c in checks)


def test_template_name_with_colon_is_rejected() -> None:
    """A template name with a colon: Gate answers 200 with a TERMINAL task (as real Spinnaker)."""
    from spinnaker.harness import running

    template = json.loads((EXAMPLES / "template.json").read_text())
    template["metadata"]["name"] = "Stand-in release: webhook then deploy"
    with running(scale=0.01) as h:
        task = h.gate.post("/v2/pipelineTemplates/create", json=template).json()
    assert task["status"] == "TERMINAL"
    exc = next(v["value"] for v in task["variables"] if v["key"] == "exception")
    assert "Illegal template name" in exc["details"]["errors"][0]
