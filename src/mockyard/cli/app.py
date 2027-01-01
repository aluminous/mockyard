"""`mockyard` command line: environment lifecycle on top of `mockyard.cluster`."""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mockyard import __version__
from mockyard.cli.output import print_checks, print_status
from mockyard.cluster.doctor import run_doctor
from mockyard.cluster.environment import Environment
from mockyard.cluster.status import Check
from mockyard.cluster.topology import DEFAULT_TOPOLOGY_FILE
from mockyard.cluster.topology_check import check_topology, summary_lines
from mockyard.core import timing
from mockyard.core.errors import MockyardError, TopologyError
from mockyard.core.runner import CommandRunner


class _Formatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%H:%M:%S", time.localtime(record.created))
        return f"[{stamp}] {record.getMessage()}"


@contextmanager
def _cli_logging(verbose: bool) -> Iterator[None]:
    """Log `mockyard` messages to the current stderr for the duration of one `main()` call.

    Idempotent (a nested call adds nothing) and undone on return, so repeated in-process calls
    (tests) never leave handlers bound to closed streams.
    """
    loggers = [logging.getLogger(n) for n in ("mockyard", "mockyard_emulators")]
    if any(getattr(h, _HANDLER_MARK, False) for h in loggers[0].handlers):
        yield
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_Formatter())
    setattr(handler, _HANDLER_MARK, True)
    saved = [(logger.level, logger.propagate) for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG if verbose else logging.INFO)
        logger.propagate = False
    try:
        yield
    finally:
        for logger, (level, propagate) in zip(loggers, saved, strict=True):
            logger.removeHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate


_HANDLER_MARK = "_mockyard_cli_handler"

# Commands provided by other packages: name -> (module with `register(subparsers)`, help).
# The module is imported only when that command runs, so `mockyard up` stays light.
# Adding one is a one-line entry here.
EXTENSIONS: dict[str, tuple[str, str]] = {
    "mock": ("mockyard.mocks.cli", "project mocks: new, capture, from-spec, check, run, stop, "
                                   "calls, ..."),
    "ghes": ("mockyard.cli.emulators", "GHES emulator: serve it standalone"),
    "spinnaker": ("mockyard.cli.emulators", "Spinnaker emulator: check a template, serve"),
    "rollouts": ("mockyard.cluster.rollouts_cli", "Argo Rollouts in tests: record, promote, "
                                                "abort, retry, undo, time-scale, verdict-mock"),
    "serve": ("mockyard.serve.cli", "run the emulator processes: control, ghes, mocks, all"),
    "fault": ("mockyard.cli.faults", "inject faults into ghes, spinnaker or a mock: add, list, "
                                     "clear"),
    "calls": ("mockyard.cli.faults", "what was called on ghes, spinnaker or a mock"),
    "mark": ("mockyard.cli.faults", "the journal's seq now, for `calls <mock> --since`"),
    # One module may provide several commands; its register() adds all of them at once.
    "fetch": ("mockyard.fetch.cli", "download pinned artifacts into the cache"),
    "lock": ("mockyard.fetch.cli", "update or verify the lock of pinned artifacts"),
    "bundle": ("mockyard.fetch.cli", "export, import or verify an offline bundle"),
    "image": ("mockyard.fetch.cli", "build or pull images without a container build"),
    "docs": ("mockyard.docs.cli", "read the documentation: topics, a page, search"),
    "skill": ("mockyard.docs.cli", "install the agent skill for Claude Code, pi or opencode"),
}


START_HERE = ("Start here: `mockyard docs workflows/start-here` (which workflow fits the task, "
              "step by step).")


def _command_name(argv: Sequence[str]) -> str | None:
    return next((a for a in argv if not a.startswith("-")), None)


class _Parser(argparse.ArgumentParser):
    """Accepts `fault clear ghes --url URL ID` on Python 3.11 too (subparsers inherit the class).

    argparse before 3.12 settles an optional positional as "absent" together with the required
    one before it, so a value after the next option is left over. Only then, and only for a
    parser argparse can do it for, the arguments are parsed again with positionals apart.
    """

    _again = False  # parse_known_intermixed_args may call parse_known_args itself

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> Any:
        first = super().parse_known_args(args, namespace)
        if self._again or namespace is not None or not first[1]:
            return first
        self._again = True
        try:
            return self.parse_known_intermixed_args(args)
        except TypeError:  # subcommands or a REMAINDER: not supported by argparse
            return first
        finally:
            self._again = False


def build_parser(argv: Sequence[str] = ()) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-f",
        "--file",
        type=Path,
        default=Path(DEFAULT_TOPOLOGY_FILE),
        help=f"topology file (default: ./{DEFAULT_TOPOLOGY_FILE})",
    )
    common.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="folder holding .mockyard/ and .tools/ (default: the topology file's folder)",
    )
    common.add_argument("-v", "--verbose", action="store_true", help="log every command")

    parser = _Parser(
        prog="mockyard", description="Multi-cluster Kind environments for CI/CD tests.",
        epilog=START_HERE, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"mockyard {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    timed = argparse.ArgumentParser(add_help=False)
    timed.add_argument("--timings", action="store_true",
                       help="print the full timing tree (docs/performance.md)")
    timed.add_argument("--json", action="store_true",
                       help="machine-readable result, with the full timing tree")
    up = sub.add_parser("up", parents=[common, timed],
                        help="create the environment (or re-wire it)")
    up.add_argument("--offline", action="store_true", default=None,
                    help="no network access at all (also MOCKYARD_OFFLINE=1): every artifact "
                    "must be in the cache; a missing one fails before anything is created")
    up.add_argument("--bundle", type=Path, default=None,
                    help="import this offline bundle (digests verified) and run offline")
    up.add_argument("--cache", type=Path, default=None,
                    help="fetch cache (default: $MOCKYARD_CACHE or <workspace>/.tools/cache)")
    down = sub.add_parser("down", parents=[common, timed], help="delete clusters and network")
    down.add_argument("--purge", action="store_true", help="also delete .mockyard/<env>/")
    down.add_argument("--force", action="store_true",
                      help="also when the registry proxy names another workspace as the owner "
                      "(that workspace is gone)")
    sub.add_parser("wire", parents=[common, timed], help="re-apply cross-cluster wiring")
    status = sub.add_parser("status", parents=[common], help="health of the environment")
    status.add_argument("--json", action="store_true", help="machine-readable output")
    status.add_argument("--timings", action="store_true",
                        help="print the last `up`'s timing breakdown instead (no checks run)")
    topo = sub.add_parser("topology", help="the topology file: check it without a machine")
    topo_sub = topo.add_subparsers(dest="topology_command", required=True, metavar="<action>")
    tcheck = topo_sub.add_parser(
        "check", parents=[common],
        help="validate the topology file and summarise it (no runtime, no network)",
        description="Validates everything `mockyard up` checks before it touches the machine: "
        "keys, the folders and files named, profiles, components, mocks named in "
        "emulators.expose_to_targets, hostname clashes, ${...} variables in setup files. "
        "Exit 0 when valid, 1 with one line per problem. The machine (podman, kubectl, helm, "
        "memory, network, local images) is `mockyard doctor`'s.",
    )
    tcheck.add_argument("--json", action="store_true", help="machine-readable output")
    doctor = sub.add_parser("doctor", parents=[common],
                            help="check this machine (and the topology file)")
    doctor.add_argument("--json", action="store_true", help="machine-readable output")
    doctor.add_argument("--offline", action="store_true", default=None,
                        help="no network probes; check that the cache satisfies the lock")
    doctor.add_argument("--export-ca", type=Path, default=None,
                        help="where to write the corporate CA when TLS interception is "
                        "detected (default: <workspace>/.tools/corp-ca.pem)")
    doctor.add_argument("--no-network", action="store_true",
                        help="skip the TLS and reachability probes (still lists the hosts)")
    cfg = sub.add_parser("config", help="emulator config: push the config folder to the hub")
    cfg_sub = cfg.add_subparsers(dest="config_command", required=True, metavar="<action>")
    push = cfg_sub.add_parser(
        "push", parents=[common, timed],
        help="sync emulators.config into share/config and reconcile",
    )
    push.add_argument("--no-reconcile", action="store_true", help="only copy; let the pod poll")
    export = cfg_sub.add_parser(
        "export", parents=[common],
        help="write emulators.config plus the generated GHES source bundles into a folder "
        "(for `mockyard serve` and the local test backend)",
    )
    export.add_argument("-o", "--out", type=Path, required=True,
                        help="a new or empty folder (or one an earlier export wrote)")
    export.add_argument("--offline", action="store_true", default=None,
                        help="use only the cache (no git fetch)")
    export.add_argument("--json", action="store_true", help="machine-readable output")
    rel = sub.add_parser(
        "reload", parents=[common],
        help="run the current local build of a workload's image (rolls it out, waits Ready)")
    rel.add_argument("workload", help="<name> (a Deployment) or <kind>/<name> (deployment, "
                     "statefulset, daemonset)")
    rel.add_argument("-n", "--namespace", default="default", help="namespace (default: default)")
    rel.add_argument("--cluster", default=None, help="cluster key (default: the hub)")
    rel.add_argument("--timeout", type=float, default=300, help="seconds to wait for Ready")
    rel.add_argument("--json", action="store_true", help="machine-readable output")
    dev = sub.add_parser(
        "dev", parents=[common],
        help="run a Deployment's process on this machine: mockyard dev <name> -- <command>",
        usage="mockyard dev <workload> [-n NS] [--cluster KEY] [options] -- <command ...>\n"
        "       mockyard dev <workload> [-n NS] --stop | mockyard dev [<workload>] --status",
        description="Takes the Deployment over: calls to its Services reach the command on this "
        "machine, the command's outbound calls use in-cluster names, it gets the pod's variables "
        "and mounted files; on exit the Deployment is restored. Without a command the session "
        "waits for an application started elsewhere (an IDE, with --env-file). "
        "docs: `mockyard docs dev-bridge`, `mockyard docs workflows/run-on-laptop`.")
    from mockyard.cli.dev import add_arguments as _dev_arguments

    _dev_arguments(dev)
    kcfg = sub.add_parser(
        "kubeconfig", parents=[common],
        help="print a host kubeconfig path: a cluster's, or a kubeconfigs entry's (--secret)",
        usage="mockyard kubeconfig <cluster> | mockyard kubeconfig --secret [NAMESPACE/SECRET] "
        "[--files | --rotate | --revoke | --can-i [--context CTX] [-n NAMESPACE]]",
        description="With a cluster key: that cluster's admin kubeconfig (Kind's context name). "
        "With --secret: a kubeconfig for this machine with the context names, current context "
        "and service-account tokens of that kubeconfigs entry, rewritten on each call; the "
        "entry may be omitted when the topology has only one. --files: the entry's token, CA "
        "and server files instead (a folder); --rotate: a new token for the entry's "
        "service account (the old one stops working; Secrets and host files are rewritten); "
        "--revoke: delete the token only; --can-i: what the account may do in each cluster.")
    kcfg.add_argument("cluster", nargs="?", help="cluster key from the topology file")
    kcfg.add_argument("--secret", nargs="?", const="", metavar="NAMESPACE/SECRET",
                      help="a kubeconfigs entry, by its hub Secret (or its files Secret)")
    act = kcfg.add_mutually_exclusive_group()
    act.add_argument("--files", action="store_true",
                     help="write the entry's <context>.token/.ca.crt/.server files; print the "
                     "folder")
    act.add_argument("--rotate", action="store_true", help="rotate the entry's token")
    act.add_argument("--revoke", action="store_true", help="delete the entry's token")
    act.add_argument("--can-i", action="store_true", dest="can_i",
                     help="kubectl auth can-i --list as the entry's service account")
    kcfg.add_argument("--context", help="with --can-i: one context of the entry")
    kcfg.add_argument("-n", "--namespace", default="default",
                      help="with --can-i: the namespace to list (default: default)")
    clu = sub.add_parser(
        "cluster", parents=[common],
        help="make a cluster unreachable on purpose: cluster <key> pause|resume",
        description="pause freezes the cluster's node container (API server and pods): "
        "clients see timeouts, as with a region off the network; resume continues where it "
        "stopped. `status` shows it as paused. In tests: yard.cluster(key).unreachable().")
    clu.add_argument("cluster", help="cluster key from the topology file")
    clu.add_argument("action", choices=["pause", "resume"])
    clu.add_argument("--force", action="store_true", help="also the hub (stops the emulators)")
    clu.add_argument("--json", action="store_true", help="machine-readable output")
    kctl = sub.add_parser(
        "kubectl", parents=[common], help="run kubectl against a cluster: kubectl <cluster> -- ..."
    )
    kctl.add_argument("cluster", help="cluster key from the topology file")
    kctl.add_argument("args", nargs=argparse.REMAINDER, help="arguments for kubectl")
    wanted = _command_name(argv)
    wanted_module = EXTENSIONS[wanted][0] if wanted in EXTENSIONS else None
    if wanted_module is not None:
        importlib.import_module(wanted_module).register(sub)
    for name, (module, help_text) in EXTENSIONS.items():
        if module != wanted_module:  # listed in --help without importing the package
            sub.add_parser(name, help=help_text, add_help=False)
    return parser


def _environment(args: argparse.Namespace) -> Environment:
    return Environment.load(args.file, workspace=args.workspace)


def _timings_out(args: argparse.Namespace, run: timing.Run | None) -> None:
    """After a lifecycle command: the compact summary (or, with --timings, the full tree) on
    stdout, plus where the JSON was written. Nothing with --json (it is in the document)."""
    if run is None or getattr(args, "json", False):
        return
    print(run.tree() if args.timings else run.summary())
    if run.path is not None:
        print(f"  (full tree: --timings, or {run.path})")


def _timed_command(args: argparse.Namespace, env: Environment, fn: Any) -> Any:
    """Run `fn()`; on failure still show where the time went (stderr), then re-raise."""
    try:
        return fn()
    except MockyardError:
        run = env.last_timings
        if run is not None and not getattr(args, "json", False):
            print(run.summary(), file=sys.stderr)
            if run.path is not None:
                print(f"  (timings of the failed run: {run.path})", file=sys.stderr)
        raise


def _json_out(doc: dict[str, Any], run: timing.Run | None) -> None:
    if run is not None:
        doc["timings"] = run.to_dict()
        if run.path is not None:
            doc["timings_file"] = str(run.path)
    print(json.dumps(doc, indent=2, default=str))


def cmd_up(args: argparse.Namespace) -> int:
    env = Environment.load(args.file, workspace=args.workspace, offline=args.offline,
                           bundle=args.bundle, cache_dir=args.cache)
    result = _timed_command(args, env, env.up)
    if args.json:
        _json_out({"environment": env.name, "created": result.created,
                   "seconds": round(result.seconds, 3),
                   "kubeconfig_secrets": result.wiring.kubeconfig_secrets,
                   "credential_files": result.wiring.credential_files,
                   "exposes": [e.__dict__ for e in result.wiring.exposes],
                   "config_rejected": result.wiring.config_rejected,
                   "clusters": {k: {"name": h.name, "kubeconfig": str(h.kubeconfig)}
                                for k, h in env.clusters.items()}}, result.timings)
        return 1 if result.wiring.config_rejected else 0
    verb = "created" if result.created else "already running; wiring re-applied"
    print(f"environment {env.name} {verb} in {result.seconds:.1f}s")
    for name in result.wiring.kubeconfig_secrets:
        print(f"  kubeconfig Secret {name}")
    for name in result.wiring.credential_files:
        print(f"  credential files Secret {name}")
    for e in result.wiring.exposes:
        print(f"  expose {e.namespace}/{e.name} :{e.node_port} {e.state}: {e.detail}")
    for key, h in env.clusters.items():
        print(f"  {key}: {h.name} kubeconfig {h.kubeconfig}")
    _timings_out(args, result.timings)
    if result.wiring.config_rejected:
        # The environment is up, but not the one the config describes: fail like `wire`.
        _print_config_rejected(result.wiring.config_rejected, "the environment is running")
        return 1
    return 0


def _print_config_rejected(lines: list[str], rest: str) -> None:
    print(f"emulator config rejected (the emulator keeps its last good config; {rest}):",
          file=sys.stderr)
    for line in lines:
        print(f"  {line}", file=sys.stderr)


def cmd_down(args: argparse.Namespace) -> int:
    # Lenient: a branch switch may have removed a file the topology names; `down` needs only
    # the environment's name, its clusters and `env.json`.
    try:
        env = Environment.load(args.file, workspace=args.workspace, lenient=True)
    except TopologyError as e:
        raise TopologyError(e.source, e.problems, hint=(
            (e.hint + "; " if e.hint else "") + "`mockyard down` reads the environment's name "
            "and clusters from this file: restore it (for example from version control), or "
            "pass -f <an earlier copy of it>")) from None
    result = _timed_command(args, env, lambda: env.down(purge=args.purge, force=args.force))
    if args.json:
        _json_out({"environment": env.name, "deleted": result.deleted,
                   "network_removed": result.network_removed, "purged": result.purged,
                   "seconds": round(result.seconds, 3)}, result.timings)
        return 0
    gone = ", ".join(result.deleted) or "no clusters"
    print(
        f"environment {env.name} down in {result.seconds:.1f}s: deleted {gone}"
        + ("; network removed" if result.network_removed else "")
        + ("; folder purged" if result.purged else "")
    )
    _timings_out(args, result.timings)
    return 0


def cmd_wire(args: argparse.Namespace) -> int:
    env = _environment(args)
    report = _timed_command(args, env, env.wire)
    if args.json:
        _json_out({"environment": env.name, "kubeconfig_secrets": report.kubeconfig_secrets,
                   "credential_files": report.credential_files,
                   "exposes": [e.__dict__ for e in report.exposes],
                   "dns_changed": report.dns_changed,
                   "config_rejected": report.config_rejected}, env.last_timings)
        return 1 if report.config_rejected else 0
    for e in report.exposes:
        print(f"expose {e.namespace}/{e.name} :{e.node_port} {e.state}: {e.detail}")
    for name in report.kubeconfig_secrets:
        print(f"kubeconfig Secret {name}")
    for name in report.credential_files:
        print(f"credential files Secret {name}")
    _timings_out(args, env.last_timings)
    if report.config_rejected:
        _print_config_rejected(report.config_rejected, "the rest of the wiring was applied")
        return 1
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    env = _environment(args)
    if args.timings:
        data = timing.load_latest(env.timings_dir, "up")
        if data is None:
            raise MockyardError(f"no recorded `up` for environment {env.name!r} in "
                                f"{env.timings_dir}", hint="run `mockyard up`")
        if args.json:
            print(json.dumps(data, indent=2, default=str))
        else:
            print(f"last `mockyard up` of {env.name} ({data.get('started_at', '?')}):")
            print(timing.tree_from_dict(data))
        return 0
    st = env.status()
    if args.json:
        print(json.dumps(st.to_dict(), indent=2, default=str))
    else:
        print_status(st)
    return 0 if st.healthy else 1


def cmd_topology(args: argparse.Namespace) -> int:
    report = check_topology(args.file)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
        return 0 if report.ok else 1
    print(f"topology {args.file}")
    for line in summary_lines(report.summary):
        print(line)
    if report.ok:
        print("ok: the topology is valid (the machine is not checked here: `mockyard doctor`)")
        return 0
    for p in report.problems:
        print(f"error: {p.line()}")
    print(f"{len(report.problems)} problem(s); fix them and run `mockyard topology check"
          f"{'' if str(args.file) == DEFAULT_TOPOLOGY_FILE else f' -f {args.file}'}` again")
    return 1


def cmd_doctor(args: argparse.Namespace) -> int:
    topology = None
    workspace = args.workspace
    checks: list[Any] = []
    if args.file.exists():
        report = check_topology(args.file)
        if report.ok:
            checks.append(Check("topology", "ok", f"{args.file} is valid (summary: "
                                "`mockyard topology check`)"))
        else:
            checks += [Check("topology", "fail", p.line()) for p in report.problems]
        if report.resolved:
            topology = report.topology
        elif not args.json:
            print("note: the topology has problems; machine checks assume 3 clusters on "
                  "profile modern")
    elif not args.json:
        print(f"note: no topology file {args.file}; assuming 3 clusters on profile modern")
    workspace = (workspace or (topology.base_dir if topology else Path.cwd())).resolve()
    running = False
    if topology is not None:
        running = Environment(topology, workspace=workspace).record() is not None
    checks += run_doctor(
        topology, workspace=workspace, runner=CommandRunner(), already_running=running,
        offline=args.offline, export_ca=args.export_ca, network=not args.no_network,
    )
    if args.json:
        print(json.dumps([c.__dict__ for c in checks], indent=2, default=str))
    else:
        print_checks(checks)
    return 1 if any(c.level == "fail" for c in checks) else 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.config_command == "export":
        env = Environment.load(args.file, workspace=args.workspace, offline=args.offline)
        res = env.export_config(args.out)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            state = "changed" if res["changed"] else "unchanged"
            print(f"config {state}: {res['source']} -> {res['dest']}")
            for g in res["generated"]:
                print(f"  generated {g}")
        return 0
    env = _environment(args)
    result = _timed_command(args, env, lambda: env.push_config(reconcile=not args.no_reconcile))
    failed = None
    if "reconcile" in result:
        failed = result["reconcile"].get("failed") or result["reconcile"].get("error")
    rejected = result.get("rejected") or []
    failed = failed or rejected
    if args.json:
        _json_out(dict(result), env.last_timings)
        return 1 if failed else 0
    state = "changed" if result["changed"] else "unchanged"
    if "source" in result:
        print(f"config {state}: {result['source']} -> {result['dest']}")
    if "jenkins" in result:
        jc = result["jenkins"]["changed"]
        print(f"jenkins config {'changed, re-applied' if jc else 'unchanged'}")
    if "reconcile" in result:
        if rejected:
            print("config rejected (the emulator keeps its last good config):", file=sys.stderr)
            for line in rejected:
                print(f"  {line}", file=sys.stderr)
        else:
            print("reconciled" if not failed else f"reconcile problems: {failed}")
    if args.timings:
        _timings_out(args, env.last_timings)
    return 1 if failed else 0


def cmd_reload(args: argparse.Namespace) -> int:
    env = _environment(args)
    res = env.reload(args.workload, namespace=args.namespace, cluster=args.cluster,
                     timeout=args.timeout)
    if args.json:
        print(json.dumps(res, indent=2, default=str))
        return 0
    verb = "new build rolled out" if res["changed"] else "unchanged image; restarted"
    print(f"{res['workload']} in {res['namespace']} ({res['cluster']}): {verb}, Ready in "
          f"{res['seconds']:.1f}s")
    for line in res["lines"]:
        print(line)
    return 0


def cmd_kubeconfig(args: argparse.Namespace) -> int:
    action = args.files or args.rotate or args.revoke or args.can_i
    if action and args.secret is None and args.cluster is None:
        args.secret = ""  # the only entry
    if args.cluster is not None and args.secret is not None:
        raise MockyardError("give a cluster or --secret, not both",
                            hint="`mockyard kubeconfig <cluster>` or `mockyard kubeconfig "
                            "--secret <namespace>/<secret>`")
    if action and args.secret is None:
        raise MockyardError("--files, --rotate, --revoke and --can-i act on a kubeconfigs "
                            "entry, not a cluster", hint="`--secret <namespace>/<secret>`")
    env = _environment(args)
    if args.secret is not None:
        ref = args.secret or None
        if args.files:
            print(env.host_credential_files(ref))
        elif args.rotate or args.revoke:
            res = env.rotate_credentials(ref, revoke=args.revoke)
            if args.revoke:
                print(f"{res['entry']}: token deleted in {', '.join(res['revoked'])}; calls "
                      "now get 401 until `mockyard kubeconfig --rotate` or `mockyard wire`")
            else:
                print(f"{res['entry']}: new token in {', '.join(res['rotated'])}; the old one "
                      "no longer works")
                for name in [*res["secrets"], *res["host_files"]]:
                    print(f"  rewritten: {name}")
        elif args.can_i:
            for ctx, text in env.can_i(ref, context=args.context,
                                       namespace=args.namespace).items():
                spec = env.kubeconfig_entry(ref)
                print(f"== context {ctx} (cluster {spec.contexts[ctx]}), namespace "
                      f"{args.namespace}")
                print(text.rstrip())
        else:
            print(env.host_kubeconfig(ref))
        return 0
    if args.cluster is None:
        raise MockyardError("give a cluster or --secret",
                            hint=f"clusters: {', '.join(env.clusters)}; kubeconfigs entries: "
                            + (", ".join(f"{s.namespace}/{s.secret}"
                                         for s in env.topology.kubeconfigs) or "none"))
    h = env.cluster(args.cluster)
    if not h.kubeconfig.is_file():
        raise MockyardError(f"no kubeconfig for {args.cluster} yet", hint="run `mockyard up`")
    print(h.kubeconfig)
    return 0


def cmd_kubectl(args: argparse.Namespace) -> int:
    env = _environment(args)
    h = env.cluster(args.cluster)
    if not h.kubeconfig.is_file():
        raise MockyardError(f"no kubeconfig for {args.cluster} yet", hint="run `mockyard up`")
    rest = list(args.args)
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return env.runner.passthrough(["kubectl", "--kubeconfig", str(h.kubeconfig), *rest])


def cmd_cluster(args: argparse.Namespace) -> int:
    from mockyard.cluster import pause

    env = _environment(args)
    h = env.cluster(args.cluster)
    if args.action == "pause":
        changed = pause.pause(env.engine, h, allow_hub=args.force)
        text = (f"{args.cluster} ({h.node_name}) paused: its API server and pods are "
                f"unreachable; `mockyard cluster {args.cluster} resume` brings it back"
                if changed else f"{args.cluster} was already paused")
    else:
        changed = pause.resume(env.engine, h)
        text = (f"{args.cluster} resumed; its API server is ready" if changed
                else f"{args.cluster} was not paused")
    if args.json:
        print(json.dumps({"cluster": args.cluster, "action": args.action,
                          "changed": changed}))
    else:
        print(text)
    return 0


def cmd_dev(args: argparse.Namespace) -> int:
    from mockyard.cli.dev import cmd_dev as run

    return run(args)


COMMANDS = {
    "up": cmd_up,
    "down": cmd_down,
    "wire": cmd_wire,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "topology": cmd_topology,
    "config": cmd_config,
    "reload": cmd_reload,
    "dev": cmd_dev,
    "kubeconfig": cmd_kubeconfig,
    "kubectl": cmd_kubectl,
    "cluster": cmd_cluster,
}


MISTAKEN_COMMANDS = {
    # words that are not commands but name a task (evals/results/2026-11-14-smoke)
    "record": "`mockyard mock new <name> --proxy <base-url>`, then `mockyard mock run --reload` "
              "(steps: `mockyard docs workflows/add-a-mock#a-record-through-the-proxy`); "
              "for a Rollout's status timeline `mockyard rollouts record <cluster>/<ns>/<name>`",
    "capture": "`mockyard mock capture <name>`",
    "proxy": "`mockyard mock new <name> --proxy <base-url>`",
    "new": "`mockyard mock new <name>` (a mock) or `mockyard docs workflows/new-environment` "
           "(a topology)",
    "init": "`mockyard docs workflows/new-environment` (write mockyard.yaml), then "
            "`mockyard topology check`",
    "check": "`mockyard topology check` (the topology file) or `mockyard mock check <name>` "
             "(a mock)",
    "validate": "`mockyard topology check`",
    "run": "`mockyard mock run` (serve mocks) or `mockyard up` (the environment)",
    "stop": "`mockyard mock stop` (a `mock run` host) or `mockyard down` (the environment)",
    "scan": "`mockyard mock scan <source>`",
    "search": "`mockyard docs search <words>`",
    "topics": "`mockyard docs topics`",
    "help": "`mockyard docs workflows/start-here`",
}


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    wanted = _command_name(argv)
    if wanted in MISTAKEN_COMMANDS and wanted not in COMMANDS and wanted not in EXTENSIONS:
        print(f"error: `mockyard {wanted}` is not a command; use {MISTAKEN_COMMANDS[wanted]}",
              file=sys.stderr)
        print(f"hint: `mockyard --help` lists the commands. {START_HERE}", file=sys.stderr)
        return 2
    command: list[str] = []
    if wanted == "dev":
        from mockyard.cli.dev import split_command

        argv, command = split_command(argv)
    if wanted == "docs" and ("--grep" in argv or "-g" in argv):
        # `--grep -i x` (grep's habit) was an argparse error; the match ignores case anyway
        argv = [a for a in argv if a not in ("-i", "--ignore-case")]
    parser = build_parser(argv)
    args = parser.parse_args(argv)
    args.dev_command = command
    if not args.command:
        parser.print_help()
        return 0
    handler = COMMANDS.get(args.command) or getattr(args, "func", None)
    if handler is None:  # an extension placeholder that was not registered
        parser.error(f"unknown command {args.command!r}")
    with _cli_logging(getattr(args, "verbose", False)):
        try:
            return int(handler(args))
        except MockyardError as e:
            print(f"error: {e.message}", file=sys.stderr)
            if e.hint:
                print(f"hint: {e.hint}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("interrupted", file=sys.stderr)
            return 130
