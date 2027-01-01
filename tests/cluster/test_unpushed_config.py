"""`Environment.unpushed_config`: what a cluster test session checks before it starts."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fakes import FakeRunner

from mockyard.cluster import Environment, emulators, ghes_sources
from mockyard_emulators.ghes.config import source_bundle_rel


@pytest.fixture
def env(tmp_path: Path) -> Environment:
    seed = tmp_path / "config" / "seeds" / "app"
    (seed / "src").mkdir(parents=True)
    (seed / "src" / "a.py").write_text("one\n")
    (seed / "run.sh").write_text("#!/bin/sh\n")
    (tmp_path / "config" / "ghes.yaml").write_text("users: [{login: admin}]\n")
    (tmp_path / "ci" / "jobs").mkdir(parents=True)
    (tmp_path / "ci" / "jobs" / "app.groovy").write_text("job('app')\n")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "TOKEN").write_text("t\n")
    topo = tmp_path / "mockyard.yaml"
    topo.write_text("schema: 1\nname: dirty\nclusters:\n  hub: {roles: [hub]}\n"
                    "emulators: {config: config}\njenkins: {config: ci, secrets: keys}\n")
    return Environment.load(topo, workspace=tmp_path, runner=FakeRunner())


def push(env: Environment) -> None:
    env.sync_emulator_config()
    env.sync_jenkins_config()


def test_files_mockyard_generates_do_not_count(
        env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    topo = tmp_path / "mockyard.yaml"
    topo.write_text(topo.read_text() + "spinnaker: {accounts: {prod-a: hub}}\n")
    env = Environment.load(topo, workspace=tmp_path, runner=FakeRunner())
    bundle = tmp_path / "x.bundle"
    bundle.write_text("bundle\n")
    generated = {"ghes/" + source_bundle_rel("acme", "app"): bundle}
    monkeypatch.setattr(ghes_sources, "generated_files", lambda env, fetch: generated)
    push(env)
    assert (env.layout.share_config / "spinnaker" / "accounts.yaml").is_file()
    assert (env.layout.share_config / "ghes/source-bundles/acme/app.bundle").is_file()
    assert env.unpushed_config() == []
    generated["other/new.yaml"] = bundle  # a new kind has to be listed in GENERATED
    with pytest.raises(AssertionError, match="add it to GENERATED"):
        env.sync_emulator_config()


def test_only_changes_since_the_last_push_are_reported(env: Environment, tmp_path: Path) -> None:
    assert "ghes.yaml" in env.unpushed_config()  # never pushed
    push(env)
    assert env.unpushed_config() == []
    seed = tmp_path / "config" / "seeds" / "app"
    (seed / "src" / "a.py").write_text("two\n")  # the same size
    (seed / "run.sh").chmod(0o755)
    (seed / "new.txt").write_text("")
    (tmp_path / "ci" / "jobs" / "app.groovy").unlink()
    (tmp_path / "keys" / "TOKEN").write_text("u\n")
    before = {p: p.read_bytes() for p in env.layout.share.rglob("*") if p.is_file()}
    assert sorted(env.unpushed_config()) == [
        "jenkins: jobs/app.groovy", "jenkins: secrets/TOKEN", "seeds/app/new.txt",
        "seeds/app/run.sh", "seeds/app/src/a.py"]
    assert before == {p: p.read_bytes() for p in env.layout.share.rglob("*") if p.is_file()}
    push(env)
    assert env.unpushed_config() == []


def test_a_file_with_an_old_mtime_counts_and_an_unchanged_one_does_not(
        env: Environment, tmp_path: Path) -> None:
    push(env)
    a = tmp_path / "config" / "seeds" / "app" / "src" / "a.py"
    a.write_text("one\n")  # saved again, nothing changed
    assert env.unpushed_config() == []
    a.write_text("two\n")
    os.utime(a, (1, 1))  # as `mv` or `cp -p` of an older file
    assert env.unpushed_config() == ["seeds/app/src/a.py"]


def test_a_folder_renamed_into_place_counts(env: Environment, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "src").mkdir(parents=True)
    (other / "src" / "a.py").write_text("two\n")
    (other / "run.sh").write_text("#!/bin/sh\n")
    push(env)  # everything in `other` is older than this
    app = tmp_path / "config" / "seeds" / "app"
    app.rename(tmp_path / "old")
    other.rename(app)
    assert env.unpushed_config() == ["seeds/app/src/a.py"]


def test_untouched_files_are_not_read_and_a_slow_comparison_stops(
        env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture) -> None:
    push(env)
    read: list[str] = []
    same = emulators._same
    monkeypatch.setattr(emulators, "_same", lambda a, b: read.append(b.name) or same(a, b))
    share, config = env.layout.share_config, tmp_path / "config"
    assert emulators.unsynced(config, share) == [] and read == []
    (config / "new").write_text("")  # touches the folder
    assert emulators.unsynced(config, share, budget=0) == ["new"] and read == []
    assert "3 of 4 files were not compared" in caplog.text
    caplog.clear()
    assert emulators.unsynced(config, share) == ["new"] and not caplog.records
    assert sorted(read) == ["a.py", "ghes.yaml", "run.sh"]
