"""Grader self-check: no agent. Per case, the grader must
* pass the hidden `reference/` solution laid over a fresh scaffold;
* fail the bare scaffold (nothing done);
* fail each `wrong/<variant>/` (reference + the variant's files) and, among the failed
  assertions, name every id the variant's `variant.yaml` lists under `expect_failed`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .cases import Case
from .grading import Verdict, run_grader
from .workspace import (
    SKIP_DIRS,
    Workspace,
    create_workspace,
    kill_processes_in,
    remove_workspace,
    run_scaffold,
)

OVERLAY_SKIP = {"variant.yaml", "transcript.jsonl", "solve.sh"}


@dataclass
class CheckResult:
    case: str
    label: str
    ok: bool
    detail: str
    verdict: Verdict | None = None


@dataclass
class SelfCheck:
    results: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(r.ok for r in self.results)

    def lines(self) -> list[str]:
        return [
            f"{'ok  ' if r.ok else 'FAIL'} {r.case} [{r.label}] {r.detail}" for r in self.results
        ]


def overlay(src: Path, dest: Path) -> None:
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        if rel.parts[0] in OVERLAY_SKIP or not item.is_file():
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)


def grade_layout(
    case: Case,
    layers: list[Path],
    python: str,
    remove: list[str] | None = None,
    transcript: Path | None = None,
) -> Verdict:
    ws = create_workspace(f"selfcheck-{case.slug}")
    try:
        run_scaffold(case, ws)
        for layer in layers:
            overlay(layer, ws.work)
        for rel in remove or []:
            target = ws.work / rel
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        if transcript is None:
            transcript = ws.tmp / "empty-transcript.jsonl"
            transcript.write_text("")
        return run_grader(case, ws.work, transcript, python)
    finally:
        remove_workspace(ws)


def check_case(case: Case, python: str) -> list[CheckResult]:
    out = []
    ref = case.path / "reference"
    if not ref.is_dir():
        return [CheckResult(case.id, "reference", False, "no reference/ solution")]
    ref_transcript = ref / "transcript.jsonl"
    v = grade_layout(
        case, [ref], python, transcript=ref_transcript if ref_transcript.exists() else None
    )
    out.append(
        CheckResult(
            case.id,
            "reference",
            v.passed and not v.error,
            "passes" if v.passed else f"FAILS: {v.error or v.failed_ids}",
            v,
        )
    )
    v = grade_layout(case, [], python)
    out.append(
        CheckResult(
            case.id,
            "scaffold-only",
            not v.passed and not v.error,
            f"fails as expected: {v.failed_ids}" if not v.passed else "PASSES with nothing done",
            v,
        )
    )
    variants = sorted(p for p in (case.path / "wrong").glob("*") if p.is_dir())
    if len(variants) < 2:
        out.append(
            CheckResult(
                case.id, "wrong", False, f"needs at least two wrong variants, has {len(variants)}"
            )
        )
    for variant in variants:
        if not (variant / "variant.yaml").is_file():
            out.append(CheckResult(case.id, f"wrong/{variant.name}", False, "no variant.yaml"))
            continue
        meta = yaml.safe_load((variant / "variant.yaml").read_text()) or {}
        expected = set(meta.get("expect_failed") or [])
        transcript = variant / "transcript.jsonl"
        v = grade_layout(
            case,
            [ref, variant],
            python,
            remove=meta.get("remove"),
            transcript=transcript if transcript.exists() else None,
        )
        missing = expected - set(v.failed_ids)
        ok = (not v.passed) and not v.error and not missing and bool(expected)
        detail = (
            f"fails for the right reason {sorted(expected)}"
            if ok
            else f"passed={v.passed} error={v.error} failed={v.failed_ids} "
            f"missing={sorted(missing)}"
        )
        extra = set(v.failed_ids) - expected
        if ok and extra:
            detail += f" (also failed: {sorted(extra)})"
        out.append(CheckResult(case.id, f"wrong/{variant.name}", ok, detail, v))
    return out


def run_selfcheck(
    cases: list[Case],
    python: str,
    *,
    live: bool = False,
    tool_env: object | None = None,
    log: Callable[[str], None] = lambda s: print(s, flush=True),
    timings: list[dict] | None = None,
) -> SelfCheck:
    """Offline cases always; live cases only with `live` (they bring environments up)."""
    sc = SelfCheck()
    for case in cases:
        if case.is_live:
            if live:
                sc.results += check_live_case(case, python, tool_env, log=log,
                                              timings=timings)
            else:
                sc.results.append(CheckResult(case.id, "live", True,
                                              "skipped (live: run with --live or --tag live)"))
            continue
        sc.results += check_case(case, python)
    return sc


# ---- live cases ------------------------------------------------------------------------------

@dataclass
class LiveVariant:
    label: str
    folder: Path | None  # reference/ or wrong/<v>/; None: the bare starting state
    expect_pass: bool
    expect_failed: set[str] = field(default_factory=set)
    recreates: bool = False


def live_variants(case: Case) -> tuple[list[LiveVariant], list[CheckResult]]:
    problems: list[CheckResult] = []
    out = [LiveVariant("scaffold-only", None, False)]
    ref = case.path / "reference"
    if not (ref / "solve.sh").is_file():
        problems.append(CheckResult(case.id, "reference", False, "no reference/solve.sh"))
    else:
        out.append(LiveVariant("reference", ref, True))
    wrong = []
    for v in sorted(p for p in (case.path / "wrong").glob("*") if p.is_dir()):
        meta_file = v / "variant.yaml"
        if not meta_file.is_file() or not (v / "solve.sh").is_file():
            problems.append(CheckResult(case.id, f"wrong/{v.name}", False,
                                        "needs variant.yaml and solve.sh"))
            continue
        meta = yaml.safe_load(meta_file.read_text()) or {}
        wrong.append(LiveVariant(f"wrong/{v.name}", v, False, set(meta.get("expect_failed")
                                                                  or []),
                                 bool(meta.get("recreates"))))
    if len(wrong) < 2:
        problems.append(CheckResult(case.id, "wrong", False,
                                    f"needs at least two wrong variants, has {len(wrong)}"))
    # A variant that recreates the environment goes last when the environment is reused.
    return out + sorted(wrong, key=lambda w: (w.recreates, w.label)), problems


def file_snapshot(root: Path) -> dict[str, bytes]:
    out = {}
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root)
        if f.is_file() and not f.is_symlink() and not (set(rel.parts) & SKIP_DIRS):
            out[str(rel)] = f.read_bytes()
    return out


def restore_files(root: Path, saved: dict[str, bytes]) -> None:
    """Put the workspace's files back as they were after setup (environment folders kept)."""
    for f in sorted(root.rglob("*"), reverse=True):
        rel = f.relative_to(root)
        if set(rel.parts) & SKIP_DIRS:
            continue
        if f.is_file() and str(rel) not in saved:
            f.unlink()
        elif f.is_dir() and not any(f.iterdir()):
            f.rmdir()
    for rel, data in saved.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_bytes() != data:
            target.write_bytes(data)


def solve(run: object, variant: LiveVariant, log_path: Path) -> tuple[int, float]:
    """Overlay the variant's files and run its solve.sh with the agent's shims first on PATH
    (so the scripted solution goes through the same broker and policy as an agent)."""
    if variant.folder is None:
        return 0, 0.0
    overlay(variant.folder, run.ws.work)  # type: ignore[attr-defined]
    env = {**run.host_env(), "PATH": run.path_value(),  # type: ignore[attr-defined]
           "CASE_DIR": str(run.case.path), "VARIANT_DIR": str(variant.folder),  # type: ignore[attr-defined]
           "RUN_PREFIX": run.prefix, "ENV_NAME": run.env_name}  # type: ignore[attr-defined]
    start = time.monotonic()
    with log_path.open("a") as f:
        f.write(f"\n==== {variant.label}\n")
        f.flush()
        proc = subprocess.run(["zsh", str(variant.folder / "solve.sh")],
                              cwd=run.ws.work, env=env, stdout=f,  # type: ignore[attr-defined]
                              stderr=subprocess.STDOUT, timeout=1200)
    return proc.returncode, round(time.monotonic() - start, 1)


def judge_live(case: Case, variant: LiveVariant, v: Verdict, solve_code: int) -> CheckResult:
    if variant.expect_pass:
        ok = v.passed and not v.error and solve_code == 0
        detail = "passes" if ok else f"FAILS: solve exit {solve_code}; {v.error or v.failed_ids}"
    elif variant.folder is None:
        ok = not v.passed and not v.error
        detail = f"fails as expected: {v.failed_ids}" if ok else (
            f"PASSES with nothing done (error={v.error})")
    else:
        missing = variant.expect_failed - set(v.failed_ids)
        ok = (not v.passed and not v.error and not missing and bool(variant.expect_failed))
        detail = (f"fails for the right reason {sorted(variant.expect_failed)}" if ok else
                  f"passed={v.passed} error={v.error} failed={v.failed_ids} "
                  f"missing={sorted(missing)} solve exit {solve_code}")
        extra = set(v.failed_ids) - variant.expect_failed
        if ok and extra:
            detail += f" (also failed: {sorted(extra)})"
    return CheckResult(case.id, variant.label, ok, detail, v)


def check_live_case(case: Case, python: str, tool_env: object, *,
                    log: Callable[[str], None] = print,
                    timings: list[dict] | None = None,
                    out_dir: Path | None = None) -> list[CheckResult]:
    from .live import live_run, new_prefix
    from .workspace import temp_base

    variants, results = live_variants(case)
    out_root = out_dir or Path(temp_base()) / f"mockyard-eval-selfcheck-{case.slug}"
    out_root.mkdir(parents=True, exist_ok=True)
    reuse = bool(case.live.reuse)
    groups = [variants] if reuse else [[v] for v in variants]
    for group in groups:
        prefix = new_prefix()
        ws: Workspace = create_workspace(f"selfcheck-{case.slug}-{prefix}")
        out = out_root / prefix
        try:
            run_scaffold(case, ws, extra_env={"RUN_PREFIX": prefix})
            t0 = time.monotonic()
            with live_run(case, ws, tool_env, out, log=log, prefix=prefix) as run:  # type: ignore[arg-type]
                bring_up = round(time.monotonic() - t0, 1)
                saved = file_snapshot(ws.work)
                for i, variant in enumerate(group):
                    row: dict = {"case": case.id, "variant": variant.label, "prefix": prefix,
                                 "bring_up_s": bring_up if i == 0 else None}
                    if i > 0:
                        t = time.monotonic()
                        restore_files(ws.work, saved)
                        run.setup("reset")
                        row["reset_s"] = round(time.monotonic() - t, 1)
                    run.agent_starting()
                    code, row["solve_s"] = solve(run, variant, out / "solve.log")
                    run.agent_finished()
                    transcript = (variant.folder / "transcript.jsonl"
                                  if variant.folder and (variant.folder /
                                                         "transcript.jsonl").exists()
                                  else None)
                    if transcript is None:
                        transcript = ws.tmp / "empty-transcript.jsonl"
                        transcript.write_text("")
                    t = time.monotonic()
                    v = run_grader(case, ws.work, transcript, python, timeout=900,
                                   env=run.grader_env())
                    row["grade_s"] = round(time.monotonic() - t, 1)
                    (out / f"grade-{variant.label.replace('/', '-')}.json").write_text(v.raw)
                    res = judge_live(case, variant, v, code)
                    results.append(res)
                    row["ok"] = res.ok
                    spent = ", ".join(f"{k} {x}" for k, x in row.items()
                                      if k.endswith("_s") and x is not None)
                    log(f"{'ok  ' if res.ok else 'FAIL'} {case.id} [{variant.label}] "
                        f"{res.detail}  ({spent})")
                    if timings is not None:
                        timings.append(row)
            if timings is not None and timings:
                timings[-1]["teardown_s"] = run.teardown_report.get("seconds")
        finally:
            kill_processes_in(ws.root)
            if not os.environ.get("MOCKYARD_EVALS_KEEP_SELFCHECK"):
                remove_workspace(ws)
    return results
