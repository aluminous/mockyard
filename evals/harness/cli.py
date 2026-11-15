"""Command line: `uv run python evals/run.py ...` (see evals/README.md)."""

from __future__ import annotations

import argparse
import shutil
import signal
import sys
from datetime import date
from pathlib import Path

from .budget import Budget
from .cases import EVALS_DIR, REPO_ROOT, discover
from .drivers import DRIVERS
from .live import LiveSafetyError
from .live import preflight as live_preflight
from .models import MODELS, resolve_model
from .results import (
    load_records,
    next_iteration,
    write_benchmark,
    write_records,
    write_summary,
)
from .resummarize import resummarize
from .runner import (
    ARMS,
    Runner,
    plan_runs,
    preflight,
    skill_info,
    snapshot_skill,
    write_eval_metadata,
)
from .selfcheck import run_selfcheck
from .services import make_golden
from .workspace import prepare_tool_env


def default_skill_dir() -> Path:
    real = REPO_ROOT / "skills" / "mockyard"
    return real if (real / "SKILL.md").exists() else REPO_ROOT / "skills" / "add-a-mock"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evals/run.py", description="Mockyard agent-skill evals")
    p.add_argument("--suite", default="*", help="suite glob (mock, topology, ...)")
    p.add_argument("--case", default="*", help="case glob (name or suite/name)")
    p.add_argument(
        "--tag",
        action="append",
        default=None,
        help="only cases with this tag in prompt.md's `tags:` (repeatable or comma-separated: "
        "a case needs any one of them); combined with --suite/--case",
    )
    p.add_argument(
        "--model",
        action="append",
        default=None,
        help=f"model alias or id, repeatable or comma-separated ({', '.join(MODELS)}); "
        "default haiku",
    )
    p.add_argument("--arm", choices=[*ARMS, "both"], default="both")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument(
        "--max-cost-usd",
        type=float,
        default=None,
        help="cumulative ceiling: no new run starts once reached",
    )
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="results folder (default evals/results/<date>-run); iteration-N inside",
    )
    p.add_argument("--iteration", type=int, default=None, help="default: the next free one")
    p.add_argument(
        "--skill-dir",
        type=Path,
        default=None,
        help="skill folder installed for the with_skill arm (default skills/mockyard, "
        "else the stand-in skills/add-a-mock)",
    )
    p.add_argument("--driver", choices=sorted(DRIVERS), default="claude-code")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--keep-workspaces", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="print the plan, run nothing")
    p.add_argument(
        "--no-preflight",
        action="store_true",
        help="skip the haiku run that proves the agent can execute mockyard",
    )
    p.add_argument("--list", action="store_true", help="list cases")
    p.add_argument(
        "--self-check",
        action="store_true",
        help="grade reference/ and wrong/ solutions of each case (no agent)",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="with --self-check: also self-check the live cases (brings environments up, "
        "one at a time; also implied by --tag live)",
    )
    p.add_argument(
        "--make-golden",
        action="store_true",
        help="run each case's fixture service and rewrite hidden/golden.json",
    )
    p.add_argument(
        "--summarize",
        type=Path,
        default=None,
        help="re-read the stored transcripts of a results folder (or one iteration-N) and "
        "rewrite the per-run metrics, summary.md and benchmark.json/md; no agent, no grading",
    )
    p.add_argument(
        "--regrade",
        type=Path,
        default=None,
        help="re-run the current graders over a stored pass (a results folder or one "
        "iteration-N): its outputs/ and transcripts, no agent; writes "
        "<results>/regraded-<date>/iteration-N/ and prints the per-run changes",
    )
    p.add_argument(
        "--fixtures-rev",
        default=None,
        help="with --regrade: scaffold from evals/fixtures at this git revision (the fixtures "
        "the stored runs saw), not the current ones",
    )
    return p


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def main(argv: list[str] | None = None) -> int:
    # `kill` or a closed terminal must tear a live environment down like Ctrl-C does.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _interrupt)
    args = parser().parse_args(argv)
    tags = [t for value in (args.tag or []) for t in value.split(",") if t]
    cases = discover(EVALS_DIR, args.suite, args.case, tags)
    if args.list:
        for c in cases:
            print(
                f"{c.id}\ttags={','.join(c.tags)} max_turns={c.max_turns} "
                f"timeout={c.timeout_seconds}s "
                f"tools={','.join(c.allowed_tools)} network={c.network}"
                + (f" live=env:{c.live.env},reuse:{c.live.reuse}" if c.is_live else "")
            )
        return 0
    if args.summarize:
        try:
            resummarize(args.summarize)
        except FileNotFoundError as e:
            print(e, file=sys.stderr)
            return 2
        return 0
    if args.regrade:
        from .regrade import regrade

        tool_env = prepare_tool_env()
        try:
            regrade(args.regrade, str(tool_env.python), fixtures_rev=args.fixtures_rev)
        except FileNotFoundError as e:
            print(e, file=sys.stderr)
            return 2
        return 0
    if not cases:
        print("no cases match", file=sys.stderr)
        return 2
    if args.make_golden:
        for c in cases:
            if (c.path / "hidden" / "requests.yaml").exists():
                print(f"{c.id}: wrote {make_golden(c)}")
        return 0
    tool_env = prepare_tool_env()
    live_cases = [c for c in cases if c.is_live]
    with_live = bool(live_cases) and (args.live or "live" in tags)
    if args.self_check:
        if with_live:
            pre = live_preflight(live_cases, tool_env)
            print("\n".join(f"live preflight: {line}" for line in pre.lines))
            if not pre.ok:
                print("live preflight FAILED: nothing was started", file=sys.stderr)
                return 2
        timings: list[dict] = []
        try:
            sc = run_selfcheck(cases, str(tool_env.python), live=with_live, tool_env=tool_env,
                               timings=timings)
        except LiveSafetyError as e:
            print(f"\nSTOPPED: {e}", file=sys.stderr)
            return 3
        print("\n".join(sc.lines()))
        if timings:
            print("live timings (seconds):")
            for row in timings:
                print("  " + " ".join(f"{k}={v}" for k, v in row.items() if v is not None))
        print("self-check:", "ok" if sc.ok else "FAILED")
        return 0 if sc.ok else 1

    models = [m for value in (args.model or ["haiku"]) for m in value.split(",") if m]
    for m in models:
        resolve_model(m)
    arms = list(ARMS) if args.arm == "both" else [args.arm]
    skill_dir = (args.skill_dir or default_skill_dir()).resolve()
    if "with_skill" in arms and not (skill_dir / "SKILL.md").exists():
        print(f"{skill_dir}: no SKILL.md", file=sys.stderr)
        return 2
    plans = plan_runs(cases, models, arms, args.runs)
    out = (args.out or EVALS_DIR / "results" / f"{date.today().isoformat()}-run").resolve()
    iteration = args.iteration or next_iteration(out)
    iteration_dir = out / f"iteration-{iteration}"
    info = skill_info(skill_dir) if "with_skill" in arms else None
    print(f"{len(plans)} run(s) -> {iteration_dir}")
    if info and info["stand_in"]:
        print(f"NOTE: the with_skill arm uses the STAND-IN skill {skill_dir} (not skills/mockyard)")
    for p in plans:
        print(f"  {p.label}" + ("  [live: serial, own environment]" if p.case.is_live else ""))
    planned_live = sorted({p.case.id: p.case for p in plans if p.case.is_live}.values(),
                          key=lambda c: c.id)
    if planned_live:
        pre = live_preflight(planned_live, tool_env)
        print("\n".join(f"live preflight: {line}" for line in pre.lines))
        if not pre.ok:
            print("live preflight FAILED: no run was started", file=sys.stderr)
            return 2
    if args.dry_run:
        return 0
    driver = DRIVERS[args.driver]()
    ok, why = driver.available()
    if not ok:
        print(f"driver {args.driver} unavailable: {why}", file=sys.stderr)
        return 2
    budget = Budget(args.max_cost_usd)
    if args.driver == "claude-code" and not args.no_preflight:
        ok, evidence, cost = preflight(
            driver,
            tool_env.path_value(),
            tool_env.read_paths,
            out / "preflight",
            resolve_model("haiku"),
        )
        budget.add(cost)
        print(f"preflight: {'ok' if ok else 'FAILED'} ({cost} USD): {evidence}")
        if not ok:
            print(
                "the agent cannot run mockyard in the sandbox; fix the harness first",
                file=sys.stderr,
            )
            return 2
    # One copy of the skill for the whole pass: edits to the folder while it runs do not leak
    # into later runs (three skill digests appeared within one pass before this).
    snapshot = snapshot_skill(skill_dir) if info else None
    if snapshot is not None:  # the digest of what the runs get, under the source folder's name
        info = {**skill_info(snapshot), "dir": str(skill_dir)}
    runner = Runner(
        driver=driver,
        iteration_dir=iteration_dir,
        skill_dir=snapshot or skill_dir,
        skill_record=info,
        budget=budget,
        path_value=tool_env.path_value(),
        grader_python=str(tool_env.python),
        read_allow=tool_env.read_paths,
        keep_workspaces=args.keep_workspaces,
        tool_env=tool_env,
    )
    iteration_dir.mkdir(parents=True, exist_ok=True)
    records = load_records(iteration_dir)
    stopped = None
    try:
        records += runner.execute(plans, args.concurrency)
    except LiveSafetyError as e:
        stopped = e
        print(f"\nSTOPPED THE PASS: {e}", file=sys.stderr)
    finally:
        if snapshot is not None:
            shutil.rmtree(snapshot.parent, ignore_errors=True)
        write_records(iteration_dir, records)
        write_eval_metadata(iteration_dir, plans, records)
        header = {
            "title": f"{out.name} iteration {iteration}",
            "driver": f"{args.driver} ({why})",
            "models": ", ".join(f"{m}={resolve_model(m)}" for m in models),
            "skill": f"{info['dir']} sha256:{info['sha256']} (snapshot taken at the start of "
            "the pass, used by every run)"
            + (" (STAND-IN: not skills/mockyard)" if info["stand_in"] else "")
            if info
            else "-",
            "mockyard venv": f"{tool_env.venv} (source digest {tool_env.digest})",
            "budget": f"{budget.spent:.3f} of {budget.max_usd} USD"
            + (" (includes estimates)" if budget.estimated else ""),
            "skipped (budget)": ", ".join(budget.refused) or "none",
        }
        write_summary(iteration_dir, records, header)
        how = write_benchmark(iteration_dir, records, "mockyard")
        print(f"benchmark: {how}")
        print(f"summary: {iteration_dir / 'summary.md'}")
    return 3 if stopped else 0
