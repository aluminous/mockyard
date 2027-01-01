"""The emulator as a serve component."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.core.component import ComponentContext
from mockyard_emulators.spinnaker.component import SpinnakerComponent

from .harness import exchange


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
        comp = SpinnakerComponent.build(ctx)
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
