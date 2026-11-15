"""Case folders, in the layout `claude plugin eval` reads, plus a `harness:` block for this runner.

evals/<suite>/<case>/
  prompt.md        settings block (tags, max_turns, timeout_seconds, allowed_tools) + prompt
  case.yaml        schema_version, name, expected_outcome, context.scaffold_script, harness
  graders/*.md     plugin-eval graders (at least the placeholder)
  scaffold.sh      builds the workspace (cwd = workspace); copies fixture files only
  grade.py         deterministic grader (this runner)
  hidden/          golden responses, hidden requests: never copied into a workspace
  reference/       a solution overlay the grader must pass (self-check)
  wrong/<variant>/ overlays the grader must fail, with variant.yaml naming the assertions
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

EVALS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EVALS_DIR.parent
FIXTURES_DIR = EVALS_DIR / "fixtures"
NOT_SUITES = {"fixtures", "harness", "tests", "results", ".cache", "__pycache__"}
PROMPT_KEYS = {"tags", "max_turns", "timeout_seconds", "allowed_tools"}
HARNESS_KEYS = {"services", "golden", "network", "notes", "live"}


@dataclass
class Service:
    name: str
    command: list[str]
    port: int
    ready: str = "/healthz"
    cwd: str | None = None
    startup_seconds: float = 30.0


@dataclass
class Case:
    suite: str
    name: str
    path: Path
    prompt: str
    settings: dict[str, Any]
    meta: dict[str, Any]
    services: list[Service] = field(default_factory=list)
    network: str = "none"  # none | localhost
    live: Any = None  # harness.live.LiveSpec for a case run against a live environment

    @property
    def id(self) -> str:
        return f"{self.suite}/{self.name}"

    @property
    def slug(self) -> str:
        return f"{self.suite}-{self.name}"

    @property
    def tags(self) -> list[str]:
        raw = self.settings.get("tags") or []
        return [str(t) for t in (raw if isinstance(raw, list) else [raw])]

    @property
    def max_turns(self) -> int:
        return int(self.settings.get("max_turns", 30))

    @property
    def timeout_seconds(self) -> int:
        return int(self.settings.get("timeout_seconds", 600))

    @property
    def allowed_tools(self) -> list[str]:
        return list(self.settings.get("allowed_tools", ["Read", "Glob", "Grep"]))

    @property
    def scaffold(self) -> Path | None:
        script = (self.meta.get("context") or {}).get("scaffold_script")
        return self.path / script if script else None

    @property
    def is_live(self) -> bool:
        return self.live is not None

    @property
    def grader(self) -> Path:
        return self.path / "grade.py"


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text.strip()
    _, block, body = text.split("---", 2)
    data = yaml.safe_load(block) or {}
    if not isinstance(data, dict):
        raise ValueError("settings block is not a mapping")
    return data, body.strip()


def load_case(path: Path) -> Case:
    path = path.resolve()
    settings, prompt = split_front_matter((path / "prompt.md").read_text())
    unknown = set(settings) - PROMPT_KEYS
    if unknown:
        raise ValueError(f"{path}/prompt.md: unknown settings {sorted(unknown)}")
    meta = yaml.safe_load((path / "case.yaml").read_text()) or {}
    if meta.get("name") != path.name:
        raise ValueError(f"{path}/case.yaml: name must be {path.name!r}")
    if not list((path / "graders").glob("*.md")):
        raise ValueError(f"{path}: graders/ needs at least one .md (claude plugin eval)")
    if not (path / "grade.py").is_file():
        raise ValueError(f"{path}: grade.py missing")
    harness = meta.get("harness") or {}
    unknown = set(harness) - HARNESS_KEYS
    if unknown:
        raise ValueError(f"{path}/case.yaml: unknown harness keys {sorted(unknown)}")
    services = [Service(**s) for s in harness.get("services", [])]
    from .live import LiveSpec

    live = LiveSpec.from_meta(harness.get("live"))
    if live is not None and "live" not in (settings.get("tags") or []):
        raise ValueError(f"{path}: a case with harness.live must be tagged `live`")
    network = harness.get("network", "localhost" if services or live else "none")
    if network not in ("none", "localhost"):
        raise ValueError(f"{path}/case.yaml: harness.network must be none or localhost")
    return Case(
        suite=path.parent.name,
        name=path.name,
        path=path,
        prompt=prompt,
        settings=settings,
        meta=meta,
        services=services,
        network=network,
        live=live,
    )


def discover(
    evals_dir: Path = EVALS_DIR,
    suite: str = "*",
    case: str = "*",
    tags: list[str] | None = None,
) -> list[Case]:
    """Cases matching the suite and case globs and, when `tags` is given, carrying at least
    one of those tags (the `tags:` of prompt.md's settings block)."""
    wanted = set(tags or [])
    found = []
    for case_yaml in sorted(evals_dir.glob("*/*/case.yaml")):
        folder = case_yaml.parent
        if folder.parent.name in NOT_SUITES:
            continue
        if fnmatch.fnmatch(folder.parent.name, suite) and (
            fnmatch.fnmatch(folder.name, case)
            or fnmatch.fnmatch(f"{folder.parent.name}/{folder.name}", case)
        ):
            loaded = load_case(folder)
            if not wanted or wanted & set(loaded.tags):
                found.append(loaded)
    return found
