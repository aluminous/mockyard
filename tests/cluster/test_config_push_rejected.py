"""`mockyard config push` when the GHES emulator rejects the pushed config (a seed bundle that
is not a bundle, a YAML error, a missing App key): the emulator keeps the last good config and
says so in `config-status/ghes`, which control's `/__admin/reconcile` returns.

The command must say so and exit non-zero (a component that did not answer, `failed`, was
already reported); `mockyard wire` asks control too and reports the same.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from mockyard.cli import app
from mockyard.cluster.emulators import rejected_config
from mockyard.cluster.wiring import WiringReport

REJECTED: dict[str, Any] = {
    "changed": True, "source": "config", "dest": "share/config",
    "reconcile": {  # the body of control's POST /__admin/reconcile (serve/control.py)
        "control": None,
        "failed": {},
        "components": {"ghes": {"component": "ghes", "generation": "1", "sections": {
            "ghes": {"status": "rejected", "path": "ghes.yaml", "hash": "x",
                     "error": "ValueError: repository acme/svc: seed bundle "
                              "/mockyard/share/config/ghes/bundles/svc.bundle is not a git "
                              "bundle (v2 or v3)"},
            "ghes-seeds": {"status": "rejected", "path": "ghes", "hash": "y",
                           "error": "ValueError: repository acme/svc: seed bundle ..."},
        }}},
    },
}


class FakeEnv:
    last_timings = None

    name = "demo"

    def push_config(self, *, reconcile: bool = True) -> dict[str, Any]:
        return {**REJECTED, "rejected": rejected_config(REJECTED["reconcile"])}

    def wire(self) -> WiringReport:
        return WiringReport(config_rejected=rejected_config(REJECTED["reconcile"]))


def test_config_push_reports_a_rejected_ghes_config(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(app, "_environment", lambda args: FakeEnv())
    args = argparse.Namespace(config_command="push", no_reconcile=False, json=False,
                              timings=False)
    rc = app.cmd_config(args)
    out = capsys.readouterr()
    assert rc != 0
    assert "not a git bundle" in out.out + out.err
    assert "reconciled" not in out.out


def test_config_push_json_carries_the_rejection(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(app, "_environment", lambda args: FakeEnv())
    args = argparse.Namespace(config_command="push", no_reconcile=False, json=True,
                              timings=False)
    assert app.cmd_config(args) == 1
    assert "not a git bundle" in json.loads(capsys.readouterr().out)["rejected"][0]


def test_wire_reports_a_rejected_config_and_fails(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(app, "_environment", lambda args: FakeEnv())
    args = argparse.Namespace(json=False, timings=False)
    assert app.cmd_wire(args) == 1
    err = capsys.readouterr().err
    assert "keeps its last good config" in err and "not a git bundle" in err


def test_rejected_config_lines() -> None:
    lines = rejected_config(REJECTED["reconcile"])
    assert len(lines) == 2 and lines[0].startswith("ghes (ghes): ValueError: repository acme/svc")
    assert rejected_config({"control": None, "components": {"ghes": {"sections": {
        "ghes": {"status": "applied"}, "ghes-seeds": None}}}, "failed": {}}) == []
    assert rejected_config({"error": "no route"}) == []
    same = {"components": {"ghes": {"sections": {
        "ghes": {"status": "rejected", "error": "E"},
        "ghes-seeds": {"status": "rejected", "error": "E"}}}}}
    assert rejected_config(same) == ["ghes (ghes, ghes-seeds): E"]


def test_wire_asks_control_and_collects_the_rejection(tmp_path: Path) -> None:
    from fakes import REPO, FakeRunner

    from mockyard.cluster.environment import Environment

    runner = FakeRunner()
    env = Environment.load(REPO / "examples" / "jenkins" / "project" / "mockyard.yaml",
                           workspace=tmp_path / "ws", runner=runner)
    assert env.reconcile_emulator_config() == []  # nothing mirrored, no cluster: no question
    env.layout.share_config.mkdir(parents=True)
    env.hub.kubeconfig.parent.mkdir(parents=True, exist_ok=True)
    env.hub.kubeconfig.write_text("")
    runner.on("create", "--raw", stdout=REJECTED["reconcile"])
    assert env.reconcile_emulator_config() == rejected_config(REJECTED["reconcile"])
    assert "/__admin/reconcile" in runner.commands("create", "--raw")[0][-3]
    runner.on("create", "--raw", rc=1, stderr="no route")  # control unreachable: not a reject
    assert env.reconcile_emulator_config() == []


def test_up_fails_on_a_rejected_config(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`up` brings the environment up, then exits 1: it is not the one the config describes."""
    from mockyard.cluster.environment import UpResult

    class UpEnv(FakeEnv):
        clusters: dict[str, Any] = {}

        def up(self) -> UpResult:
            return UpResult(created=True, seconds=1.0, wiring=self.wire())

    monkeypatch.setattr(app.Environment, "load", lambda *a, **k: UpEnv())
    monkeypatch.setattr(app, "_timed_command", lambda args, env, fn: fn())
    args = argparse.Namespace(file=None, workspace=None, offline=False, bundle=None,
                              cache=None, json=False, timings=False)
    assert app.cmd_up(args) == 1
    out = capsys.readouterr()
    assert "environment demo created" in out.out
    assert "the environment is running" in out.err and "not a git bundle" in out.err
    args.json = True
    assert app.cmd_up(args) == 1
    assert "not a git bundle" in json.loads(capsys.readouterr().out)["config_rejected"][0]
