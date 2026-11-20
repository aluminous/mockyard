"""`mockyard fetch|lock|bundle|image ...` (also `python -m mockyard.fetch ...`).

Exit codes: 0 success; 1 failure or problems found (`--json` prints {"ok": false, ...}).
"""

from __future__ import annotations

import argparse
import json
import logging
import platform as pyplatform
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mockyard.core.errors import MockyardError
from mockyard.fetch.bundle import export_bundle, import_bundle
from mockyard.fetch.cache import Cache, default_cache_dir
from mockyard.fetch.doctor import run_fetch_doctor
from mockyard.fetch.fetcher import Fetcher, offline_from_env
from mockyard.fetch.jenkins_plugins import resolve_into_lock
from mockyard.fetch.lock import (
    Lock,
    default_lock_path,
    fetch_lock,
    load_lock,
    new_lock_from,
    packaged_lock,
    save_lock,
    update_lock,
    verify_lock,
)
from mockyard.fetch.oci import RegistryClient
from mockyard.fetch.recipes import (
    RECIPES,
    SUPPORTED_PLATFORMS,
    BuildContext,
    build,
    default_uv_lock,
    load_archive,
    recipe_inputs,
)
from mockyard.fetch.sources import CurlOciImageSource

COMMANDS = ("fetch", "lock", "bundle", "image")


def host_platform() -> str:
    machine = pyplatform.machine().lower()
    return "linux/" + {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64",
                       "amd64": "amd64"}.get(machine, machine)


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


# ------------------------------------------------------------------------------ plumbing


def _common() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--workspace", type=Path, default=None,
                   help="folder holding .tools/ (default: current directory)")
    p.add_argument("--cache", type=Path, default=None,
                   help="cache folder (default: $MOCKYARD_CACHE or <workspace>/.tools/cache)")
    p.add_argument("--offline", action="store_true",
                   help="never touch the network; a cache miss is an error")
    p.add_argument("--auth-file", type=Path, default=None,
                   help="docker-style registry auth file (default: $MOCKYARD_REGISTRY_AUTH_FILE)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("-v", "--verbose", action="store_true", help="log every curl command")
    p.add_argument("-f", "--file", type=Path, default=None, metavar="TOPOLOGY",
                   help="work on everything `mockyard up` needs for this topology; the lock "
                   "is <topology>.lock.yaml unless --lock is given")
    return p


def _env(args: argparse.Namespace) -> Any:
    """The topology's Environment (no cluster is touched), with this command's cache."""
    from mockyard.cluster.environment import Environment

    offline = True if args.offline else None
    lock_path = getattr(args, "lock", None)
    return Environment.load(args.file, workspace=args.workspace, cache_dir=args.cache,
                            offline=offline, lock_path=lock_path)


def _hosts(args: argparse.Namespace) -> list[str]:
    from mockyard.cluster.profiles import platform_key

    values = getattr(args, "host_platform", None) or [platform_key()]
    out: list[str] = []
    for v in values:
        out += [x.strip() for x in v.split(",") if x.strip()]
    return list(dict.fromkeys(out))


def _workspace(args: argparse.Namespace) -> Path:
    return (args.workspace or Path.cwd()).resolve()


def _client(args: argparse.Namespace) -> RegistryClient:
    cache = Cache(args.cache or default_cache_dir(_workspace(args)))
    offline = True if args.offline else offline_from_env()
    return RegistryClient(Fetcher(cache, offline=offline), auth_file=args.auth_file)


def _platforms(args: argparse.Namespace, default: Sequence[str]) -> list[str]:
    values = getattr(args, "platform", None) or list(default)
    out: list[str] = []
    for v in values:
        out += [x.strip() for x in v.split(",") if x.strip()]
    return list(dict.fromkeys(out))


def _lock_path(args: argparse.Namespace) -> Path:
    return args.lock or default_lock_path(_workspace(args))


def _read_lock(args: argparse.Namespace) -> Lock:
    path = _lock_path(args)
    if args.lock is None and not path.is_file():
        return packaged_lock()
    return load_lock(path)


def _out(args: argparse.Namespace, data: Any, text: Callable[[], str]) -> None:
    if args.json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(text())


def _report_text(title: str, data: dict[str, Any]) -> str:
    lines = [f"{title}: {'ok' if data['ok'] else 'PROBLEMS'} ({len(data['verified'])} ok"
             + (f", {len(data['changed'])} changed" if data.get("changed") else "")
             + (f", {human(data['bytes_downloaded'])} downloaded" if data.get("bytes_downloaded")
                else "") + f", {data['seconds']}s)"]
    lines += [f"  changed: {c}" for c in data.get("changed", [])]
    lines += [f"  problem: {p}" for p in data["problems"]]
    return "\n".join(lines)


# ------------------------------------------------------------------------------ commands


def cmd_fetch(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.doctor:
        lock = _read_lock(args)
        checks = run_fetch_doctor(client.fetcher.curl, lock=lock, client=client,
                                  platform=_platforms(args, [host_platform()])[0],
                                  export_ca=args.export_ca)
        data = [c.to_dict() for c in checks]
        _out(args, {"ok": all(c.ok for c in checks), "checks": data},
             lambda: "\n".join(f"[{c.level:>4}] {c.name}: {c.detail}" for c in checks))
        return 0 if all(c.ok for c in checks) else 1
    platforms = _platforms(args, [host_platform()])
    hosts = None
    if args.file is not None:
        from mockyard.cluster.bundles import require_lock

        env = _env(args)
        client = env.client
        lock = require_lock(env)
        hosts = _hosts(args)
    else:
        lock = _read_lock(args)
    purposes = None
    if args.only == "images":
        lock = Lock(images=lock.images)
    elif args.only == "files":
        lock = Lock(files=lock.files)
    report = fetch_lock(lock, client, platforms=platforms, purposes=purposes, hosts=hosts)
    git: list[dict[str, Any]] = []
    notes: list[str] = []
    if args.only is None and lock.git:
        if args.file is None:
            notes.append(f"{len(lock.git)} git source(s) in the lock are fetched with -f "
                         "<topology> (their relative paths and patterns come from its ghes.yaml)")
        else:
            from mockyard.cluster import ghes_sources

            for res in ghes_sources.ensure(env, refresh=True):
                git.append(res.to_dict())
                report.ok.append(res.entry.label)
                notes += [f"{res.summary}"] + [f"  {n}" for n in res.notes]
    data = {**report.to_dict(), "platforms": platforms, "cache": str(client.cache.root),
            "hosts": sorted(client.fetcher.stats.hosts),
            "redirect_hosts": sorted(client.fetcher.stats.redirect_hosts), "git": git,
            "notes": notes}
    _out(args, data, lambda: "\n".join([_report_text("fetch", data), *notes]))
    return 0 if report.problems == [] else 1


def cmd_lock_update_topology(args: argparse.Namespace) -> int:
    from mockyard.cluster.bundles import update_topology_lock

    env = _env(args)
    platforms = _platforms(args, [host_platform()])
    t0 = time.monotonic()
    res = update_topology_lock(env, platforms=platforms,
                               hosts=_hosts(args) if args.host_platform else None,
                               refresh=args.refresh, derived=not args.no_recipes,
                               path=args.lock)
    data = {**res.report.to_dict(), "lock": str(res.path), "images": len(res.lock.images),
            "files": len(res.lock.files), "derived": [d.model_dump() for d in res.lock.derived],
            "counts": res.inventory.counts(), "platforms": platforms,
            "seconds": round(time.monotonic() - t0, 1)}
    counts = ", ".join(f"{v} {k}" for k, v in sorted(res.inventory.counts().items()))
    _out(args, data, lambda: _report_text(f"lock update {res.path}", data)
         + f"\n  {len(res.lock.images)} images, {len(res.lock.files)} files ({counts}), "
         f"{len(res.lock.derived)} derived for {', '.join(platforms)}")
    return 0 if not res.report.problems else 1


def cmd_lock_update(args: argparse.Namespace) -> int:
    if args.file is not None:
        return cmd_lock_update_topology(args)
    client = _client(args)
    path = _lock_path(args)
    lock = new_lock_from(path)
    platforms = _platforms(args, SUPPORTED_PLATFORMS)
    jenkins_changes: list[str] = []
    if not args.no_recipes:
        uv = args.uv_lock or default_uv_lock(_workspace(args))
        for recipe in RECIPES:
            extra = recipe_inputs(recipe, platforms=platforms,
                                  uv_lock=uv if uv.is_file() else None, lock=lock)
            if recipe == "emulators":
                # Wheels follow uv.lock and OS packages the recipe exactly: replace, not merge.
                drop = {"os-package"} | ({"python-wheel"} if uv.is_file() else set())
                lock = lock.model_copy(
                    update={"files": [f for f in lock.files if f.purpose not in drop]})
            if recipe == "jenkins":
                # The plugin closure is re-resolved from the declared list (replace, not merge)
                # when the list changed or with --refresh; otherwise nothing is read.
                lock, _, jchanges = resolve_into_lock(
                    lock, client.fetcher.download, refresh=args.refresh,
                    cached=client.cache.has, offline=client.fetcher.offline)
                jenkins_changes += jchanges
                continue
            lock = lock.merge(extra)
    new, report = update_lock(lock, client, platforms=platforms, refresh=args.refresh)
    report.changed[:0] = jenkins_changes
    save_lock(new, path)
    data = {**report.to_dict(), "lock": str(path), "images": len(new.images),
            "files": len(new.files)}
    _out(args, data, lambda: _report_text(f"lock update {path}", data)
         + f"\n  {len(new.images)} images, {len(new.files)} files")
    return 0 if not report.problems else 1


def cmd_lock_jenkins_plugins(args: argparse.Namespace) -> int:
    """Print the lock's Jenkins plugin closure as a tree, with versions and sizes (from the
    lock alone: no catalog, no network). With -f: the topology's effective set."""
    from mockyard.fetch import jenkins_plugins as jp

    added: list[str] = []
    if args.file is not None:
        from mockyard.cluster.components.jenkins import effective_lock

        lock = effective_lock(_env(args))
    else:
        lock = _read_lock(args)
    if lock.jenkins is not None:
        added = list(lock.jenkins.added)
    res = jp.resolution_from_lock(lock)
    sizes = {f.name: f.size for f in lock.files_for(jp.PURPOSE)}
    data = {"core": res.core, "top_level": res.top_level, "count": len(res.plugins),
            "added": added, "bytes": sum(s or 0 for s in sizes.values()),
            "plugins": {n: {"version": r.version, "size": sizes.get(n),
                            "requires": res.requires.get(n, []),
                            "required_by": res.required_by().get(n, [])}
                        for n, r in res.plugins.items()}}
    _out(args, data, lambda: jp.render_tree(res, sizes) + (
        f"\nadded by the project: {', '.join(added)}" if added else ""))
    return 0


def cmd_lock_verify(args: argparse.Namespace) -> int:
    platforms = _platforms(args, [host_platform()])
    hosts = None
    if args.file is not None:
        from mockyard.cluster.bundles import require_lock

        env = _env(args)
        cache, lock, hosts = env.fetcher.cache, require_lock(env), _hosts(args)
    else:
        cache, lock = _client(args).cache, _read_lock(args)
    report = verify_lock(lock, cache, platforms=platforms, deep=not args.quick, hosts=hosts)
    data = {**report.to_dict(), "platforms": platforms}
    _out(args, data, lambda: _report_text("lock verify", data))
    return 0 if not report.problems else 1


def cmd_bundle_export(args: argparse.Namespace) -> int:
    platforms = _platforms(args, [host_platform()])
    if args.file is not None:
        from mockyard.cluster.bundles import export_topology_bundle

        env = _env(args)
        res = export_topology_bundle(env, args.out, platforms=platforms, hosts=_hosts(args))
        report = res.bundle
        local = [i.source for i in env.topology.local_images]
        data = {**report.to_dict(), "downloaded": res.fetch.bytes_downloaded,
                "lock": str(env.lock_path), "counts": res.inventory.counts(),
                "local_images_excluded": local}
        note = (f"\nnote: local images are not in the bundle (they come from the "
                f"{env.engine.provider} image store where `up` runs): {', '.join(local)}"
                if local else "")
        _out(args, data, lambda: f"bundle {report.path}: {report.blobs} blobs, "
             f"{human(report.bytes)} for {', '.join(platforms)} (Kind for "
             f"{', '.join(report.host_platforms)}) in {report.seconds:.1f}s; "
             f"{human(res.fetch.bytes_downloaded)} downloaded first" + note)
        return 0
    client = _client(args)
    lock = _read_lock(args)
    report = export_bundle(lock, client.cache, args.out, platforms=platforms)
    data = report.to_dict()
    _out(args, data, lambda: f"bundle {report.path}: {report.blobs} blobs, "
         f"{human(report.bytes)} for {', '.join(platforms)} in {report.seconds:.1f}s")
    return 0


def cmd_bundle_verify_topology(args: argparse.Namespace) -> int:
    from mockyard.cluster.bundles import verify_topology_bundle

    env = _env(args)
    platforms = _platforms(args, [host_platform()])
    res = verify_topology_bundle(env, args.bundle, platforms=platforms, hosts=_hosts(args))

    def text() -> str:
        verdict = "sufficient" if res.sufficient else "NOT sufficient"
        lines = [f"bundle {res.bundle.path} is {verdict} for {env.topology.source} "
                 f"({', '.join(platforms)}): {res.bundle.blobs} blobs, "
                 f"{human(res.bundle.bytes)} verified"]
        lines += [f"  {d}" for d in res.drift if d.state != "extra"]
        extra = [d for d in res.drift if d.state == "extra"]
        if extra:
            lines.append(f"  ({len(extra)} artifact(s) in the bundle are not needed)")
        return "\n".join(lines)

    _out(args, res.to_dict(), text)
    return 0 if res.sufficient else 1


def cmd_bundle_import(args: argparse.Namespace, verify_only: bool = False) -> int:
    if verify_only and args.file is not None:
        return cmd_bundle_verify_topology(args)
    if args.file is not None and args.lock_out is None:
        env = _env(args)
        args.lock_out = env.lock_path
        args.cache = env.cache_dir
    client = _client(args)
    report = import_bundle(args.bundle, client.cache, verify_only=verify_only)
    if args.lock_out and report.lock_text:
        args.lock_out.write_text(report.lock_text)
    data = report.to_dict()
    verb = "verified" if verify_only else "imported"
    _out(args, data, lambda: f"bundle {report.path} {verb}: {report.blobs} blobs "
         f"({human(report.bytes)}), {report.imported} new, {report.already_present} already "
         f"present, platforms {', '.join(report.platforms)}")
    return 0


def cmd_image_build(args: argparse.Namespace) -> int:
    client = _client(args)
    lock = _read_lock(args)
    platforms = _platforms(args, [host_platform()])
    ctx = BuildContext(client=client, lock=lock, uv_lock=args.uv_lock)
    results = []
    for p in platforms:
        built = build(ctx, args.recipe, p)
        item = built.to_dict()
        if args.load:
            if len(platforms) > 1 and p != host_platform():
                item["loaded"] = []
                item["load_skipped"] = "not the host platform"
            else:
                item["loaded"] = load_archive(built.archive, args.load)
        results.append(item)

    def text() -> str:
        out = []
        for r in results:
            out.append(f"{r['name']} {r['platform']}: {r['manifest_digest']} "
                       f"({human(r['size'])}, {r['seconds']}s)\n  archive {r['archive']}")
            for layer in r["layers"]:
                out.append(f"  layer {human(layer['size']):>10}  {layer['comment']}")
            if r.get("loaded"):
                out.append(f"  loaded into {args.load}: {', '.join(r['loaded'])}")
        return "\n".join(out)

    _out(args, {"ok": True, "images": results}, text)
    return 0


def cmd_image_pull(args: argparse.Namespace) -> int:
    client = _client(args)
    source = CurlOciImageSource(client, digest_names=True if args.digest_names else None)
    platform = _platforms(args, [host_platform()])[0]
    archive = source.fetch(args.ref, platform=platform)
    path = archive.path
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive.path, args.out)
        path = args.out
    stats = client.fetcher.stats
    data = {"ok": True, "ref": archive.ref, "digest": archive.digest,
            "manifest_digest": archive.manifest_digest, "platform": archive.platform,
            "names": list(archive.names), "archive": str(path), "downloaded": stats.bytes,
            "requests": stats.requests, "redirect_hosts": sorted(stats.redirect_hosts)}
    _out(args, data, lambda: f"{archive.ref} -> {archive.digest}\n  {platform} manifest "
         f"{archive.manifest_digest}\n  archive {path}\n  names {', '.join(archive.names)}\n"
         f"  downloaded {human(stats.bytes)} in {stats.requests} requests")
    return 0


# ------------------------------------------------------------------------------ registrar


def _add_commands(sub: Any) -> None:
    common = _common()
    plat_help = "os/arch, repeatable or comma-separated (default: the host's linux platform)"

    f = sub.add_parser("fetch", parents=[common], help="fetch everything in a lock into the cache")
    f.add_argument("--lock", type=Path, default=None,
                   help="lock file (default: ./mockyard.lock.yaml, else the packaged default)")
    f.add_argument("--platform", action="append", help=plat_help)
    f.add_argument("--only", choices=["images", "files"], default=None)
    f.add_argument("--host-platform", action="append", help="with -f (default: this machine)")
    f.add_argument("--doctor", action="store_true",
                   help="check curl, TLS interception and the hosts the lock needs instead")
    f.add_argument("--export-ca", type=Path, default=None,
                   help="with --doctor: write the corporate CA(s) to this PEM file")
    f.set_defaults(fetch_func=cmd_fetch)

    lk = sub.add_parser("lock", help="lock file: update | verify")
    lsub = lk.add_subparsers(dest="lock_command", required=True, metavar="command")
    lu = lsub.add_parser("update", parents=[common], help="pin unpinned artifacts")
    lu.add_argument("--lock", type=Path, default=None,
                    help="lock file to update (created from the packaged default if missing)")
    lu.add_argument("--platform", action="append",
                    help="platforms to pin (default: linux/arm64 and linux/amd64)")
    lu.add_argument("--refresh", action="store_true", help="re-resolve every tag")
    lu.add_argument("--uv-lock", type=Path, default=None, help="uv.lock for the python wheels")
    lu.add_argument("--no-recipes", action="store_true",
                    help="do not add the image recipes' inputs (with -f: do not build the "
                    "derived images to record their digests)")
    lu.add_argument("--host-platform", action="append",
                    help="with -f: Kind CLI host platforms to list (default: all pinned)")
    lu.set_defaults(fetch_func=cmd_lock_update)
    lj = lsub.add_parser("jenkins-plugins", parents=[common],
                         help="print the lock's Jenkins plugin closure (tree, sizes)")
    lj.add_argument("--lock", type=Path, default=None)
    lj.set_defaults(fetch_func=cmd_lock_jenkins_plugins)
    lv = lsub.add_parser("verify", parents=[common], help="check the cache against a lock")
    lv.add_argument("--lock", type=Path, default=None)
    lv.add_argument("--platform", action="append", help=plat_help)
    lv.add_argument("--quick", action="store_true", help="presence only, do not re-hash")
    lv.add_argument("--host-platform", action="append", help="with -f (default: this machine)")
    lv.set_defaults(fetch_func=cmd_lock_verify)

    bd = sub.add_parser("bundle", help="offline bundle: export | import | verify")
    bsub = bd.add_subparsers(dest="bundle_command", required=True, metavar="command")
    be = bsub.add_parser("export", parents=[common], help="write the lock's artifacts to a tar")
    be.add_argument("--lock", type=Path, default=None)
    be.add_argument("--platform", action="append", help=plat_help)
    be.add_argument("-o", "--out", type=Path, required=True)
    be.add_argument("--host-platform", action="append",
                    help="with -f: Kind CLI for these host platforms (default: this machine)")
    be.set_defaults(fetch_func=cmd_bundle_export)
    for name, verify_only in (("import", False), ("verify", True)):
        bi = bsub.add_parser(name, parents=[common],
                             help="verify a bundle" + (" and add it to the cache"
                                                       if not verify_only else ""))
        bi.add_argument("bundle", type=Path)
        bi.add_argument("--lock-out", type=Path, default=None,
                        help="also write the bundle's lock file here (with -f: the "
                        "topology's lock path)")
        bi.add_argument("--platform", action="append", help=plat_help)
        bi.add_argument("--host-platform", action="append", help="with -f verify: host "
                        "platforms the bundle must carry Kind for (default: this machine)")
        bi.set_defaults(fetch_func=lambda a, v=verify_only: cmd_bundle_import(a, v))

    im = sub.add_parser("image", help="images: build | pull")
    isub = im.add_subparsers(dest="image_command", required=True, metavar="command")
    ib = isub.add_parser("build", parents=[common],
                         help="build a recipe image (no container build)")
    ib.add_argument("recipe", choices=RECIPES)
    ib.add_argument("--platform", action="append", help=plat_help)
    ib.add_argument("--load", choices=["podman", "docker"], default=None,
                    help="load the archive into this engine (host platform only)")
    ib.add_argument("--lock", type=Path, default=None, help="lock with the jenkins plugins")
    ib.add_argument("--uv-lock", type=Path, default=None)
    ib.set_defaults(fetch_func=cmd_image_build)
    ip = isub.add_parser("pull", parents=[common], help="pull one image into the cache")
    ip.add_argument("ref")
    ip.add_argument("--platform", action="append", help=plat_help)
    ip.add_argument("--out", type=Path, default=None, help="copy the archive here")
    ip.add_argument("--digest-names", action="store_true",
                    help="also name the archive by digest (default: only for digest refs)")
    ip.set_defaults(fetch_func=cmd_image_pull)


def register(subparsers: Any) -> list[argparse.ArgumentParser]:
    """Add `fetch`, `lock`, `bundle` and `image` to an argparse subparsers object."""
    before = set(subparsers.choices)
    _add_commands(subparsers)
    parsers = [p for n, p in subparsers.choices.items() if n not in before]
    for p in parsers:
        p.set_defaults(func=dispatch)
    return parsers


def dispatch(args: argparse.Namespace) -> int:
    logger = logging.getLogger("mockyard")
    if getattr(args, "verbose", False) and not logger.handlers:
        logging.basicConfig(level=logging.DEBUG, format="%(message)s", stream=sys.stderr)
    try:
        return int(args.fetch_func(args))
    except MockyardError as e:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": e.message, "hint": e.hint}, indent=2))
        else:
            print(f"error: {e.message}", file=sys.stderr)
            if e.hint:
                print(f"hint: {e.hint}", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mockyard", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")
    register(sub)
    args = parser.parse_args(argv)
    return dispatch(args)
