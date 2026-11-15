from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from mockyard.runtime.client import InProcessEventSink
from mockyard.runtime.config import ConfigRegistry
from mockyard.runtime.journal import Journal
from mockyard.runtime.projector import project
from mockyard.runtime.store import StateStore


def test_reconcile_applies_rejects_and_reports(tmp_path: Path, journal: Journal) -> None:
    cfg = tmp_path / "config"
    (cfg / "spinnaker" / "templates").mkdir(parents=True)
    (cfg / "ghes.yaml").write_text("orgs: [acme]\n")
    (cfg / "spinnaker" / "templates" / "a.yaml").write_text("id: a\n")
    store = StateStore()
    journal.add_listener(store.apply)
    loaded: list[Any] = []

    def ghes_loader(path: Path) -> dict[str, Any]:
        doc = yaml.safe_load(path.read_text())
        if "orgs" not in doc:
            raise ValueError("orgs is required")
        loaded.append(doc)
        return {"orgs": len(doc["orgs"])}

    def templates_loader(path: Path) -> None:
        loaded.append(sorted(p.name for p in path.iterdir()))

    reg = ConfigRegistry(cfg, InProcessEventSink(journal, "ghes"), "ghes")
    reg.register("ghes", "ghes.yaml", ghes_loader)
    reg.register("templates", "spinnaker/templates/", templates_loader)

    status = reg.reconcile()
    assert status["sections"]["ghes"]["status"] == "applied"
    assert status["sections"]["ghes"]["detail"] == {"orgs": 1}
    assert status["sections"]["templates"]["status"] == "applied"
    assert len(loaded) == 2

    reg.reconcile()  # nothing changed: no loader calls, no event
    assert len(loaded) == 2 and journal.last_seq == 1

    (cfg / "ghes.yaml").write_text("users: []\n")
    status = reg.reconcile()
    assert status["sections"]["ghes"]["status"] == "rejected"
    assert "orgs is required" in status["sections"]["ghes"]["error"]
    assert len(loaded) == 2  # templates untouched

    (cfg / ".generation").write_text("2\n")  # forces a pass over every section
    reg.reconcile()
    assert len(loaded) == 3

    record = store.get("config-status/ghes")
    assert record is not None and record.state["sections"]["ghes"]["status"] == "rejected"
    state_dir = tmp_path / "state"
    project(state_dir, journal.read())
    doc = yaml.safe_load((state_dir / "config-status/ghes.yaml").read_text())
    assert (
        doc["component"] == "ghes"
        and doc["generation"] == "2"
        and doc["sections"]["templates"]["status"] == "applied"
    )
