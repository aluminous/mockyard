"""Determinism, reset protocol, configuration and journal reporting."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import httpx
import pytest
import yaml

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesConfig, GhesEmulator
from mockyard_emulators.ghes.config import parse_config

from .conftest import CONFIG, Server


def seed_once(data: Path, config_dir: Path) -> dict[str, dict[str, str]]:
    async def run() -> dict[str, dict[str, str]]:
        runtime = ControlRuntime.create()
        emu = GhesEmulator(data_dir=data, sink=runtime.sink("ghes"), config_dir=config_dir)
        await emu.start()
        return emu.service.seeded_shas

    return asyncio.run(run())


def test_seeding_is_deterministic(tmp_path: Path) -> None:
    a = seed_once(tmp_path / "a", CONFIG)
    b = seed_once(tmp_path / "b", CONFIG)
    assert a == b
    assert set(a) == {"acme/app", "acme/secret", "acme/empty", "alice/notes"}
    assert a["acme/empty"] == {}
    assert a["acme/app"]["refs/heads/main"] == a["acme/app"]["refs/heads/develop"]
    assert set(a["alice/notes"]) == {"refs/heads/trunk"}


def test_reset_restores_seed_and_republishes(ghes: Server, admin) -> None:  # noqa: ANN001
    seeded = dict(ghes.emulator.service.seeded_shas["acme/app"])
    admin.commit_files("acme", "app", {"x.txt": "x"}, message="change")
    admin.create_repo("acme", "temp")
    with ghes.http() as http:
        http.delete("/api/v3/repos/acme/app/git/refs/heads/develop")
        http.get("/api/v3/repos/acme/app/pulls/1/comments")  # an unimplemented op: entity 1
    assert ghes.entity("ghes/unimplemented/1") is not None
    epoch = ghes.runtime.journal.bump_epoch().epoch
    admin.reset()
    assert ghes.emulator.service.seeded_shas["acme/app"] == seeded
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None and state["refs"] == seeded
    assert ghes.entity("ghes/repos/acme/temp") is None
    assert ghes.entity("ghes/unimplemented/1") is None  # new epoch starts empty
    paths = {r.path for r in ghes.runtime.store.snapshot("ghes/repos")[2]}
    assert paths == {
        "ghes/repos/acme/app", "ghes/repos/acme/secret", "ghes/repos/acme/empty",
        "ghes/repos/alice/notes",
    }
    records = ghes.runtime.store.snapshot("ghes/repos")[2]
    assert all(r.epoch == epoch for r in records)
    with ghes.http() as http:
        assert http.get("/api/v3/repos/acme/temp").status_code == 404
        repo = http.get("/api/v3/repos/acme/app").json()
        assert repo["id"] == 1
        new = http.post("/api/v3/orgs/acme/repos", json={"name": "again"}).json()
        assert new["id"] == 5  # ids continue from the seeded ones, deterministically
        http.get("/api/v3/repos/acme/app/pulls/1/comments")
    assert ghes.entity("ghes/unimplemented/1") is not None


def test_repo_entity_snapshot(ghes: Server) -> None:
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None
    main = ghes.emulator.service.seeded_shas["acme/app"]["refs/heads/main"]
    assert state["full_name"] == "acme/app" and state["id"] == 1
    assert state["node_id"] == "MDEwOlJlcG9zaXRvcnkx"
    assert state["branches"] == {
        "develop": {"sha": main, "subject": "Initial commit"},
        "main": {"sha": main, "subject": "Initial commit"},
    }
    assert state["visibility"] == "public" and state["default_branch"] == "main"
    secret = ghes.entity("ghes/repos/acme/secret")
    assert secret is not None and secret["private"] is True


def test_config_status_entity(ghes: Server) -> None:
    status = ghes.entity("config-status/ghes")
    assert status is not None
    assert status["sections"]["ghes"]["status"] == "applied"
    assert status["sections"]["ghes-seeds"]["status"] == "applied"


def test_reconcile_applies_and_rejects(tmp_path: Path) -> None:
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)

    async def run() -> None:
        runtime = ControlRuntime.create()
        emu = GhesEmulator(data_dir=tmp_path / "data", sink=runtime.sink("ghes"),
                           config_dir=config)
        await emu.start()
        raw = yaml.safe_load((config / "ghes.yaml").read_text())
        raw["repositories"].append({"owner": "acme", "name": "added", "seed": "repos/acme/app"})
        (config / "ghes.yaml").write_text(yaml.safe_dump(raw))
        status = await emu.reconcile()
        assert status["sections"]["ghes"]["status"] == "applied"
        assert emu.service.store.get("acme", "added") is not None
        assert runtime.store.get("ghes/repos/acme/added") is not None
        (config / "ghes.yaml").write_text("users: []\nbogus: 1\n")
        status = await emu.reconcile()
        assert status["sections"]["ghes"]["status"] == "rejected"
        assert "bogus" in status["sections"]["ghes"]["error"]
        assert emu.service.store.get("acme", "added") is not None  # last good config kept
        rec = runtime.store.get("config-status/ghes")
        assert rec is not None and rec.state["sections"]["ghes"]["status"] == "rejected"
        (config / "ghes" / "repos" / "acme" / "app" / "NEW.md").write_text("new\n")
        raw["repositories"] = raw["repositories"][:1]
        raw["apps"] = []
        (config / "ghes.yaml").write_text(yaml.safe_dump(raw))
        status = await emu.reconcile()
        assert status["sections"]["ghes"]["status"] == "applied"
        assert [r.full_name for r in emu.service.store.all()] == ["acme/app"]
        git = emu.service.store.git(emu.service.store.all()[0])
        main = await git.ref_sha("refs/heads/main")
        assert main is not None and await git.entry_at(main, "NEW.md") is not None

    asyncio.run(run())


@pytest.mark.parametrize(
    "raw, message",
    [
        ({"users": [{"login": "a"}], "extra": 1}, "extra"),
        ({"repositories": [{"owner": "ghost", "name": "x"}]}, "unknown owner"),
        ({"users": [{"login": "a"}, {"login": "A"}]}, "duplicate login"),
        ({"repositories": [{"owner": "admin", "name": "x", "seed": "../etc"}]}, "relative path"),
        ({"apps": [{"id": 1, "slug": "bot", "owner": "mockyard", "nope": True}]}, "nope"),
        ({"apps": [{"id": 1, "slug": "bot", "owner": "admin"}]}, "neither an organization"),
        ({"apps": [{"id": 1, "slug": "bot", "owner": "mockyard", "events": ["stars"]}]},
         "unknown webhook events .'stars'.: not GitHub webhook event names"),
        ({"apps": [{"id": 1, "slug": "bot", "owner": "mockyard", "installations": [
            {"id": 2, "account": "admin", "repository_selection": "selected",
             "repositories": ["nope"]}]}]}, "unknown repository"),
    ],
)
def test_config_validation(raw: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_config(raw)


def test_config_defaults_and_apps_placeholder() -> None:
    cfg = parse_config(
        {"apps": [{"id": 7, "slug": "ci", "owner": "mockyard", "events": ["push"],
                   "installations": [{"id": 70, "account": "admin"}]}]}
    )
    assert isinstance(cfg, GhesConfig)
    assert cfg.users[0].login == "admin" and cfg.version == "3.16.0"
    assert cfg.apps[0].installations[0].repository_selection == "all"


def test_app_events_the_emulator_never_sends_are_accepted_and_reported(tmp_path: Path) -> None:
    """prgate: `events: [..., pull_request_review]` (as in the real App definition) rejected
    the whole config, and `serve all` exited."""
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)
    raw = yaml.safe_load((config / "ghes.yaml").read_text())
    raw["apps"][0]["events"] += ["pull_request_review_comment", "ping"]
    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))

    async def run() -> None:
        runtime = ControlRuntime.create()
        emu = GhesEmulator(data_dir=tmp_path / "data", sink=runtime.sink("ghes"),
                           config_dir=config)
        await emu.start()
        rec = runtime.store.get("config-status/ghes")
        assert rec is not None
        section = rec.state["sections"]["ghes"]
        assert section["status"] == "applied", section
        assert section["detail"]["events_never_sent"] == {
            "ci-bot": ["pull_request_review_comment"]}
        assert emu.events_never_sent == {"ci-bot": ["pull_request_review_comment"]}

    asyncio.run(run())


def test_explicit_config_without_config_dir(tmp_path: Path) -> None:
    async def run() -> None:
        runtime = ControlRuntime.create()
        cfg = parse_config({"users": [{"login": "solo", "tokens": ["tok-solo"]}],
                            "repositories": [{"owner": "solo", "name": "r"}]})
        emu = GhesEmulator(data_dir=tmp_path / "d", sink=runtime.sink("ghes"), config=cfg)
        transport = httpx.ASGITransport(app=emu.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ghes.test") as http:
            r = await http.get("/api/v3/repos/solo/r", headers={"Authorization": "token tok-solo"})
            assert r.status_code == 200
            assert r.json()["clone_url"] == "http://ghes.test/solo/r.git"
            health = (await http.get("/__ghes/healthz")).json()
            assert health["ok"] and health["repositories"] == 1
            ops = (await http.get("/__ghes/operations")).json()
            assert ops["source"]["commit"] == "e4d3628fe92ed2f26be5dd782f82701ae914c2bd"

    asyncio.run(run())
