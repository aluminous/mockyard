"""GHES `source:` repositories through the topology: inventory, lock, generated bundles, the
emulator seeded from them, a new baseline after a lock update, `config export`."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from fakes import FakeRunner

from mockyard.cluster.bundles import resolve_git_sources
from mockyard.cluster.environment import Environment
from mockyard.core.errors import MockyardError
from mockyard.fetch.lock import Lock, LockReport
from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin

BUNDLE = "ghes/source-bundles/acme/templates.bundle"
TOKEN = "ghp_sources_admin"


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("MOCKYARD_OFFLINE", raising=False)
    monkeypatch.delenv("MOCKYARD_CACHE", raising=False)


def git(*args: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@x.test",
           "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@x.test"}
    res = subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, env=env,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def commit(work: Path, text: str) -> str:
    (work / "f.txt").write_text(text)
    git("add", "f.txt", cwd=work)
    git("commit", "-q", "-m", text.strip(), cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def ls_remote(url: str) -> dict[str, str]:
    out = subprocess.run(["git", "ls-remote", url], capture_output=True, text=True,
                         check=True, timeout=60).stdout
    return {n: s for s, n in (line.split("\t") for line in out.splitlines()) if n != "HEAD"}


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Environment, Path, Path]:
    up = tmp_path / "upstream"
    up.mkdir()
    git("init", "-q", cwd=up)
    commit(up, "one\n")
    commit(up, "two\n")
    git("tag", "-a", "v1.0.0", "-m", "v1", cwd=up)
    git("branch", "release/1.x", cwd=up)
    git("branch", "scratch", cwd=up)
    commit(up, "three\n")
    config = tmp_path / "config"
    config.mkdir()
    (config / "ghes.yaml").write_text(yaml.safe_dump({
        "users": [{"login": "admin", "site_admin": True, "tokens": [TOKEN]}],
        "organizations": [{"login": "acme"}],
        "repositories": [{
            "owner": "acme", "name": "templates", "default_branch": "main",
            "source": "../upstream",
            "refs": {"branches": ["main", "release/.*"], "tags": [r"v\d+\.\d+\.\d+"]},
        }],
    }))
    topo = tmp_path / "mockyard.yaml"
    topo.write_text("schema: 1\nname: gsx\nclusters:\n  hub: {roles: [hub]}\n"
                    "emulators: {config: config}\n")
    env = Environment.load(topo, workspace=tmp_path, runner=FakeRunner())
    env._node_platform = "linux/arm64"
    return env, up, config


def lock_update(env: Environment) -> LockReport:
    report = LockReport()
    env._inventory = None
    git_entries = resolve_git_sources(env, env.inventory().lock.git, report)
    env.lock = Lock(git=git_entries)
    return report


def test_inventory_lock_and_generated_bundle(setup) -> None:
    env, up, config = setup
    inv = env.inventory()
    assert [g.label for g in inv.lock.git] == ["git acme/templates"]
    assert inv.counts()["git"] == 1 and "git acme/templates" in inv.labels()
    with pytest.raises(MockyardError, match="not in the lock") as exc:
        env.sync_emulator_config()
    assert "mockyard lock update -f" in (exc.value.hint or "")
    report = lock_update(env)
    assert report.changed == ["git acme/templates: 2 branch(es), 1 tag(s) from ../upstream"]
    entry = env.lock.git_repo("acme/templates")
    assert entry is not None and entry.branches["main"] == git("rev-parse", "main", cwd=up)
    assert "scratch" not in entry.branches
    missing = [str(m) for m in env.missing_artifacts()]
    assert any(m.startswith("git acme/templates: not fetched") for m in missing)
    assert env.sync_emulator_config()
    bundle = env.layout.share_config / BUNDLE
    assert bundle.is_file() and not any(p.startswith(".") for p in BUNDLE.split("/"))
    assert not env.sync_emulator_config()  # same bytes: no new generation
    assert not [m for m in env.missing_artifacts() if m.artifact.startswith("git ")]
    # A changed ghes.yaml (other patterns) is not covered by the lock any more.
    data = yaml.safe_load((config / "ghes.yaml").read_text())
    data["repositories"][0]["refs"]["tags"] = []
    (config / "ghes.yaml").write_text(yaml.safe_dump(data))
    env._inventory = None
    with pytest.raises(MockyardError, match="other refs patterns"):
        env.sync_emulator_config()


def test_generated_path_must_not_exist_in_the_config_folder(setup) -> None:
    env, _, config = setup
    lock_update(env)
    (config / BUNDLE).parent.mkdir(parents=True)
    (config / BUNDLE).write_text("mine")
    with pytest.raises(MockyardError, match="source-bundles/acme/templates.bundle, which "
                       "Mockyard generates"):
        env.sync_emulator_config()


def test_topology_check_sync_never_fetches(setup) -> None:
    env, _, _ = setup
    lock_update(env)
    env.sync_emulator_config(fetch_sources=False)
    assert not (env.layout.share_config / BUNDLE).exists()
    assert not env._fetcher.cache.git_dir.exists()


def test_emulator_seeds_the_locked_refs_and_a_lock_update_is_a_new_baseline(setup) -> None:
    env, up, _ = setup
    lock_update(env)
    env.sync_emulator_config()
    locked = env.lock.git_repo("acme/templates").all_refs()
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=env.workspace / "data", sink=runtime.sink("ghes"),
                            config_dir=env.layout.share_config)
    srv = BackgroundGhes(build_local_app(runtime, emulator))
    with srv:
        url = f"http://admin:{TOKEN}@127.0.0.1:{srv.port}/acme/templates.git"
        refs = ls_remote(url)
        assert {k: v for k, v in refs.items() if not k.endswith("^{}")} == locked
        # A force-push upstream changes nothing: the cache holds the locked state.
        git("reset", "-q", "--hard", "HEAD~1", cwd=up)
        new_main = commit(up, "rewritten\n")
        git("tag", "v1.1.0", cwd=up)
        assert not env.sync_emulator_config()
        # `lock update` + config push: the new state, a new baseline.
        report = lock_update(env)
        assert any("refs/heads/main" in c and new_main in c for c in report.changed)
        assert env.sync_emulator_config()
        with GhesAdmin(srv.url, token=TOKEN) as admin:
            admin.reconcile()
        refs = ls_remote(url)
        assert refs["refs/heads/main"] == new_main and "refs/tags/v1.1.0" in refs
        assert emulator.service.seeded_shas["acme/templates"]["refs/heads/main"] == new_main


def test_missing_bundle_rejects_the_config_with_the_command(setup, tmp_path: Path) -> None:
    import asyncio

    _, _, config = setup
    emulator = GhesEmulator(data_dir=tmp_path / "d", sink=ControlRuntime.create().sink("ghes"),
                            config_dir=config)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(emulator.start())
    msg = str(exc.value)
    assert "acme/templates" in msg and "ghes/source-bundles/acme/templates.bundle" in msg
    assert "mockyard config export" in msg and "mockyard config push" in msg


def test_config_export(setup, tmp_path: Path) -> None:
    env, _, _ = setup
    lock_update(env)
    out = tmp_path / "exported"
    res = env.export_config(out)
    assert res["changed"] and res["generated"] == [BUNDLE]
    assert (out / BUNDLE).is_file() and (out / "ghes.yaml").is_file()
    assert not env.export_config(out)["changed"]
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("x")
    with pytest.raises(MockyardError, match="was not written by `mockyard config export`"):
        env.export_config(foreign)
