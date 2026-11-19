"""`up` after an `up` that failed once the nodes were recorded: `env.json` says it did not
finish, and the next `up` runs the remaining steps instead of only re-wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import EXAMPLES, FakeRunner

from mockyard.cluster.environment import Environment
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.registry import EnvRecord, load_record, save_record
from mockyard.cluster.wiring import WiringReport

STEPS = ("sync_emulator_config", "check_components", "prefetch", "check_wiring",
         "check_local_images", "dev_restore_stale", "dev_reassert", "ensure_registry", "canary",
         "apply_egress", "prune_node_image_blobs", "wire_spinnaker_accounts")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Environment:
    monkeypatch.setattr(HubMixin, "emulator_build",
                        lambda self: SimpleNamespace(name="localhost/mockyard/emulators:1"))
    return Environment.load(EXAMPLES / "hub-emulators.yaml", workspace=tmp_path,
                            runner=FakeRunner())


def steps(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []
    for name in STEPS:
        monkeypatch.setattr(Environment, name,
                            lambda self, *_a, name=name, **_k: seen.append(name) or [])
    monkeypatch.setattr(Environment, "_existing_state", lambda self: "running")
    monkeypatch.setattr(Environment, "_apply_dns", lambda self: seen.append("dns") or ["x"])
    monkeypatch.setattr(Environment, "install_components",
                        lambda self, only=None: seen.append(("install", only)))
    monkeypatch.setattr(Environment, "_wire", lambda self: seen.append("wire") or WiringReport())
    return seen


def record(env: Environment, *, complete: bool) -> None:
    save_record(env.layout.env_json, EnvRecord(
        node_config=1, name=env.name, topology_path=None, topology_hash=env.topology_hash,
        provider="podman", network=env.network, created_at=datetime.now(UTC), clusters={},
        complete=complete))


def test_up_finishes_what_an_interrupted_up_did_not(env: Environment,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    record(env, complete=False)
    seen = steps(monkeypatch)
    result = env.up()
    assert not result.created
    after_canary = seen[seen.index("canary") + 1:]
    assert after_canary == ["dns", "apply_egress", "prune_node_image_blobs",
                            "wire_spinnaker_accounts", ("install", None), "wire", "dev_reassert"]
    assert result.wiring.dns_changed == ["x"]
    rec = env.record()
    assert rec is not None and rec.complete
    seen.clear()
    env.up()  # complete now: only the re-applied hub components
    assert ("install", ["emulators"]) in seen and ("install", None) not in seen


def test_complete_environment_only_reapplies(env: Environment,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    record(env, complete=True)
    seen = steps(monkeypatch)
    env.up()
    assert ("install", ["emulators"]) in seen and "prune_node_image_blobs" not in seen


def test_a_record_from_before_the_field_counts_as_complete(env: Environment) -> None:
    record(env, complete=True)
    data = json.loads(env.layout.env_json.read_text())
    del data["complete"]
    env.layout.env_json.write_text(json.dumps(data))
    rec = load_record(env.layout.env_json)
    assert rec is not None and rec.complete


def test_the_record_written_during_up_is_incomplete_and_status_says_so(
        env: Environment) -> None:
    runner = env.runner
    assert isinstance(runner, FakeRunner)
    env._write_record({})
    rec = env.record()
    assert rec is not None and not rec.complete
    runner.on("ps", stdout=json.dumps([
        {"Names": [h.node_name], "State": "running", "Networks": [env.network],
         "Labels": {"io.x-k8s.kind.cluster": h.name}} for h in env.clusters.values()]))
    st = env.status(probes=False)
    assert not st.complete and not st.healthy
    assert any("did not finish" in p for p in st.problems())
    assert st.hint and "run `mockyard up` again" in st.hint
