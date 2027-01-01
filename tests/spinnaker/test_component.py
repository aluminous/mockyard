"""The serve component, the ``yard.spinnaker`` facade and the CLI entry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mockyard.runtime.app import ControlRuntime
from mockyard.serve.components import COMPONENTS, ComponentContext, component_spec
from mockyard.testing.facades import Spinnaker, SpinnakerError

from .harness import FIX, exchange, running


def test_component_registry_entry() -> None:
    spec = component_spec("spinnaker")
    assert spec.port_offset == 3 and spec.health_path == "/__spinnaker/healthz"
    assert spec.needs == ("config",) and spec.config_sections == ("spinnaker",)
    assert list(COMPONENTS)[:3] == ["ghes", "mocks", "spinnaker"]


def test_component_lifecycle(tmp_path: Path) -> None:
    cfg = tmp_path / "config" / "spinnaker"
    (cfg / "templates").mkdir(parents=True)
    tpl = exchange("gate-api/14-template-create.json")["request"]["body"]
    (cfg / "templates" / "ref.json").write_text(json.dumps(tpl))
    (cfg / "spinnaker.yaml").write_text("timing: {scale: 0.01}\n")
    runtime = ControlRuntime.create()
    ctx = ComponentContext(name="spinnaker", sink=runtime.sink("spinnaker"),
                           data_dir=tmp_path / "data", config_dir=tmp_path / "config",
                           config_poll=None)

    async def scenario() -> None:
        comp = component_spec("spinnaker").build(ctx)
        await comp.start()
        assert comp.health()["healthy"] and comp.health()["templates"] == 1
        assert await comp.reset() == {"deleted": [], "errors": []}
        assert (await comp.publish_baseline())["templates"] == 1
        status = await comp.reconcile()
        assert "sections" in status
        assert comp.hostnames() == ["gate", "spinnaker"]
        await comp.stop()

    asyncio.run(scenario())
    assert runtime.store.get("spinnaker/templates/golden-reference") is not None
    assert runtime.store.get("config-status/spinnaker") is not None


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
