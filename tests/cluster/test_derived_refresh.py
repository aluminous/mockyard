"""`wire` (and `up` on a running environment) follow a changed derived image: the emulator image
tag hashes Mockyard's own source, so after a code change the new image is built, the registry
proxy is given its tag, and its workloads are rolled (the nodes pull it through the proxy)
before the wiring re-renders `hub_setup` with it."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import EXAMPLES, FakeRunner

from mockyard.cluster.environment import Environment
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.registry import EnvRecord, save_record
from mockyard.cluster.wiring import WiringReport


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Environment:
    tag = {"name": "localhost/mockyard/emulators:0.0.1-new"}
    monkeypatch.setattr(HubMixin, "emulator_build",
                        lambda self: SimpleNamespace(name=tag["name"]))
    e = Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path,
                         runner=FakeRunner())
    e._tag = tag  # type: ignore[attr-defined]
    return e


def record(env: Environment, derived: dict[str, str] | None) -> None:
    rec = EnvRecord(node_config=1, name=env.name, topology_path=None,
                    topology_hash=env.topology_hash,
                    provider="podman", network=env.network, created_at=datetime.now(UTC),
                    clusters={})
    if derived is not None:
        rec = rec.model_copy(update={"derived_images": derived})
    save_record(env.layout.env_json, rec)


def calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []
    monkeypatch.setattr(Environment, "wire_spinnaker_accounts",
                        lambda self: seen.append("spinnaker accounts") or [])
    monkeypatch.setattr(Environment, "install_components",
                        lambda self, only=None: seen.append(("install", only)))
    monkeypatch.setattr(Environment, "_wire", lambda self: seen.append("wire") or WiringReport())
    monkeypatch.setattr(Environment, "ensure_registry", lambda self: seen.append("registry"))
    monkeypatch.setattr(Environment, "canary", lambda self: None)
    monkeypatch.setattr(Environment, "check_local_images", lambda self: None)
    return seen


def test_no_record_means_nothing_to_compare(env: Environment) -> None:
    assert env.derived_changes() == {}


def test_a_changed_emulator_tag_is_served_then_rolled_before_wiring(
        env: Environment, monkeypatch: pytest.MonkeyPatch) -> None:
    record(env, {"emulators": "localhost/mockyard/emulators:0.0.1-old"})
    assert env.derived_changes() == {"emulators": ("localhost/mockyard/emulators:0.0.1-old",
                                                   "localhost/mockyard/emulators:0.0.1-new")}
    seen = calls(monkeypatch)
    env.wire()
    # The proxy's config names the new tag before the pods that run it are rolled.
    assert seen == ["registry", "spinnaker accounts", ("install", ["emulators"]), "wire"]
    rec = env.record()
    assert rec is not None and rec.derived_images == {
        "emulators": "localhost/mockyard/emulators:0.0.1-new"}
    run = env.last_timings
    assert run is not None
    [refresh] = run.recorder.find("derived images refresh")
    assert "0.0.1-new" in refresh.detail["changed"]
    seen.clear()
    env.wire()  # recorded now: nothing to refresh
    assert seen == ["registry", "wire"]


def test_an_unchanged_tag_only_wires(env: Environment, monkeypatch: pytest.MonkeyPatch) -> None:
    record(env, {"emulators": "localhost/mockyard/emulators:0.0.1-new"})
    seen = calls(monkeypatch)
    env.wire()
    assert seen == ["registry", "wire"]


def test_an_environment_recorded_without_tags_is_refreshed_once(
        env: Environment, monkeypatch: pytest.MonkeyPatch) -> None:
    record(env, None)
    assert env.derived_changes() == {"emulators": ("", "localhost/mockyard/emulators:0.0.1-new")}
    seen = calls(monkeypatch)
    env.wire()
    assert ("install", ["emulators"]) in seen
    assert env.derived_changes() == {}
