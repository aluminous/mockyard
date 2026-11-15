"""A fake driver and a throwaway case, so the runner can be tested without any model."""

from __future__ import annotations

import json
import subprocess
import textwrap
from collections import Counter
from pathlib import Path

from harness.drivers.base import AgentRequest, AgentResult, Driver

EVALS = Path(__file__).resolve().parents[1]


class FakeDriver(Driver):
    """Writes `answer` into app/answer.txt, a stream-json transcript with a cost, and (when
    asked) leaves a background process running in the workspace."""

    name = "fake"

    def __init__(
        self,
        answer: str = "42",
        cost: float | None = 0.4,
        leave_process: bool = False,
        subtype: str = "success",
    ) -> None:
        self.answer, self.cost, self.leave_process, self.subtype = (
            answer,
            cost,
            leave_process,
            subtype,
        )
        self.requests: list[AgentRequest] = []

    def available(self):
        return True, "fake"

    def install_skill(self, skill_dir: Path, workdir: Path) -> Path:
        dest = workdir / ".claude" / "skills" / skill_dir.name
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text((skill_dir / "SKILL.md").read_text())
        return dest

    def run(self, req: AgentRequest) -> AgentResult:
        self.requests.append(req)
        (req.workdir / "app" / "answer.txt").write_text(self.answer)
        if self.leave_process:
            subprocess.Popen(["sleep", "300"], cwd=req.workdir, start_new_session=True)
        result = {
            "type": "result",
            "subtype": self.subtype,
            "num_turns": 3,
            "result": "done",
            "usage": {"input_tokens": 10, "output_tokens": 20},
        }
        if self.cost is not None:
            result["total_cost_usd"] = self.cost
        lines = [
            {"type": "system", "subtype": "init", "model": req.model_id},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "1",
                            "name": "Write",
                            "input": {"file_path": "x"},
                        }
                    ]
                },
            },
            result,
        ]
        req.transcript_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        req.stderr_path.write_text("")
        return AgentResult(
            exit_code=0,
            timed_out=False,
            duration_seconds=1.5,
            command=["fake"],
            model=req.model_id,
            turns=3,
            cost_usd=self.cost,
            usage={"input_tokens": 10, "output_tokens": 20},
            tools=Counter(Write=1),
            result_subtype=self.subtype,
            error=None if self.subtype == "success" else self.subtype,
        )


def make_case(root: Path, name: str = "answer", grader_output: str | None = None) -> Path:
    """suite `demo`, case `name`: the agent must write 42 into app/answer.txt."""
    case = root / "demo" / name
    (case / "graders").mkdir(parents=True)
    (case / "prompt.md").write_text(
        "---\nmax_turns: 5\ntimeout_seconds: 60\n"
        "allowed_tools: [Read, Write]\n---\n\nWrite 42 into app/answer.txt.\n"
    )
    (case / "case.yaml").write_text(
        f'schema_version: "1.1"\nname: {name}\nexpected_outcome: |\n  42\n'
        "context:\n  scaffold_script: scaffold.sh\n"
    )
    (case / "graders" / "01-placeholder.md").write_text(
        "---\ntype: llm\nweight: 1\n---\n\nanswer is 42\n"
    )
    (case / "scaffold.sh").write_text("set -eu\nmkdir app\necho 'answer goes here' > app/README\n")
    if grader_output is not None:
        body = f"print({grader_output!r})\n"
    else:
        body = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(EVALS)!r})
            from harness.gradelib import Grader
            g = Grader()
            answer = g.workspace / "app" / "answer.txt"
            text = answer.read_text() if answer.exists() else ""
            g.check("answer", "app/answer.txt says 42", text.strip() == "42", repr(text))
            readme = (g.workspace / "app" / "README").exists()
            g.check("readme", "the scaffold's README is still there", readme)
            g.emit()
            """)
    (case / "grade.py").write_text(body)
    return case
