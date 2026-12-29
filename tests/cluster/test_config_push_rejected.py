"""`mockyard config push` when the GHES emulator rejects the pushed config (a seed bundle that
is not a bundle, a YAML error, a missing App key): the emulator keeps the last good config and
says so in `config-status/ghes`, which control's `/__admin/reconcile` returns.

Confirmed defect (expected failure): the command only looks at `failed` (a component that did
not answer), so a rejected section prints `reconciled` and exits 0; `mockyard wire` never asks
at all. The user sees a successful command and an unchanged emulator.
"""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from mockyard.cli import app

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

    def push_config(self, *, reconcile: bool = True) -> dict[str, Any]:
        return dict(REJECTED)


@pytest.mark.xfail(strict=True, reason="cmd_config reads only reconcile['failed']/['error']; "
                   "a rejected config section is reported as `reconciled`, exit 0")
def test_config_push_reports_a_rejected_ghes_config(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(app, "_environment", lambda args: FakeEnv())
    args = argparse.Namespace(config_command="push", no_reconcile=False, json=False,
                              timings=False)
    rc = app.cmd_config(args)
    out = capsys.readouterr()
    assert rc != 0
    assert "not a git bundle" in out.out + out.err
