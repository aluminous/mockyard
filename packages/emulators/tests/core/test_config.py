from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from mockyard_emulators.core.client import InProcessEventSink
from mockyard_emulators.core.config import ConfigRegistry
from mockyard_emulators.core.journal import Journal
from mockyard_emulators.core.projector import project
from mockyard_emulators.core.store import StateStore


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


def test_content_hash_large_files_are_hashed_once_per_stat(tmp_path: Path, monkeypatch) -> None:
    import os

    from mockyard_emulators.core import config as cfg

    monkeypatch.setattr(cfg, "LARGE_FILE", 1024)
    monkeypatch.setattr(cfg, "_digests", {})
    seeds = tmp_path / "ghes"
    seeds.mkdir()
    big = seeds / "big.bundle"
    big.write_bytes(b"a" * 4096)
    small = seeds / "small.txt"
    small.write_bytes(b"x")
    opened: list[str] = []
    real_open = Path.open

    def spy(self: Path, *a: Any, **kw: Any) -> Any:
        if (a[0] if a else kw.get("mode", "r")) == "rb":
            opened.append(self.name)  # reads only (write_bytes opens too)
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", spy)
    first = cfg.content_hash(seeds)
    assert opened.count("big.bundle") == 1
    assert cfg.content_hash(seeds) == first and opened.count("big.bundle") == 1  # cached
    # Small files are always read in full: an in-place edit with the same size and mtime is
    # still seen.
    st = small.stat()
    small.write_bytes(b"y")
    os.utime(small, ns=(st.st_atime_ns, st.st_mtime_ns))
    second = cfg.content_hash(seeds)
    assert second != first
    # A large file replaced by rename (how config sync writes) is re-read: new inode.
    tmp = seeds / ".big.tmp"
    tmp.write_bytes(b"b" * 4096)
    os.replace(tmp, big)
    third = cfg.content_hash(seeds)
    assert third != second and opened.count("big.bundle") == 2
    # Same for a size change in place.
    big.write_bytes(b"b" * 4097)
    assert cfg.content_hash(seeds) != third and opened.count("big.bundle") == 3
    # A single large file (a section that is a file) uses the same cache.
    assert cfg.content_hash(big) == cfg.content_hash(big)
    assert opened.count("big.bundle") == 3
