"""The in-process GHES emulator holding the github-artifact scenario's manifest, with a
recorder of the requests the Spinnaker emulator sends to it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin

ROOT = Path(__file__).resolve().parents[4]
CONFIG = ROOT / "fixtures" / "ghes" / "config"
ADMIN = "ghp_admin_token_0001"
ALICE = "ghp_alice_token_0002"


@contextmanager
def ghes_repo(tmp: Path, files: dict[str, str]) -> Iterator[tuple[str, str, str]]:
    """The GHES emulator with ``acme/empty`` holding ``files`` in one commit: yields
    ``(base url, git URL of the repository, commit sha)`` (git smart HTTP, public repo)."""
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=tmp / "ghes-data", sink=runtime.sink("ghes"),
                            config_dir=CONFIG)
    app = build_local_app(runtime, emulator)
    with BackgroundGhes(app) as srv, GhesAdmin(srv.url, token=ADMIN) as admin:
        admin.commit_files("acme", "empty", files, message="kustomize tree")
        sha = admin.branch_sha("acme", "empty", "main")
        yield srv.url, f"{srv.url}/acme/empty.git", str(sha)
