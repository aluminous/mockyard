"""pi driver: a SKETCH. Not run by this harness (pi runs are billed per API call).

What a real implementation needs (to be verified against pi's own docs before enabling):
* skill location: pi discovers project skills under `<cwd>/.pi/skills/<name>/SKILL.md`
  (`mockyard skill install --target pi` should be the reference for the path);
* headless run: `pi -p <prompt> --model <provider/model> --mode json` (or its RPC mode),
  with a separate `PI_CODING_AGENT_DIR` per run so user extensions and settings do not leak in;
* transcript: pi's JSON event stream, mapped to the same AgentResult fields (turns, usage,
  tool names); cost from pi's usage report or harness.models.estimate_cost;
* sandbox: pi has no OS sandbox of its own, so a run must be wrapped (e.g. `sandbox-exec` on
  macOS with the same rules the Claude Code driver gives its sandbox) before it may run shell
  commands.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from .base import AgentRequest, AgentResult, Driver


class PiDriver(Driver):
    name = "pi"

    def available(self) -> tuple[bool, str]:
        return False, "pi driver is a sketch: pi is API-billed here and has no sandbox wrapper yet"

    def install_skill(self, skill_dir: Path, workdir: Path) -> Path:
        dest = workdir / ".pi" / "skills" / skill_dir.name
        shutil.copytree(skill_dir, dest)
        return dest

    def command(self, req: AgentRequest) -> list[str]:  # documented, never executed
        return ["pi", "-p", req.prompt, "--model", req.model_id, "--mode", "json"]

    def run(self, request: AgentRequest) -> AgentResult:
        raise RuntimeError(self.available()[1])
