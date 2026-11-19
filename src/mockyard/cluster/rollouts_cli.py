"""`mockyard rollouts ...`: record, drive and time-scale the real Argo Rollouts of a running
environment (docs/testing.md, "Rollouts in tests")."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any

from mockyard.core.errors import MockyardError

RECORD_EPILOG = """\
ROLLOUT is <cluster>/<namespace>/<name> (or <namespace>/<name> when one cluster runs Argo
Rollouts). Recording stops on Ctrl-C, after --for seconds, or once every Rollout reached
--until (a phase, with observedGeneration == generation). One <cluster>.<namespace>.<name>.json
file per Rollout is (re)written after every new entry."""


def _common(p: argparse.ArgumentParser) -> None:
    from mockyard.cluster.topology import DEFAULT_TOPOLOGY_FILE

    p.add_argument("-f", "--file", type=Path, default=Path(DEFAULT_TOPOLOGY_FILE),
                   help=f"topology file (default: ./{DEFAULT_TOPOLOGY_FILE})")
    p.add_argument("--workspace", type=Path, default=None,
                   help="folder holding .mockyard/ and .tools/ (default: the topology's folder)")
    p.add_argument("-v", "--verbose", action="store_true", help="log every command")


def register(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "rollouts", help="Argo Rollouts in tests: record, promote, abort, retry, undo, "
        "pods-ready, time-scale, verdict-mock",
        description="Record, drive and time-scale the real Argo Rollouts of a running "
        "environment (docs/testing.md, \"Rollouts in tests\").")
    sub = parser.add_subparsers(dest="rollouts_command", required=True, metavar="<action>")

    rec = sub.add_parser("record", help="watch Rollouts, write their status timelines as JSON",
                         epilog=RECORD_EPILOG,
                         formatter_class=argparse.RawDescriptionHelpFormatter)
    _common(rec)
    rec.add_argument("rollouts", nargs="+", metavar="ROLLOUT")
    rec.add_argument("-o", "--out", type=Path, default=Path("rollout-timelines"),
                     help="folder for the timeline files (default: ./rollout-timelines)")
    rec.add_argument("--raw", action="store_true",
                     help="keep timestamps and measurements (not normalised)")
    rec.add_argument("--no-times", action="store_true",
                     help="no `t` per entry: only the order (byte-stable fixtures)")
    rec.add_argument("--for", dest="seconds", type=float, default=None, metavar="SECONDS")
    rec.add_argument("--until", default=None, metavar="PHASE",
                     help="stop once every Rollout is current and in PHASE (Healthy, Degraded)")
    rec.set_defaults(rollouts_func=cmd_record)

    for name, help_text in (("promote", "continue past the current pause (kubectl argo "
                                        "rollouts promote)"),
                            ("abort", "abort the update (status.abort=true)"),
                            ("retry", "retry an aborted update (status.abort=false)"),
                            ("undo", "roll back to the previous (or --to-revision) template")):
        p = sub.add_parser(name, help=help_text)
        _common(p)
        p.add_argument("rollout", metavar="ROLLOUT")
        if name == "promote":
            g = p.add_mutually_exclusive_group()
            g.add_argument("--full", action="store_true", help="skip all remaining steps and "
                           "analysis (status.promoteFull)")
            g.add_argument("--skip-current-step", action="store_true")
            g.add_argument("--skip-all-steps", action="store_true")
        if name == "undo":
            p.add_argument("--to-revision", type=int, default=0)
        p.set_defaults(rollouts_func=cmd_drive, action=name)

    pr = sub.add_parser("pods-ready", help="test lever: fail or restore the readiness probes "
                        "of a Rollout's canary (or stable) pods")
    _common(pr)
    pr.add_argument("rollout", metavar="ROLLOUT")
    g = pr.add_mutually_exclusive_group(required=True)
    g.add_argument("--unready", action="store_true")
    g.add_argument("--ready", action="store_true")
    pr.add_argument("--role", default="canary", choices=["canary", "stable", "all"])
    pr.add_argument("--no-wait", action="store_true")
    pr.set_defaults(rollouts_func=cmd_pods_ready)

    ts = sub.add_parser("time-scale", help="run timed pauses, analysis intervals and "
                        "scale-down delays at SCALE x their duration until Ctrl-C")
    _common(ts)
    ts.add_argument("scale", type=float, help="0 < SCALE <= 1, e.g. 0.01 (10 min -> 6 s)")
    ts.add_argument("--cluster", action="append", default=None,
                    help="cluster key (repeatable; default: every cluster with Argo Rollouts)")
    ts.add_argument("--for", dest="seconds", type=float, default=None, metavar="SECONDS")
    ts.set_defaults(rollouts_func=cmd_time_scale)

    vm = sub.add_parser("verdict-mock", help="write the analysis-verdict project mock and its "
                        "example AnalysisTemplates into a mocks folder")
    vm.add_argument("mocks_dir", type=Path, nargs="?", default=Path("mocks"))
    vm.add_argument("--name", default=None, help="mock name (default: analysis-verdict)")
    vm.add_argument("--force", action="store_true")
    vm.set_defaults(rollouts_func=cmd_verdict_mock)
    parser.set_defaults(func=dispatch)
    return parser


def dispatch(args: argparse.Namespace) -> int:
    try:
        return int(args.rollouts_func(args))
    except MockyardError as e:
        print(f"error: {e.message}", file=sys.stderr)
        if e.hint:
            print(f"hint: {e.hint}", file=sys.stderr)
        return 1


def _env(args: argparse.Namespace) -> Any:
    from mockyard.cluster.environment import Environment

    return Environment.load(args.file, workspace=args.workspace)


def rollout_clusters(env: Any) -> list[Any]:
    return [h for h in env.clusters.values() if "argo-rollouts" in h.components]


def resolve(env: Any, ref: str) -> tuple[Any, str, str]:
    """`<cluster>/<namespace>/<name>` or `<namespace>/<name>` -> (handle, namespace, name)."""
    parts = ref.split("/")
    if len(parts) == 3:
        return env.cluster(parts[0]), parts[1], parts[2]
    if len(parts) == 2:
        clusters = rollout_clusters(env)
        if len(clusters) != 1:
            raise MockyardError(f"{ref}: say which cluster",
                                hint="write <cluster>/<namespace>/<name>; clusters with Argo "
                                f"Rollouts: {', '.join(c.key for c in clusters) or 'none'}")
        return clusters[0], parts[0], parts[1]
    raise MockyardError(f"{ref}: expected <cluster>/<namespace>/<name>")


def _wait_interrupt(seconds: float | None, done: Any = None) -> None:
    stop = {"now": False}

    def handler(_sig: int, _frame: Any) -> None:
        stop["now"] = True

    old = signal.signal(signal.SIGINT, handler)
    try:
        deadline = None if seconds is None else time.monotonic() + seconds
        while not stop["now"] and (deadline is None or time.monotonic() < deadline):
            if done is not None and done():
                return
            time.sleep(0.2)
    finally:
        signal.signal(signal.SIGINT, old)


def cmd_record(args: argparse.Namespace) -> int:
    from mockyard.cluster.rollout_record import RolloutRecorder, Target

    env = _env(args)
    targets = []
    for ref in args.rollouts:
        h, ns, name = resolve(env, ref)
        pin = h.profile.argo_rollouts
        targets.append(Target(h.key, h.kubectl, ns, name, pin.version if pin else None))
    rec = RolloutRecorder(targets, args.out, normalised=not args.raw, times=not args.no_times)

    def done() -> bool:
        if args.until is None:
            return False
        for tl in rec.timelines.values():
            ro = tl.rollout or {}
            st = ro.get("status") or {}
            if st.get("phase") != args.until or str(st.get("observedGeneration")) != str(
                    (ro.get("metadata") or {}).get("generation")):
                return False
        return True

    print(f"recording {len(targets)} rollout(s) into {args.out} (Ctrl-C to stop)",
          file=sys.stderr)
    with rec:
        _wait_interrupt(args.seconds, done)
    for t, tl in rec.timelines.items():
        print(f"{args.out / t.file_name}: {len(tl.entries)} entries")
    return 0


def cmd_drive(args: argparse.Namespace) -> int:
    env = _env(args)
    h, ns, name = resolve(env, args.rollout)
    probe = h.rollout(name, namespace=ns)
    if args.action == "promote":
        sent = probe.promote(full=args.full, skip_current_step=args.skip_current_step,
                             skip_all_steps=args.skip_all_steps)
        print(f"rollout '{name}' promoted: {json.dumps(sent)}")
    elif args.action == "abort":
        probe.abort()
        print(f"rollout '{name}' aborted")
    elif args.action == "retry":
        probe.retry()
        print(f"rollout '{name}' restarted")
    else:
        rev = probe.undo(args.to_revision)
        print(f"rollout '{name}' undo to revision {rev}")
    return 0


def cmd_pods_ready(args: argparse.Namespace) -> int:
    env = _env(args)
    h, ns, name = resolve(env, args.rollout)
    pods = h.rollout(name, namespace=ns).set_pods_ready(bool(args.ready), role=args.role,
                                                        wait=not args.no_wait)
    state = "ready" if args.ready else "unready"
    print(f"{state}: {', '.join(pods) or 'no pods'}")
    return 0


def cmd_time_scale(args: argparse.Namespace) -> int:
    from mockyard.cluster.rollout_time import Cluster, RolloutAccelerator

    env = _env(args)
    handles = ([env.cluster(k) for k in args.cluster] if args.cluster
               else rollout_clusters(env))
    if not handles:
        raise MockyardError("no cluster runs Argo Rollouts")

    def show(a: dict[str, Any]) -> None:
        detail = {k: v for k, v in a.items() if k not in ("time", "action", "scale")}
        print(f"{time.strftime('%H:%M:%S')} {a['action']} {json.dumps(detail)}", flush=True)

    acc = RolloutAccelerator([Cluster(h.key, h.kubectl) for h in handles], 1.0, on_action=show)
    acc.scale = args.scale
    print(f"time scale {args.scale:g} on {', '.join(h.key for h in handles)} (Ctrl-C to stop)",
          file=sys.stderr)
    with acc:
        _wait_interrupt(args.seconds)
    for err in acc.errors:
        print(f"warning: {err}", file=sys.stderr)
    return 0


def cmd_verdict_mock(args: argparse.Namespace) -> int:
    from mockyard.cluster.rollout_verdict import DEFAULT_NAME, write_verdict_mock

    dest = write_verdict_mock(args.mocks_dir, args.name or DEFAULT_NAME, force=args.force)
    print(f"wrote {dest}/ (mock.py, mock.yaml, analysistemplate.yaml)")
    print(f"next: add `{dest.name}` to emulators.expose_to_targets, apply "
          f"{dest / 'analysistemplate.yaml'} where the Rollout runs, then "
          f"`yard.rollouts.verdict(key, 'fail')` in a test")
    return 0
