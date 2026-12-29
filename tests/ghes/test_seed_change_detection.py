"""A changed GHES seed folder through the path `mockyard wire` / `config push` take: the config
folder is mirrored into `share/config` (`sync_config`), then the emulator reconciles.

The expected failures are confirmed defects (diagnosis of "a changed GHES seed is not picked up
by `mockyard wire`"): the mirror copies the change and bumps `.generation`, but the emulator's
change check (`GhesEmulator._fingerprint` -> `runtime.config.content_hash`) skips every path
with a hidden (`.`) part and ignores file modes, while the seeding itself (`repos._walk`) uses
both. The emulator then answers `{"unchanged": True}`, reported as `applied`, and keeps the old
baseline; a reset restores the old baseline too. Only a new emulator process (`down`/`up`) or
an unrelated visible change picks the edit up.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from mockyard.cluster.emulators import sync_config
from mockyard.ghes import GhesEmulator
from mockyard.runtime.app import ControlRuntime

GHES_YAML = """\
users: [{login: admin, site_admin: true}]
organizations: [{login: acme}]
repositories:
  - {owner: acme, name: app, seed: repos/acme/app}
  - {owner: acme, name: .github, seed: repos/acme/.github}
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "config"
    write(src / "ghes.yaml", GHES_YAML)
    app = src / "ghes" / "repos" / "acme" / "app"
    write(app / "README.md", "v1\n")
    write(app / "run.sh", "#!/bin/sh\n")
    write(app / ".gitignore", "v1\n")
    write(app / ".github" / "workflows" / "ci.yml", "v1\n")
    write(src / "ghes" / "repos" / "acme" / ".github" / "profile" / "README.md", "v1\n")
    return src


async def entry(emu: GhesEmulator, name: str, path: str) -> tuple[str, str] | None:
    """(mode, text) of `path` at the default branch of acme/<name>, or None."""
    repo = emu.service.store.get("acme", name)
    assert repo is not None
    git = emu.service.store.git(repo)
    sha = await git.ref_sha("refs/heads/main")
    assert sha is not None
    e = await git.entry_at(sha, path)
    return None if e is None else (e.mode, (await git.cat_blob(e.sha)).decode())


def edit_visible(src: Path) -> None:
    write(src / "ghes" / "repos" / "acme" / "app" / "README.md", "v2\n")


def edit_hidden_dir(src: Path) -> None:
    write(src / "ghes" / "repos" / "acme" / "app" / ".github" / "workflows" / "ci.yml", "v2\n")


def edit_dotfile(src: Path) -> None:
    write(src / "ghes" / "repos" / "acme" / "app" / ".gitignore", "v2\n")


def add_dotfile(src: Path) -> None:
    write(src / "ghes" / "repos" / "acme" / "app" / ".mergify.yml", "v2\n")


def delete_dotfile(src: Path) -> None:
    (src / "ghes" / "repos" / "acme" / "app" / ".gitignore").unlink()


def edit_dot_github_repo(src: Path) -> None:
    write(src / "ghes" / "repos" / "acme" / ".github" / "profile" / "README.md", "v2\n")


def chmod_x(src: Path) -> None:
    os.chmod(src / "ghes" / "repos" / "acme" / "app" / "run.sh", 0o755)


DEFECT = "the GHES change check skips hidden paths and file modes (runtime/config.py " \
         "content_hash); the seeding uses both"


@pytest.mark.parametrize("edit, repo, path, want", [
    pytest.param(edit_visible, "app", "README.md", ("100644", "v2\n"), id="visible-file"),
    pytest.param(edit_hidden_dir, "app", ".github/workflows/ci.yml", ("100644", "v2\n"),
                 id="file-under-hidden-folder",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
    pytest.param(edit_dotfile, "app", ".gitignore", ("100644", "v2\n"), id="dotfile-edited",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
    pytest.param(add_dotfile, "app", ".mergify.yml", ("100644", "v2\n"), id="dotfile-added",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
    pytest.param(delete_dotfile, "app", ".gitignore", None, id="dotfile-deleted",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
    pytest.param(edit_dot_github_repo, ".github", "profile/README.md", ("100644", "v2\n"),
                 id="repository-named-dot-github",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
    pytest.param(chmod_x, "app", "run.sh", ("100755", "#!/bin/sh\n"), id="mode-only",
                 marks=pytest.mark.xfail(strict=True, reason=DEFECT)),
])
def test_a_seed_edit_is_a_new_baseline_after_the_mirror_and_a_reconcile(
        source: Path, tmp_path: Path, edit, repo: str, path: str, want) -> None:
    share = tmp_path / "share" / "config"

    async def run() -> None:
        sync_config(source, share)
        emu = GhesEmulator(data_dir=tmp_path / "data",
                           sink=ControlRuntime.create().sink("ghes"), config_dir=share)
        await emu.start()
        before = await entry(emu, repo, path)
        assert before != want
        edit(source)
        assert sync_config(source, share)  # the mirror itself sees every one of these edits
        status = await emu.reconcile()
        assert {s["status"] for s in status["sections"].values()} == {"applied"}
        assert await entry(emu, repo, path) == want
        await emu.reset()
        assert await entry(emu, repo, path) == want

    asyncio.run(run())
