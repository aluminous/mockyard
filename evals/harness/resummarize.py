"""`run.py --summarize <dir>`: recompute a stored pass's metrics from its transcripts.

Re-reads each run's `transcript.jsonl` with the current parser (harness/transcript.py),
rewrites the transcript-derived fields in `runs.jsonl`, `run.json`, `grading.json`
(`execution_metrics`) and `timing.json` (`total_tokens`), then regenerates `summary.md`,
`benchmark.json` and `benchmark.md`. Nothing is re-graded and no agent runs: assertions,
pass/fail, limits, wall time and grader time stay as stored. Safe to re-run: a second pass
changes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .results import (
    RunRecord,
    load_records,
    run_dir,
    set_agent_metrics,
    write_benchmark,
    write_json,
    write_records,
    write_summary,
)
from .transcript import Metrics, metrics

METRIC_FIELDS = (
    "turns",
    "usage",
    "tokens",
    "tools",
    "skills_invoked",
    "cost_usd",
    "cost_source",
    "result_events",
)
# result_events is not compared: records written before it existed hold 0 for "unknown"
SHOWN = ("turns", "tokens", "cost_usd", "cost_source", "tools", "skills_invoked")
METRICS_NOTE = (
    "re-read from each run's transcript.jsonl by `run.py --summarize` "
    "(turns and tokens summed over all result events)"
)


def iteration_dirs(path: Path) -> list[Path]:
    """`path` itself when it is an iteration folder, else its `iteration-*` folders."""
    if (path / "runs.jsonl").exists():
        return [path]
    return sorted(p for p in path.glob("iteration-*") if (p / "runs.jsonl").exists())


def stored_header(iteration_dir: Path, default_title: str) -> dict[str, Any]:
    """The bullet lines at the top of an existing summary.md, so a rewrite keeps them."""
    header: dict[str, Any] = {"title": default_title}
    path = iteration_dir / "summary.md"
    if not path.exists():
        return header
    for line in path.read_text().splitlines():
        if line.startswith("# Eval summary:"):
            header["title"] = line.split(":", 1)[1].strip()
        elif line.startswith("- ") and ": " in line:
            key, value = line[2:].split(": ", 1)
            header[key] = value
        elif line.startswith("|"):
            break
    return header


def update_json(path: Path, update: Callable[[dict[str, Any]], None]) -> None:
    if not path.exists():
        return
    data = json.loads(path.read_text())
    update(data)
    write_json(path, data)


def resummarize_iteration(iteration_dir: Path, log: Callable[[str], None] = print) -> int:
    records = load_records(iteration_dir)
    changed = 0
    for r in records:
        if r.skipped:
            continue
        label = f"{r.case} {r.model} {r.arm} #{r.run_number}"
        rdir = run_dir(iteration_dir, r.case_slug, r.model, r.arm, r.run_number)
        r.run_dir = str(rdir)  # never the stored absolute path: the folder may have moved
        if not rdir.is_dir():
            log(f"  {label}: no run folder {rdir}; left as stored")
            continue
        grading_file = rdir / "grading.json"
        if not r.signals and grading_file.exists():  # the grader's signals, as graded
            r.signals = json.loads(grading_file.read_text()).get("signals") or {}
        transcript = rdir / "transcript.jsonl"
        if not transcript.exists():
            log(f"  {label}: no transcript.jsonl; left as stored")
            continue
        before = {k: getattr(r, k) for k in METRIC_FIELDS}
        m = metrics(transcript)
        set_agent_metrics(
            r,
            turns=m.turns,
            usage=m.usage,
            tools=m.tools,
            skills_invoked=m.skills_invoked,
            cost_usd=m.cost_usd,
            result_events=m.result_events,
        )
        write_run_files(r, rdir, m)
        diffs = [f"{k} {before[k]} -> {getattr(r, k)}" for k in SHOWN if before[k] != getattr(r, k)]
        if diffs:
            if r.result_events > 1:
                diffs.append(f"{r.result_events} result events")
            changed += 1
            log(f"  {label}: " + ", ".join(diffs))
    write_records(iteration_dir, records)
    header = stored_header(iteration_dir, f"{iteration_dir.parent.name} {iteration_dir.name}")
    header["metrics"] = METRICS_NOTE
    write_summary(iteration_dir, records, header)
    how = write_benchmark(iteration_dir, records, "mockyard")
    log(f"{iteration_dir}: {changed} run(s) changed; summary.md rewritten; benchmark: {how}")
    return changed


def write_run_files(r: RunRecord, rdir: Path, m: Metrics) -> None:
    def run_json(data: dict[str, Any]) -> None:
        data.update({k: getattr(r, k) for k in (*METRIC_FIELDS, "run_dir")})
        data.update(
            permission_denials=m.permission_denials,
            sandbox_violations=m.sandbox_violations,
            final_text=m.final_text,
        )

    def grading(data: dict[str, Any]) -> None:
        em = data.setdefault("execution_metrics", {})
        em.update(
            tool_calls=r.tools,
            total_tool_calls=sum(r.tools.values()),
            total_steps=r.turns or 0,
            errors_encountered=m.tool_errors,
            result_events=r.result_events,
        )

    def timing(data: dict[str, Any]) -> None:
        data["total_tokens"] = r.tokens

    update_json(rdir / "run.json", run_json)
    update_json(rdir / "grading.json", grading)
    update_json(rdir / "timing.json", timing)


def resummarize(path: Path, log: Callable[[str], None] = print) -> int:
    """Returns the number of runs whose metrics changed; raises if nothing to summarize."""
    dirs = iteration_dirs(path)
    if not dirs:
        raise FileNotFoundError(f"{path}: no runs.jsonl here or in iteration-*/")
    return sum(resummarize_iteration(d, log) for d in dirs)
