"""The Spinnaker emulator with the rest of Mockyard: the serve registry and ``yard.spinnaker``.
The emulator's own tests are in packages/emulators/tests/spinnaker."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mockyard.serve.components import COMPONENTS, component_spec
from mockyard.testing.facades import Spinnaker, SpinnakerError
from mockyard_emulators.spinnaker.app import GHES_DEFAULT_URL
from mockyard_emulators.spinnaker.plugins import load_plugins
from mockyard_emulators.spinnaker.stages import builtin_registry
from spinnaker.harness import FIX, Harness, exchange, running
from spinnaker.test_stages2 import h, judgment_pipeline
from spinnaker.test_units import statuses, wait_stage

__all__ = ["h"]  # a fixture


def test_component_registry_entry() -> None:
    spec = component_spec("spinnaker")
    assert spec.port_offset == 3 and spec.health_path == "/__spinnaker/healthz"
    assert spec.needs == ("config",) and spec.config_sections == ("spinnaker",)
    assert list(COMPONENTS)[:3] == ["ghes", "mocks", "spinnaker"]
    assert component_spec("ghes").default_port() == int(GHES_DEFAULT_URL.rsplit(":", 1)[1])


def test_facade_end_to_end() -> None:
    with running(scale=0.01) as h:
        spin = Spinnaker(h.url)
        try:
            spin.ensure_application("refapp")
            spin.save_template(exchange("gate-api/14-template-create.json")["request"]["body"])
            pipe = h.rewrite(json.loads((FIX / "reference/pipeline-instance.json").read_text()))
            final = json.loads((FIX / "reference/run1-final.json").read_text())
            for stage in final["stages"]:
                if art := stage["context"].get("manifestArtifact"):
                    h.serve_manifests(art["reference"], stage["outputs"]["manifests"])
            cfg = spin.save_pipeline(pipe)
            assert cfg["id"]
            ex = spin.trigger("refapp", "ref-parallel", {"releaseId": "r-1"})
            done = spin.wait_for_execution("refapp", pipeline="ref-parallel",
                                           expected_status="SUCCEEDED", timeout=30)
            assert done.id == ex.id
            done.assert_stage("Notify callback", status="SUCCEEDED")
            assert len(done.stages(type="deployManifest")) == 2
            assert {r["account"] for r in done.applied()} == {"target-a", "target-b"}
            h.finish(done.id)  # the complete event follows the SUCCEEDED status
            assert {e["type"] for e in done.events()} >= {"orca:pipeline:complete"}
            try:
                done.assert_stage("Deploy to account A", status="TERMINAL")
            except SpinnakerError as exc:
                assert "SUCCEEDED" in str(exc)
            else:
                raise AssertionError("expected a SpinnakerError")
            assert spin.check({"stages": [{"refId": "1", "type": "runJob", "name": "x"}]})[
                "supported"] is False
            second = spin.trigger("refapp", "ref-parallel", {"releaseId": "r-2"})
            again = spin.wait_for_execution("refapp", pipeline="ref-parallel",
                                            excluding=[ex.id], timeout=30)
            assert again.id == second.id
        finally:
            spin.close()


def test_facade_skip_wait(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": "fskip", "stages": [
        wait_stage("1", "Long", waitTime=300)]})
    h.clock.limit = h.clock.now() + 5
    eid = h.trigger("refapp", "fskip", {"type": "manual", "user": "u", "parameters": {}})
    h.wait(lambda: spin.execution(eid).stage("Long")["status"] == "RUNNING", "running")
    ex = spin.skip_wait(eid, "Long")
    assert ex.stage("Long")["context"]["skipRemainingWait"] is True
    h.clock.limit = None
    assert spin.execution(eid).wait(timeout=30).status == "SUCCEEDED"


@pytest.mark.parametrize(("status", "kw", "want"), [
    ("continue", {}, ("SUCCEEDED", "SUCCEEDED", "SUCCEEDED")),
    ("stop", {}, ("TERMINAL", "TERMINAL", "NOT_STARTED")),
    ("stop", {"failPipeline": False}, ("SUCCEEDED", "STOPPED", "NOT_STARTED")),
])
def test_judgment_through_facade(h: Harness, status: str, kw: dict[str, Any],
                                 want: tuple[str, str, str]) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    judgment_pipeline(h, f"mj-{status}-{len(kw)}", **kw)
    eid = h.trigger("refapp", f"mj-{status}-{len(kw)}", {"type": "manual", "user": "u",
                                                        "parameters": {"release": "r9"}})
    waiting = spin.wait_for_judgment(eid, "Approve")
    assert waiting["context"]["instructions"] == "Release r9?"
    assert waiting["tasks"][0]["name"] == "waitForJudgment"
    # the state entity says who waits for what
    state = h.emu.store.executions[eid].summary()
    assert state["waitingForJudgment"][0]["stage"] == "Approve"
    assert state["waitingForJudgment"][0]["judgmentInputs"] == ["approve", "reject"]
    ex = spin.judge(eid, "Approve", status, input="approve" if status == "continue"
                    else "reject")
    assert ex.stage("Approve")["context"]["judgmentStatus"] == status
    ex = h.finish(eid)
    st = statuses(ex)
    assert (ex["status"], st["1"], st["2"]) == want
    assert h.emu.store.executions[eid].summary()["waitingForJudgment"] == []
    if status == "continue":
        assert ex["stages"][1]["outputs"] == {"j": "approve"}
    with pytest.raises(ValueError):
        spin.judge(eid, "Approve", "maybe")


def test_a_plugin_with_the_import_path_from_before_the_package(tmp_path: Path) -> None:
    """Projects' ``config/spinnaker/plugins/*.py`` import ``mockyard.spinnaker.plugins``."""
    (tmp_path / "old.py").write_text("from mockyard.spinnaker.plugins import override, stage\n"
                                     "@stage('oldStage')\nasync def run(ctx):\n    return {}\n")
    registry = builtin_registry()
    loaded = load_plugins(tmp_path, registry)
    assert "error" not in str(loaded) and registry.get("oldStage") is not None
