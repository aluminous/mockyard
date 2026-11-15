"""The driver interface: one implementation per agent harness (Claude Code, pi, opencode)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class AgentRequest:
    workdir: Path  # the agent's cwd (inside a checked workspace)
    tmpdir: Path  # TMPDIR for the agent
    prompt: str
    model_id: str
    max_turns: int
    timeout_seconds: int
    allowed_tools: list[str]
    path_value: str  # PATH for the agent (mockyard venv and shims first)
    transcript_path: Path  # written by the driver (outside the workspace)
    stderr_path: Path
    run_dir: Path  # driver scratch (settings files), outside the workspace
    network: str = "none"  # none | localhost
    read_allow: list[Path] = field(default_factory=list)
    read_deny: list[Path] = field(default_factory=list)


@dataclass
class AgentResult:
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    command: list[str]
    model: str | None = None
    turns: int | None = None
    cost_usd: float | None = None
    usage: dict[str, int] = field(default_factory=dict)
    tools: Counter = field(default_factory=Counter)
    tool_errors: int = 0
    skills_invoked: list[str] = field(default_factory=list)
    result_subtype: str | None = None
    final_text: str = ""
    error: str | None = None
    sandbox_violations: int = 0
    permission_denials: int = 0
    lingered_after_result: bool = False  # background shells kept claude alive
    result_events: int = 0  # >1: a late task-notification added a result (turns summed)


class Driver(ABC):
    name: str = "?"

    @abstractmethod
    def available(self) -> tuple[bool, str]:
        """(usable, reason)."""

    @abstractmethod
    def install_skill(self, skill_dir: Path, workdir: Path) -> Path:
        """Put the skill where this harness discovers project skills; returns the path."""

    @abstractmethod
    def run(self, request: AgentRequest) -> AgentResult:
        """Run the agent to completion (or timeout) and capture its transcript."""
