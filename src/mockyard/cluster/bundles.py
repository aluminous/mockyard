"""Topology-aware lock and bundle operations (`mockyard lock|bundle ... -f <topology>`).

All of them start from `build_inventory`, the list `up` itself fetches, so a lock or bundle
made for a topology is exactly what `up` for that topology needs (docs/offline.md).
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from mockyard.cluster.inventory import (
    Drift,
    Inventory,
    blocking,
    drift,
    resolve_with_lock,
)
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.fetch.bundle import BundleReport, export_bundle, import_bundle
from mockyard.fetch.gitsource import LockedGitRepo
from mockyard.fetch.lock import Lock, LockedDerived, LockReport, fetch_lock, save_lock, update_lock

if TYPE_CHECKING:
    from mockyard.cluster.environment import Environment


def all_host_platforms(env: Environment) -> list[str]:
    """Every host platform the profiles pin a Kind CLI for (a lock lists all of them)."""
    hosts: set[str] | None = None
    for p in env.profiles.values():
        have = set(p.kind.sha256)
        hosts = have if hosts is None else hosts & have
    return sorted(hosts or [])


def expected_derived(env: Environment, lock: Lock | None = None) -> dict[str, str]:
    """Recipe -> the image name (tag with the inputs hash) the topology builds now."""
    from mockyard.fetch.oci import parse_reference
    from mockyard.fetch.recipes import (
        JENKINS_BASE,
        BuildContext,
        emulators_name,
        jenkins_inputs_hash,
    )

    out: dict[str, str] = {}
    if env.emulators_enabled:
        out["emulators"] = emulators_name(BuildContext(client=env.client))
    if env.jenkins_enabled:
        from mockyard.cluster.components.jenkins import effective_lock

        src = effective_lock(env, lock if lock is not None else None, strict=False)
        tag = (parse_reference(JENKINS_BASE).tag or "lts").split("-", 1)[0]
        out["jenkins"] = (f"localhost/mockyard/jenkins:{tag}-"
                          f"{jenkins_inputs_hash(src.files_for('jenkins-plugin'))}")
    return out


@dataclass
class LockUpdate:
    lock: Lock
    report: LockReport
    inventory: Inventory
    path: Path | None
    derived_seconds: float = 0.0


def update_topology_lock(env: Environment, *, platforms: Sequence[str],
                         hosts: Sequence[str] | None = None, refresh: bool = False,
                         derived: bool = True, path: Path | None = None) -> LockUpdate:
    """Pin everything the topology needs and record the derived images' digests.

    Entries of an existing lock are kept where the inventory still needs them (digests stay
    unless `refresh`); entries the topology no longer needs are dropped."""
    host_list = list(hosts) if hosts is not None else all_host_platforms(env)
    jenkins_changes = resolve_jenkins_plugins(env, refresh=refresh)
    inv = env.inventory(platforms=platforms, hosts=host_list)
    base = resolve_with_lock(inv.lock, None if refresh else env.lock)
    base = Lock(images=base.images, files=base.files)
    new, report = update_lock(base, env.client, platforms=list(platforms), refresh=refresh)
    report.changed[:0] = jenkins_changes
    if env.jenkins_enabled:
        from mockyard.cluster.components.jenkins import effective_lock

        new = new.model_copy(update={"jenkins": effective_lock(env).jenkins})
    with timing.span("git sources"):
        git = resolve_git_sources(env, inv.lock.git, report)
    new = new.model_copy(update={"git": git})
    t0 = time.monotonic()
    if derived and inv.recipes:
        from mockyard.fetch.recipes import BuildContext, build

        env.lock = new
        recorded = []
        for recipe in inv.recipes:
            for p in inv.platforms:
                ctx = BuildContext(client=env.client, lock=new)
                built = build(ctx, recipe, p)
                recorded.append(LockedDerived(recipe=recipe, name=built.name, platform=p,
                                              manifest_digest=built.manifest_digest))
                report.changed.append(f"derived {recipe} {p}: {built.name} "
                                      f"{built.manifest_digest}")
        new = Lock(images=new.images, files=new.files, derived=recorded, git=new.git,
                   jenkins=new.jenkins)
    target = path or env.lock_path
    if target is None:
        raise MockyardError("no lock path: pass --lock or a topology file")
    save_lock(new, target)
    env.lock = new
    env._inventory = None
    return LockUpdate(new, report, inv, target, time.monotonic() - t0)


def resolve_jenkins_plugins(env: Environment, *, refresh: bool = False) -> list[str]:
    """Resolve the topology's Jenkins plugin additions into the environment's lock (in
    memory; `update_topology_lock` saves it). Nothing is read when the topology has no
    Jenkins or no additions, or when the lock already holds exactly this request."""
    from mockyard.cluster.components.jenkins import additions
    from mockyard.fetch import jenkins_plugins as jp

    if not env.jenkins_enabled:
        return []
    add = additions(env)
    if not add:
        return []
    fetcher = env.client.fetcher
    with timing.span("jenkins plugins"):
        new, _, changes = jp.resolve_into_lock(
            env.lock or Lock(), fetcher.download, refresh=refresh, additions=add,
            cached=fetcher.cache.has, offline=fetcher.offline)
    env.lock = new
    env._inventory = None
    return changes


def resolve_git_sources(env: Environment, wanted: Sequence[LockedGitRepo],
                        report: LockReport) -> list[LockedGitRepo]:
    """Resolve every GHES `source:` repository's patterns against its source (always: the
    lock follows the source's refs as they are at `lock update`)."""
    from mockyard.cluster import ghes_sources
    from mockyard.fetch.gitsource import changes, resolve

    folder = ghes_sources.config_dir(env)
    repos = {f"{r.owner}/{r.name}".lower(): r for r in ghes_sources.source_repos(folder)}
    out = []
    for want in wanted:
        rc = repos[want.repository.lower()]
        assert folder is not None
        old = env.lock.git_repo(want.repository) if env.lock is not None else None
        if env.offline:
            if old is not None and old.resolved and old.same_request(want):
                out.append(old)
                continue
            raise MockyardError(f"offline: cannot resolve the refs of {want.label} "
                                f"({want.source})", hint="run `mockyard lock update` online")
        new = resolve(want, ghes_sources.location(rc, folder), default_branch=rc.default_branch)
        report.changed.extend(changes(old if old is not None and old.same_request(want)
                                      else None, new))
        out.append(new)
    return out


def require_lock(env: Environment) -> Lock:
    if env.lock is None:
        src = env.topology.source
        raise MockyardError(
            f"no lock for this topology ({env.lock_path})",
            hint=f"run `mockyard lock update -f {src}` first" if src else "run `mockyard lock "
            "update` first",
        )
    return env.lock


@dataclass
class ExportResult:
    bundle: BundleReport
    fetch: LockReport
    inventory: Inventory
    drift: list[Drift] = field(default_factory=list)


def export_topology_bundle(env: Environment, out: Path, *, platforms: Sequence[str],
                           hosts: Sequence[str]) -> ExportResult:
    """Fetch what the topology's lock names (if missing) and write the bundle."""
    lock = require_lock(env)
    inv = env.inventory(platforms=platforms, hosts=hosts)
    problems = blocking(drift(inv, lock))
    if problems:
        lines = "\n".join(f"  - {d}" for d in problems[:15])
        raise MockyardError(
            f"the lock {env.lock_path} does not cover this topology:\n{lines}",
            hint=f"run `mockyard lock update -f {env.topology.source}` and export again",
        )
    fetched = fetch_lock(lock, env.client, platforms=list(platforms), hosts=list(hosts))
    if fetched.problems:
        raise MockyardError("could not fetch: " + "; ".join(fetched.problems[:5]))
    from mockyard.cluster import ghes_sources

    with timing.span("git sources"):
        ghes_sources.ensure(env)
    report = export_bundle(lock, env.fetcher.cache, out, platforms=list(platforms),
                           hosts=list(hosts))
    return ExportResult(report, fetched, inv)


@dataclass
class VerifyResult:
    bundle: BundleReport
    drift: list[Drift]
    inventory: Inventory

    @property
    def sufficient(self) -> bool:
        return not blocking(self.drift)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.sufficient, "bundle": self.bundle.path,
                "platforms": self.bundle.platforms,
                "host_platforms": self.bundle.host_platforms,
                "blobs": self.bundle.blobs, "bytes": self.bundle.bytes,
                "drift": [d.to_dict() for d in self.drift],
                "needed": self.inventory.counts()}


def verify_topology_bundle(env: Environment, path: Path, *, platforms: Sequence[str],
                           hosts: Sequence[str]) -> VerifyResult:
    """Is the bundle sufficient for the topology as it is now? Writes nothing."""
    report = import_bundle(path, env.fetcher.cache, verify_only=True)
    lock = Lock.model_validate(yaml.safe_load(report.lock_text or "{}") or {})
    inv = env.inventory(platforms=platforms, hosts=hosts)
    items = drift(inv, lock, bundle_platforms=report.platforms,
                  bundle_hosts=report.host_platforms or None,
                  expected_derived=expected_derived(env, lock), present=report.digests,
                  manifests=report.small_json, git_index=report.git_index)
    return VerifyResult(report, items, inv)
