"""A changed GHES seed folder through the path `mockyard wire` / `config push` take: the config
folder is mirrored into `share/config` (`sync_config`), then the emulator reconciles.

The emulator's change check must see what the seeding reads (`repos._walk`): hidden paths
(`.github/...`, `.gitignore`, a repository named `.github`) and the executable bit, and nothing
under a `.git` directory. `content_hash(..., seed_tree=True)` is that check.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from mockyard.cluster.emulators import sync_config
from mockyard.ghes import GhesEmulator
from mockyard.runtime.app import ControlRuntime
from mockyard.runtime.config import content_hash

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


@pytest.mark.parametrize("edit, repo, path, want", [
    pytest.param(edit_visible, "app", "README.md", ("100644", "v2\n"), id="visible-file"),
    pytest.param(edit_hidden_dir, "app", ".github/workflows/ci.yml", ("100644", "v2\n"),
                 id="file-under-hidden-folder"),
    pytest.param(edit_dotfile, "app", ".gitignore", ("100644", "v2\n"), id="dotfile-edited"),
    pytest.param(add_dotfile, "app", ".mergify.yml", ("100644", "v2\n"), id="dotfile-added"),
    pytest.param(delete_dotfile, "app", ".gitignore", None, id="dotfile-deleted"),
    pytest.param(edit_dot_github_repo, ".github", "profile/README.md", ("100644", "v2\n"),
                 id="repository-named-dot-github"),
    pytest.param(chmod_x, "app", "run.sh", ("100755", "#!/bin/sh\n"), id="mode-only"),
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


def test_seed_tree_hash_covers_what_the_seed_import_reads(tmp_path: Path) -> None:
    root = tmp_path / "ghes"
    write(root / "app" / "README.md", "v1\n")
    write(root / "app" / ".git" / "HEAD", "ref: refs/heads/main\n")
    seen = {content_hash(root, seed_tree=True)}

    def changed() -> bool:
        digest = content_hash(root, seed_tree=True)
        new = digest not in seen
        seen.add(digest)
        return new

    write(root / "app" / ".git" / "HEAD", "ref: refs/heads/other\n")
    assert not changed()  # the import skips .git folders
    plain = content_hash(root)
    write(root / "app" / ".DS_Store", "x")  # the import seeds it like any other file
    assert changed() and content_hash(root) == plain  # the default still skips hidden names
    os.symlink("README.md", root / "app" / "link")
    assert changed()
    (root / "app" / "link").unlink()
    os.symlink("other", root / "app" / "link")  # a symlink is seeded by its target
    assert changed()
    os.chmod(root / "app" / "README.md", 0o755)
    assert changed() and content_hash(root) == plain  # the default ignores modes too


def test_a_hidden_seed_edit_without_the_mirror_is_applied(source: Path, tmp_path: Path) -> None:
    """`mockyard serve` and the local test backend read the folder directly: no `.generation`
    bump forces the sections, so the section hash itself must see the edit."""

    async def run() -> None:
        emu = GhesEmulator(data_dir=tmp_path / "data",
                           sink=ControlRuntime.create().sink("ghes"), config_dir=source)
        await emu.start()
        edit_hidden_dir(source)
        await emu.reconcile()
        assert await entry(emu, "app", ".github/workflows/ci.yml") == ("100644", "v2\n")

    asyncio.run(run())
