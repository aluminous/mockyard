"""Reading Claude Code stream-json transcripts (one JSON object per line)."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def events(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except ValueError:
            continue


def tool_uses(path: Path) -> Iterator[dict[str, Any]]:
    """Every tool_use block of the main agent and of subagents: {name, input, id}."""
    for ev in events(path):
        if ev.get("type") != "assistant":
            continue
        for block in ev.get("message", {}).get("content", []) or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block


def bash_commands(path: Path) -> list[str]:
    return [
        str(t.get("input", {}).get("command", ""))
        for t in tool_uses(path)
        if t.get("name") == "Bash"
    ]


@dataclass
class Metrics:
    model: str | None = None
    turns: int | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    usage: dict[str, int] = field(default_factory=dict)
    tools: Counter = field(default_factory=Counter)
    tool_errors: int = 0
    skills_invoked: list[str] = field(default_factory=list)
    result_subtype: str | None = None
    is_error: bool | None = None
    final_text: str = ""
    permission_denials: int = 0
    sandbox_violations: int = 0
    # More than one `result` event: `claude -p` emits a further result when a late
    # task-notification (a backgrounded shell ending) starts another turn after the main one.
    result_events: int = 0

    @property
    def total_tokens(self) -> int:
        return sum(self.usage.get(k, 0) for k in USAGE_KEYS)


def metrics(path: Path) -> Metrics:
    m = Metrics()
    results: list[dict[str, Any]] = []
    for ev in events(path):
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            m.model = ev.get("model")
        elif kind == "assistant":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    m.tools[block.get("name", "?")] += 1
                    if block.get("name") == "Skill":
                        m.skills_invoked.append(str(block.get("input", {}).get("skill")))
        elif kind == "user":
            content = ev.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    if block.get("is_error"):
                        m.tool_errors += 1
                    if "<sandbox_violations>" in json.dumps(block.get("content", "")):
                        m.sandbox_violations += 1
        elif kind == "result":
            results.append(ev)
    if results:
        apply_results(m, results)
    return m


USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def apply_results(m: Metrics, results: list[dict[str, Any]]) -> None:
    """Combine every `result` event of a transcript.

    Field semantics assumed (Claude Code 2.1.x stream-json), per result event:
    * `num_turns` and `usage` cover only the query that result closes, so both are summed.
      Evidence: pass 2026-11-14-after-fixes, spring Haiku with_skill run 3 has results with
      num_turns [31, 1]; the second (a task-notification turn) carries 87,931 usage tokens,
      where single-result runs of 30-40 turns in that pass report 1.3-2.4 M, so `usage` is
      not cumulative across results. (Assumption, not checked against the CLI source.)
      `modelUsage` (per model, session-cumulative) is not used: it also counts side calls
      of other models, so single-result runs would change too and lose comparability.
    * `total_cost_usd` and `duration_ms` are session-cumulative: taken from the last result
      that has them (the CLI's cost tracker is per process, not per query).
    * `permission_denials` lists denials; entries are de-duplicated by tool_use_id in case a
      later result repeats earlier ones.
    The final text is the last non-empty `result`; the subtype is the first non-success one
    (so a turn limit hit before a late notification still counts), else the last one.
    """
    m.result_events = len(results)
    turns = [r["num_turns"] for r in results if isinstance(r.get("num_turns"), int)]
    m.turns = sum(turns) if turns else None
    for r in results:
        if r.get("total_cost_usd") is not None:
            m.cost_usd = r["total_cost_usd"]
        if r.get("duration_ms") is not None:
            m.duration_ms = r["duration_ms"]
        if r.get("result"):
            m.final_text = str(r["result"])
    usage: Counter = Counter()
    for r in results:
        for k, v in (r.get("usage") or {}).items():
            if isinstance(v, int) and not isinstance(v, bool):
                usage[k] += v
    m.usage = dict(usage)
    failed = [r for r in results if r.get("subtype") not in (None, "success")]
    chosen = failed[0] if failed else results[-1]
    m.result_subtype = chosen.get("subtype")
    m.is_error = any(bool(r.get("is_error")) for r in results)
    denials: dict[str, Any] = {}
    for r in results:
        for i, d in enumerate(r.get("permission_denials") or []):
            key = d.get("tool_use_id") if isinstance(d, dict) else None
            denials[key or f"{id(r)}-{i}"] = d
    m.permission_denials = len(denials)
