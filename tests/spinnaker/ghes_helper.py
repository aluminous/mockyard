"""The in-process GHES emulator holding the github-artifact scenario's manifest, with a
recorder of the requests the Spinnaker emulator sends to it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from mockyard.ghes import GhesEmulator
from mockyard.ghes.cli import BackgroundGhes, build_local_app
from mockyard.ghes.client import GhesAdmin
from mockyard.runtime.app import ControlRuntime

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "fixtures" / "ghes" / "config"
ADMIN = "ghp_admin_token_0001"
ALICE = "ghp_alice_token_0002"


@contextmanager
def ghes_with_manifest(tmp: Path, recorded: dict[str, Any]
                       ) -> Iterator[tuple[str, str, list[dict[str, Any]], str]]:
    """Yield ``(base url, token, seen requests, commit sha)``; the repository ``acme/empty``
    holds ``manifests/rollout.yaml`` as Clouddriver fetched it in the recording."""
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=tmp / "ghes-data", sink=runtime.sink("ghes"),
                            config_dir=CONFIG)
    inner = build_local_app(runtime, emulator)
    seen: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and (scope["path"].startswith("/api/v3/repos/acme/")
                                        or scope["path"].startswith("/raw/acme/")):
            headers = [(k.decode(), v.decode()) for k, v in scope["headers"]]
            seen.append({"method": scope["method"], "path": scope["path"],
                         "repo": "acme/empty",
                         "header_names": [_case(k) for k, _ in headers],
                         "headers": {_case(k): v for k, v in headers}})
        await inner(scope, receive, send)

    manifests = (recorded["stages"][0].get("outputs") or {}).get("manifests") \
        or recorded["stages"][0]["context"]["manifests"]
    text = yaml.safe_dump_all(manifests, sort_keys=False)
    with BackgroundGhes(app) as srv, GhesAdmin(srv.url, token=ADMIN) as admin:
        result = admin.commit_files("acme", "empty", {"manifests/rollout.yaml": text},
                                    message="manifest")
        sha = getattr(result, "sha", None) or getattr(result, "commit", None) or \
            admin.branch_sha("acme", "empty", "main")
        seen.clear()
        yield srv.url, ALICE, seen, str(sha)


def _case(name: str) -> str:
    """Header names as OkHttp sends them (``Accept-Encoding``) from ASGI's lower case."""
    special = {"user-agent": "User-Agent", "accept-encoding": "Accept-Encoding"}
    return special.get(name, "-".join(p.capitalize() for p in name.split("-")))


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
