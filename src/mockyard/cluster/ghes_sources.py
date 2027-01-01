"""GHES `source:` repositories on the host side: lock entries, fetch, generated bundles.

`ghes.yaml` in the topology's `emulators.config` folder may list repositories with `source:`
and `refs:` (docs/ghes.md, "Seeding from a source repository"). For each:

* the inventory lists a `git` entry (what the config asks for); `lock update -f` resolves it
  against the source (`mockyard.fetch.gitsource.resolve`) into the lock;
* wherever Mockyard prepares the emulator config (`up`, `wire`, `config push`, `config
  export`), the locked state is taken from the cache, or fetched when the cache does not hold
  it yet, and written as the generated file `ghes/source-bundles/<owner>/<name>.bundle`
  (`mockyard_emulators.ghes.config.source_bundle_rel`), which the emulator seeds from.

A relative local `source` is relative to the config folder (the folder holding `ghes.yaml`).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from mockyard.cluster.env_base import log
from mockyard.core.errors import MockyardError
from mockyard.fetch.gitsource import GitFetch, LockedGitRepo, cached_bundle, ensure_bundle, wanted

if TYPE_CHECKING:
    from mockyard.cluster.env_base import EnvironmentBase
    from mockyard_emulators.ghes.config import Repository

GHES_FILE = "ghes.yaml"
GHES_DIR = "ghes"
BUNDLES_DIR = f"{GHES_DIR}/source-bundles/"
"""Where `generated_files` puts the bundles, relative to `share/config`."""


def config_dir(env: EnvironmentBase) -> Path | None:
    e = env.topology.emulators
    if e is None or not e.enabled or e.config is None:
        return None
    return Path(e.config)


def source_repos(folder: Path | None) -> list[Repository]:
    """The `source:` repositories of the folder's `ghes.yaml` (none without one)."""
    if folder is None or not (folder / GHES_FILE).is_file():
        return []
    from mockyard_emulators.ghes.config import load_config

    try:
        cfg = load_config(folder / GHES_FILE)
    except (ValueError, OSError) as exc:
        raise MockyardError(f"{folder / GHES_FILE}: {exc}",
                            hint="fix ghes.yaml (docs/ghes.md, Configuration)") from None
    return [r for r in cfg.repositories if r.source is not None]


def request_for(rc: Repository) -> LockedGitRepo:
    """The unresolved lock entry a `source:` repository asks for."""
    assert rc.source is not None and rc.refs is not None
    return wanted(f"{rc.owner}/{rc.name}", rc.source, rc.refs.branches, rc.refs.tags,
                  rc.refs.unpinned)


def wanted_entries(folder: Path | None) -> list[LockedGitRepo]:
    return [request_for(r) for r in source_repos(folder)]


def location(rc: Repository, folder: Path) -> str:
    from mockyard_emulators.ghes.config import resolve_source

    assert rc.source is not None
    return resolve_source(rc.source, folder)


def lock_cmd(env: EnvironmentBase) -> str:
    src = env.topology.source
    return f"mockyard lock update -f {src}" if src else "mockyard lock update -f <topology>"


def locked_entry(env: EnvironmentBase, rc: Repository) -> LockedGitRepo:
    """The lock's entry for a `source:` repository; an error when it is missing or was resolved
    from another source or other patterns."""
    want = request_for(rc)
    entry = env.lock.git_repo(want.repository) if env.lock is not None else None
    if entry is None or not entry.resolved:
        raise MockyardError(
            f"repository {want.repository} (source {rc.source}) is not in the lock"
            + (f" {env.lock_path}" if env.lock_path else ""),
            hint=f"run `{lock_cmd(env)}` to resolve its refs",
        )
    if not entry.same_request(want):
        raise MockyardError(
            f"repository {want.repository}: the lock was resolved from another source or other "
            "refs patterns than ghes.yaml has now",
            hint=f"run `{lock_cmd(env)}` to resolve them again",
        )
    return entry


def ensure(env: EnvironmentBase, *, refresh: bool = False) -> list[GitFetch]:
    """Every `source:` repository's bundle, from the cache or fetched (offline: cache only)."""
    folder = config_dir(env)
    out = []
    for rc in source_repos(folder):
        assert folder is not None
        entry = locked_entry(env, rc)
        out.append(ensure_bundle(entry, location(rc, folder), env._fetcher.cache,
                                 offline=env.offline, refresh=refresh,
                                 lock_hint=lock_cmd(env)))
    return out


def generated_files(env: EnvironmentBase, *, fetch: bool = True) -> dict[str, Path]:
    """Generated `share/config` files: `ghes/source-bundles/<owner>/<name>.bundle` -> the
    cached bundle. `fetch=False` (topology check): only what the cache already holds."""
    from mockyard_emulators.ghes.config import source_bundle_rel

    folder = config_dir(env)
    repos = source_repos(folder)
    if not repos:
        return {}
    out: dict[str, Path] = {}
    if fetch:
        for res in ensure(env):
            owner, name = res.entry.repository.split("/", 1)
            out[f"{GHES_DIR}/{source_bundle_rel(owner, name)}"] = res.path
            for note in res.notes:
                log.info("%s: %s", res.entry.label, note)
        return out
    for rc in repos:
        entry = env.lock.git_repo(f"{rc.owner}/{rc.name}") if env.lock is not None else None
        digest = cached_bundle(entry, env._fetcher.cache) if entry is not None else None
        if digest is not None:
            out[f"{GHES_DIR}/{source_bundle_rel(rc.owner, rc.name)}"] = \
                env._fetcher.cache.path(digest)
    return out
