"""Result layout (readable by the skill-creator viewer and aggregator) and summaries.

<out>/iteration-N/
  <suite>-<case>--<model>/
    eval_metadata.json                {eval_name, prompt, assertions}
    with_skill/run-K/                 (and without_skill/run-K/)
      outputs/                        files the run created or changed
      transcript.jsonl  stderr.txt    the agent's stream-json transcript
      grading.json                    expectations[{text,passed,evidence}], summary, ...
      timing.json  run.json           timing; everything else about the run
  runs.jsonl  summary.md  benchmark.json  benchmark.md

The last four are committed: they are written through harness/paths.py, so the paths in them
are repo-relative, `~/...` or `$TMPDIR/...`. The per-run folders keep absolute paths.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .models import estimate_cost
from .paths import make_file_portable, portable_here, write_portable

FAILURE_CATEGORIES = ["product gap", "doc gap", "skill gap", "bad case", "flake"]


def find_skill_creator() -> Path:
    """SKILL_CREATOR_DIR, else the newest skill-creator the Claude desktop app has installed
    (macOS); a path that does not exist when there is none (our own aggregator is used then)."""
    if os.environ.get("SKILL_CREATOR_DIR"):
        return Path(os.environ["SKILL_CREATOR_DIR"])
    plugins = (Path.home() / "Library/Application Support/Claude/local-agent-mode-sessions"
               / "skills-plugin")
    found = sorted(plugins.glob("*/*/skills/skill-creator"), key=lambda p: p.stat().st_mtime)
    return found[-1] if found else plugins / "skill-creator-not-installed"


SKILL_CREATOR = find_skill_creator()


def next_iteration(out: Path) -> int:
    existing = [
        int(p.name.split("-", 1)[1])
        for p in out.glob("iteration-*")
        if p.name.split("-", 1)[1].isdigit()
    ]
    return max(existing, default=0) + 1


def case_dir(iteration_dir: Path, case_slug: str, model: str) -> Path:
    return iteration_dir / f"{case_slug}--{model}"


def run_dir(iteration_dir: Path, case_slug: str, model: str, arm: str, run_number: int) -> Path:
    return case_dir(iteration_dir, case_slug, model) / arm / f"run-{run_number}"


@dataclass
class RunRecord:
    case: str
    case_slug: str
    model: str
    model_id: str
    arm: str
    run_number: int
    run_dir: str
    passed: bool = False
    assertions_passed: int = 0
    assertions_total: int = 0
    failed_assertions: list[str] = field(default_factory=list)
    turns: int | None = None
    cost_usd: float | None = None
    cost_source: str = "none"  # reported | estimated | none
    tokens: int | None = None
    usage: dict[str, int] = field(default_factory=dict)
    duration_seconds: float | None = None
    grader_seconds: float | None = None
    tools: dict[str, int] = field(default_factory=dict)
    skills_invoked: list[str] = field(default_factory=list)
    limit_hit: str | None = None  # max_turns | timeout
    agent_error: str | None = None
    grader_error: str | None = None
    skipped: str | None = None  # e.g. budget
    live: dict | None = None  # live cases: prefix, env, setup/teardown seconds
    skill: dict[str, Any] | None = None
    leftover_processes: list[int] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    result_events: int = 0  # >1: a late task-notification added a result; turns are summed
    signals: dict[str, Any] = field(default_factory=dict)  # the grader's optional `signals`


TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def set_agent_metrics(
    record: RunRecord,
    *,
    turns: int | None,
    usage: dict[str, int],
    tools: dict[str, int],
    skills_invoked: list[str],
    cost_usd: float | None,
    result_events: int,
) -> None:
    """The transcript-derived fields of a run (also used by --summarize to recompute them)."""
    record.turns, record.usage = turns, dict(usage)
    record.tools, record.skills_invoked = dict(tools), list(skills_invoked)
    record.result_events = result_events
    record.tokens = sum(usage.get(k, 0) for k in TOKEN_KEYS) or None
    if cost_usd is not None:
        record.cost_usd, record.cost_source = cost_usd, "reported"
    else:
        est = estimate_cost(record.model_id, usage)
        record.cost_usd, record.cost_source = est, "estimated" if est is not None else "none"


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")


def grading_json(
    record: RunRecord,
    assertions: list[dict[str, Any]],
    transcript_chars: int,
    output_chars: int,
    tool_errors: int,
) -> dict[str, Any]:
    total = len(assertions)
    passed = sum(1 for a in assertions if a["passed"])
    data: dict[str, Any] = {
        "expectations": [
            {
                "text": a["text"],
                "passed": a["passed"],
                "evidence": a.get("evidence", ""),
                "id": a.get("id"),
            }
            for a in assertions
        ],
        "summary": {
            "passed": passed,
            "failed": total - passed,
            "total": total,
            "pass_rate": round(passed / total, 4) if total else 0.0,
        },
        "execution_metrics": {
            "tool_calls": record.tools,
            "total_tool_calls": sum(record.tools.values()),
            "total_steps": record.turns or 0,
            "errors_encountered": tool_errors,
            "output_chars": output_chars,
            "transcript_chars": transcript_chars,
            "result_events": record.result_events,
        },
        "timing": {
            "executor_duration_seconds": record.duration_seconds,
            "grader_duration_seconds": record.grader_seconds,
            "total_duration_seconds": round(
                (record.duration_seconds or 0) + (record.grader_seconds or 0), 1
            ),
        },
        "signals": record.signals,
        "run_passed": record.passed,
        "limit_hit": record.limit_hit,
        "agent_error": record.agent_error,
        "grader_error": record.grader_error,
    }
    if not record.passed:
        data["failure"] = {"category": None, "allowed_categories": FAILURE_CATEGORIES, "note": ""}
    return data


def timing_json(record: RunRecord, start: str, end: str) -> dict[str, Any]:
    return {
        "total_tokens": record.tokens,
        "duration_ms": int((record.duration_seconds or 0) * 1000),
        "total_duration_seconds": record.duration_seconds,
        "executor_start": start,
        "executor_end": end,
        "executor_duration_seconds": record.duration_seconds,
        "grader_duration_seconds": record.grader_seconds,
    }


def mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 4) if values else None


def summarize(records: list[RunRecord]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str], list[RunRecord]] = defaultdict(list)
    for r in records:
        if r.skipped:
            continue
        groups[(r.case, r.model, r.arm)].append(r)
    rows = []
    for (case, model, arm), rs in sorted(groups.items()):
        rows.append(
            {
                "case": case,
                "model": model,
                "arm": arm,
                "runs": len(rs),
                "passed": sum(r.passed for r in rs),
                "pass_rate": round(sum(r.passed for r in rs) / len(rs), 2),
                "assertion_rate": mean(
                    [r.assertions_passed / r.assertions_total for r in rs if r.assertions_total]
                ),
                "turns": mean([r.turns for r in rs if r.turns is not None]),
                "cost_usd": mean([r.cost_usd for r in rs if r.cost_usd is not None]),
                "duration_s": mean(
                    [r.duration_seconds for r in rs if r.duration_seconds is not None]
                ),
                "signals": signal_summary(rs),
            }
        )
    return rows


def signal_summary(records: list[RunRecord]) -> dict[str, Any]:
    """Per signal name: the mean over the runs that reported a number (booleans count as 0/1),
    else the sorted distinct values."""
    names = sorted({k for r in records for k in r.signals})
    out: dict[str, Any] = {}
    for name in names:
        values = [r.signals[name] for r in records if name in r.signals]
        numbers = [float(v) for v in values if isinstance(v, (int, float))]
        if numbers and len(numbers) == len([v for v in values if v is not None]):
            out[name] = {"mean": round(statistics.fmean(numbers), 4), "runs": len(numbers)}
        else:
            out[name] = {"values": sorted({str(v) for v in values})}
    return out


def fmt(v: Any, digits: int = 2) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def summary_markdown(records: list[RunRecord], header: dict[str, Any]) -> str:
    lines = [f"# Eval summary: {header.get('title', '')}", ""]
    for key, value in header.items():
        if key != "title":
            lines.append(f"- {key}: {value}")
    lines += [
        "",
        "| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in summarize(records):
        lines.append(
            f"| {row['case']} | {row['model']} | {row['arm']} | {row['runs']} | "
            f"{row['passed']}/{row['runs']} | {fmt(row['assertion_rate'])} | "
            f"{fmt(row['turns'], 1)} | "
            f"{fmt(row['cost_usd'], 3)} | {fmt(row['duration_s'], 0)} |"
        )
    lines += [
        "",
        "## Runs",
        "",
        "| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in records:
        label = f"{r.case} {r.model} {r.arm} #{r.run_number}"
        if r.skipped:
            lines.append(f"| {label} | skipped: {r.skipped} | | | | | |")
            continue
        lines.append(
            f"| {label} | {'yes' if r.passed else 'no'} | {fmt(r.turns)} | "
            f"{fmt(r.cost_usd, 3)} ({r.cost_source}) | {fmt(r.duration_seconds, 0)} | "
            f"{r.limit_hit or ''} | {', '.join(r.failed_assertions) or r.grader_error or ''} |"
        )
    signal_rows = [row for row in summarize(records) if row["signals"]]
    if signal_rows:
        lines += ["", "## Grader signals (mean per run; not pass/fail)", ""]
        for row in signal_rows:
            parts = [
                f"{name}={fmt(v['mean'])}" if "mean" in v else f"{name}={'/'.join(v['values'])}"
                for name, v in row["signals"].items()
            ]
            lines.append(f"- {row['case']} {row['model']} {row['arm']}: {', '.join(parts)}")
    multi = [r for r in records if not r.skipped and r.result_events > 1]
    if multi:
        lines += [
            "",
            "Runs with more than one `result` event (a late task-notification started another "
            "turn; turns and tokens are summed across them):",
        ]
        for r in multi:
            lines.append(
                f"- {r.case} {r.model} {r.arm} #{r.run_number}: {r.result_events} result events, "
                f"{fmt(r.turns)} turns"
            )
    spent = sum(r.cost_usd or 0 for r in records)
    sources = sorted({r.cost_source for r in records if not r.skipped})
    lines += [
        "",
        f"Total cost: {spent:.3f} USD (sources: {', '.join(sources) or '-'}). "
        "`reported` is the `total_cost_usd` Claude Code prints, also on a subscription login "
        "(usage counts against the plan, not a bill); `estimated` comes from "
        "harness/models.py PRICES.",
        "",
    ]
    return "\n".join(lines)


def own_benchmark(iteration_dir: Path, records: list[RunRecord], skill_name: str) -> dict[str, Any]:
    """The skill-creator benchmark.json fields, computed here (fallback for the aggregator)."""
    runs = []
    by_config: dict[str, list[RunRecord]] = defaultdict(list)
    for r in records:
        if r.skipped:
            continue
        # recomputed: a stored run_dir is repo-relative (or from another machine)
        grading_path = run_dir(iteration_dir, r.case_slug, r.model, r.arm, r.run_number)
        grading_path = grading_path / "grading.json"
        if not grading_path.exists():
            continue
        by_config[r.arm].append(r)
        grading = json.loads(grading_path.read_text())
        runs.append(
            {
                "eval_id": f"{r.case_slug}--{r.model}",
                "eval_name": f"{r.case_slug}--{r.model}",
                "configuration": r.arm,
                "run_number": r.run_number,
                "result": {
                    "pass_rate": grading["summary"]["pass_rate"],
                    "passed": grading["summary"]["passed"],
                    "failed": grading["summary"]["failed"],
                    "total": grading["summary"]["total"],
                    "time_seconds": r.duration_seconds,
                    "tokens": r.tokens,
                    "tool_calls": sum(r.tools.values()),
                    "errors": 0,
                },
                "expectations": grading["expectations"],
                "notes": [],
            }
        )

    def stats(values: list[float]) -> dict[str, float] | None:
        if not values:
            return None
        return {
            "mean": round(statistics.fmean(values), 4),
            "stddev": round(statistics.stdev(values), 4) if len(values) > 1 else 0.0,
            "min": min(values),
            "max": max(values),
        }

    summary: dict[str, Any] = {}
    for config, rs in by_config.items():
        rates = [r.assertions_passed / r.assertions_total for r in rs if r.assertions_total]
        summary[config] = {
            "pass_rate": stats(rates),
            "time_seconds": stats([r.duration_seconds for r in rs if r.duration_seconds]),
            "tokens": stats([r.tokens for r in rs if r.tokens]),
        }
    delta = {"pass_rate": None, "time_seconds": None, "tokens": None}
    if "with_skill" in summary and "without_skill" in summary:
        for key, f in (("pass_rate", "+.2f"), ("time_seconds", "+.1f"), ("tokens", "+.0f")):
            a, b = summary["with_skill"].get(key), summary["without_skill"].get(key)
            if a and b:
                delta[key] = format(a["mean"] - b["mean"], f)
    summary["delta"] = delta
    return {
        "metadata": {
            "skill_name": skill_name,
            "skill_path": "",
            "executor_model": sorted({r.model_id for r in records}),
            "timestamp": records[0].started_at if records else "",
            "evals_run": sorted({f"{r.case_slug}--{r.model}" for r in records}),
            "runs_per_configuration": max((r.run_number for r in records), default=0),
        },
        "runs": runs,
        "run_summary": summary,
        "notes": [
            "pass_rate here is the share of assertions passed per run; summary.md also "
            "gives the share of runs that passed every assertion"
        ],
    }


def write_summary(iteration_dir: Path, records: list[RunRecord], header: dict[str, Any]) -> None:
    write_portable(iteration_dir / "summary.md", summary_markdown(records, header))


def write_benchmark(iteration_dir: Path, records: list[RunRecord], skill_name: str) -> str:
    """Use the skill-creator aggregator when it is installed and works; else our own. Either
    way benchmark.json and benchmark.md end up with portable paths."""
    how = _write_benchmark(iteration_dir, records, skill_name)
    for name in ("benchmark.json", "benchmark.md"):
        make_file_portable(iteration_dir / name)
    return how


def _write_benchmark(iteration_dir: Path, records: list[RunRecord], skill_name: str) -> str:
    script = SKILL_CREATOR / "scripts" / "aggregate_benchmark.py"
    if script.exists():
        proc = subprocess.run(
            [sys.executable, str(script), str(iteration_dir), "--skill-name", skill_name],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and (iteration_dir / "benchmark.json").exists():
            return "skill-creator aggregate_benchmark.py"
    write_json(iteration_dir / "benchmark.json", own_benchmark(iteration_dir, records, skill_name))
    return "harness.results.own_benchmark (aggregator unavailable or failed)"


def write_records(iteration_dir: Path, records: list[RunRecord]) -> None:
    with (iteration_dir / "runs.jsonl").open("w") as f:
        for r in records:
            f.write(portable_here(json.dumps(asdict(r), default=str)) + "\n")


def load_records(iteration_dir: Path) -> list[RunRecord]:
    path = iteration_dir / "runs.jsonl"
    if not path.exists():
        return []
    return [RunRecord(**json.loads(line)) for line in path.read_text().splitlines() if line.strip()]
