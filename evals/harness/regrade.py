"""`run.py --regrade <results dir>`: re-run the current graders over a stored pass, no agent.

Per run of each `iteration-N/` (or of one iteration folder): a fresh workspace gets the case's
scaffold, then the run's stored `outputs/` (files it created or changed; `_deleted.txt` lists
removals), and the case's current `grade.py` grades it with the stored `transcript.jsonl`. The
original results are not touched: the new `grading.json`, `grader-output.txt` and `regrade.json`
(before/after per run), `runs.jsonl`, `summary.md` and `benchmark.json`/`.md` go to
`<results dir>/regraded-<date>/iteration-N/`, in the same layout. Agent metrics (turns, cost,
limits) are kept as stored; a run passes when every assertion passes and it hit no limit.

The scaffold comes from the current fixtures, or with `--fixtures-rev REV` from `evals/fixtures/`
at that git revision (the fixtures the agent saw), so a later fixture edit (a stamped spec)
does not fail a stored mock. A run whose stored outputs lack what the grader needs (no
`outputs/`, no transcript) is graded as it is, and the change list says so.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

from .cases import EVALS_DIR, FIXTURES_DIR, REPO_ROOT, Case, discover
from .grading import run_grader
from .results import (
    RunRecord,
    load_records,
    run_dir,
    write_benchmark,
    write_json,
    write_records,
    write_summary,
)
from .resummarize import iteration_dirs, stored_header
from .workspace import create_workspace, remove_workspace, run_scaffold


@contextmanager
def fixtures_at(rev: str | None) -> Iterator[Path]:
    """`evals/fixtures` now, or as of git revision `rev` (extracted to a temporary folder)."""
    if rev is None:
        yield FIXTURES_DIR
        return
    tmp = Path(tempfile.mkdtemp(prefix="mockyard-regrade-fixtures-"))
    try:
        rel = FIXTURES_DIR.relative_to(REPO_ROOT).as_posix()
        archive = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", rev, rel],
            capture_output=True,
            check=True,
        ).stdout
        tar_path = tmp / "fixtures.tar"
        tar_path.write_bytes(archive)
        with tarfile.open(tar_path) as tar:
            tar.extractall(tmp, filter="data")
        yield tmp / rel
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def apply_outputs(outputs: Path, work: Path) -> list[str]:
    """Lay a run's stored outputs over a scaffolded workspace; returns notes."""
    notes = []
    if not outputs.is_dir():
        return ["no outputs/ stored: graded on the bare scaffold"]
    for item in sorted(outputs.rglob("*")):
        rel = item.relative_to(outputs)
        if not item.is_file() or rel.as_posix() == "_deleted.txt":
            continue
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
    deleted = outputs / "_deleted.txt"
    if deleted.is_file():
        for line in deleted.read_text().splitlines():
            target = work / line.strip()
            if line.strip() and target.is_file():
                target.unlink()
    return notes


def regrade_run(case: Case, rdir: Path, python: str, fixtures: Path) -> tuple[Any, list[str]]:
    notes: list[str] = []
    ws = create_workspace(f"regrade-{case.slug}")
    try:
        _scaffold(case, ws, fixtures)
        notes += apply_outputs(rdir / "outputs", ws.work)
        transcript = (rdir / "transcript.jsonl").resolve()
        if not transcript.exists():
            notes.append("no transcript.jsonl stored: graded with an empty one")
            transcript = ws.tmp / "empty-transcript.jsonl"
            transcript.write_text("")
        return run_grader(case, ws.work, transcript, python), notes
    finally:
        remove_workspace(ws)


def _scaffold(case: Case, ws: Any, fixtures: Path) -> None:
    if fixtures == FIXTURES_DIR:
        run_scaffold(case, ws)
        return
    import os

    env = {**os.environ, "FIXTURES": str(fixtures), "CASE_DIR": str(case.path)}
    if case.scaffold is not None:
        subprocess.run(
            ["bash", str(case.scaffold)], cwd=ws.work, env=env, check=True, timeout=120
        )


def _status(passed: bool, failed: list[str]) -> str:
    return "PASS" if passed else f"FAIL {failed}"


def regrade_iteration(
    iteration_dir: Path,
    out_dir: Path,
    python: str,
    fixtures: Path,
    cases: dict[str, Case],
    log: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    records = load_records(iteration_dir)
    new_records: list[RunRecord] = []
    changes: list[dict[str, Any]] = []
    for r in records:
        if r.skipped:
            new_records.append(r)
            continue
        label = f"{r.case} {r.model} {r.arm} #{r.run_number}"
        rdir = run_dir(iteration_dir, r.case_slug, r.model, r.arm, r.run_number)
        out_rdir = run_dir(out_dir, r.case_slug, r.model, r.arm, r.run_number)
        case = cases.get(r.case)
        old_grading = _read_json(rdir / "grading.json")
        before = {e.get("id") or e["text"]: e["passed"]
                  for e in old_grading.get("expectations", [])}
        if case is None or not rdir.is_dir():
            log(f"  {label}: {'no such case now' if case is None else 'no run folder'}; kept")
            new_records.append(r)
            continue
        if case.is_live or r.live:
            log(f"  {label}: live case: its grader reads the live environment, which was torn "
                "down after the run; not re-graded (kept as graded then)")
            new_records.append(r)
            continue
        verdict, notes = regrade_run(case, rdir, python, fixtures)
        after = {a.get("id", a["text"]): a["passed"] for a in verdict.assertions}
        n = replace(
            r,
            run_dir=str(out_rdir),
            assertions_total=len(verdict.assertions),
            assertions_passed=sum(1 for a in verdict.assertions if a["passed"]),
            failed_assertions=verdict.failed_ids,
            grader_error=verdict.error,
            grader_seconds=round(verdict.duration_seconds, 1),
            signals=dict(verdict.signals),
            passed=verdict.passed and not verdict.error and r.limit_hit is None,
        )
        new_records.append(n)
        flipped = sorted(k for k in after if k in before and before[k] != after[k])
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        change = {
            "run": label,
            "before": {"passed": r.passed, "failed": r.failed_assertions},
            "after": {"passed": n.passed, "failed": n.failed_assertions},
            "flipped": {k: ("pass" if after[k] else "fail") for k in flipped},
            "added": {k: ("pass" if after[k] else "fail") for k in added},
            "removed": removed,
            "notes": notes,
            "grader_error": verdict.error,
        }
        changes.append(change)
        grading = dict(old_grading)
        grading.update(
            expectations=[
                {"text": a["text"], "passed": a["passed"], "evidence": a.get("evidence", ""),
                 "id": a.get("id")}
                for a in verdict.assertions
            ],
            summary={
                "passed": n.assertions_passed,
                "failed": n.assertions_total - n.assertions_passed,
                "total": n.assertions_total,
                "pass_rate": round(n.assertions_passed / n.assertions_total, 4)
                if n.assertions_total else 0.0,
            },
            signals=n.signals,
            run_passed=n.passed,
            grader_error=n.grader_error,
            regraded={"from": str(rdir), "on": date.today().isoformat()},
        )
        if n.passed:
            grading.pop("failure", None)
        write_json(out_rdir / "grading.json", grading)
        write_json(out_rdir / "regrade.json", change)
        (out_rdir / "grader-output.txt").write_text(verdict.raw)
        if r.passed != n.passed or flipped or added or removed or notes or verdict.error:
            parts = [f"{_status(r.passed, r.failed_assertions)} -> "
                     f"{_status(n.passed, n.failed_assertions)}"]
            parts += [f"{k} now {v}" for k, v in change["flipped"].items()]
            parts += [f"new {k}: {v}" for k, v in change["added"].items()]
            parts += [f"gone {k}" for k in removed]
            parts += notes + ([f"grader error: {verdict.error}"] if verdict.error else [])
            log(f"  {label}: " + "; ".join(parts))
    out_dir.mkdir(parents=True, exist_ok=True)
    write_records(out_dir, new_records)
    header = stored_header(iteration_dir, f"{iteration_dir.parent.name} {iteration_dir.name}")
    header["regraded"] = (f"{date.today().isoformat()} with the current graders over the stored "
                          f"outputs and transcripts of {iteration_dir} (no agent ran)")
    write_summary(out_dir, new_records, header)
    write_benchmark(out_dir, new_records, "mockyard")
    before_pass = sum(1 for r in records if not r.skipped and r.passed)
    after_pass = sum(1 for r in new_records if not r.skipped and r.passed)
    total = sum(1 for r in records if not r.skipped)
    log(f"{iteration_dir}: {before_pass}/{total} -> {after_pass}/{total} passed; "
        f"written to {out_dir}")
    return changes


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def regrade(
    path: Path,
    python: str,
    *,
    fixtures_rev: str | None = None,
    log: Callable[[str], None] = print,
    cases: list[Case] | None = None,
) -> list[dict[str, Any]]:
    """Regrade every iteration under `path` (with the current cases, or `cases`); returns the
    per-run changes."""
    dirs = iteration_dirs(path.resolve())  # the grader runs in the case folder
    if not dirs:
        raise FileNotFoundError(f"{path}: no runs.jsonl here or in iteration-*/")
    by_id = {c.id: c for c in (cases if cases is not None else discover(EVALS_DIR, "*", "*", []))}
    stamp = f"regraded-{date.today().isoformat()}"
    changes = []
    with fixtures_at(fixtures_rev) as fixtures:
        for d in dirs:
            out = d.parent / stamp / d.name
            changes += regrade_iteration(d, out, python, fixtures, by_id, log)
    return changes
