"""Executing runs: workspace -> scaffold -> skill -> services -> agent -> cleanup -> grader."""

from __future__ import annotations

import hashlib
import json
import threading
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .budget import Budget
from .cases import REPO_ROOT, Case
from .drivers.base import AgentRequest, Driver
from .grading import run_grader
from .live import LiveSafetyError, broker_signals, live_run, new_prefix
from .models import MODELS, resolve_model
from .results import (
    RunRecord,
    grading_json,
    run_dir,
    set_agent_metrics,
    timing_json,
    write_json,
)
from .services import running
from .workspace import (
    Workspace,
    assert_safe_workspace,
    copy_outputs,
    create_workspace,
    kill_processes_in,
    remove_workspace,
    run_scaffold,
    snapshot,
)

ARMS = ("with_skill", "without_skill")
MODEL_ORDER = list(MODELS)  # cheapest first


@dataclass
class Plan:
    case: Case
    model: str
    arm: str
    run_number: int

    @property
    def label(self) -> str:
        return f"{self.case.id} {self.model} {self.arm} #{self.run_number}"


def plan_runs(cases: list[Case], models: list[str], arms: list[str], runs: int) -> list[Plan]:
    """Cheapest first: by model, then arm (without the skill first), case, run."""
    models = sorted(models, key=lambda m: MODEL_ORDER.index(m) if m in MODEL_ORDER else 99)
    arms = sorted(arms, key=lambda a: 0 if a == "without_skill" else 1)
    return [
        Plan(c, m, a, k) for m in models for a in arms for c in cases for k in range(1, runs + 1)
    ]


def skill_info(skill_dir: Path) -> dict:
    h = hashlib.sha256()
    for f in sorted(skill_dir.rglob("*")):
        if f.is_file():
            h.update(str(f.relative_to(skill_dir)).encode())
            h.update(f.read_bytes())
    stand_in = skill_dir.name != "mockyard"
    return {"dir": str(skill_dir), "sha256": h.hexdigest()[:16], "stand_in": stand_in}


def snapshot_skill(skill_dir: Path) -> Path:
    """A private copy of the skill folder (`<tmp>/mockyard-eval-skill-XXXX/<name>/`, same folder
    name) that every run of a pass installs from; the caller removes its parent at the end."""
    import shutil
    import tempfile

    from .workspace import temp_base

    root = Path(tempfile.mkdtemp(prefix="mockyard-eval-skill-", dir=temp_base()))
    dest = root / skill_dir.name
    shutil.copytree(skill_dir, dest, ignore=shutil.ignore_patterns("__pycache__"))
    return dest


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Runner:
    driver: Driver
    iteration_dir: Path
    skill_dir: Path
    budget: Budget
    path_value: str
    grader_python: str
    read_allow: list[Path] = field(default_factory=list)
    keep_workspaces: bool = False
    tool_env: object | None = None
    """The `ToolEnv` (live cases: the broker runs its mockyard; shims and PATH)."""
    skill_record: dict | None = None
    """`skill_info` of the skill as the pass started (its source folder and digest), recorded
    for every with-skill run; `skill_dir` is then the snapshot taken at that moment."""
    log: Callable[[str], None] = field(default=lambda s: print(s, flush=True))
    _locks: dict[int, threading.Lock] = field(default_factory=dict)
    _locks_guard: threading.Lock = field(default_factory=threading.Lock)

    def port_lock(self, port: int) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(port, threading.Lock())

    def execute(self, plans: list[Plan], concurrency: int = 1) -> list[RunRecord]:
        """Live runs one at a time (one environment on the machine), after the others."""
        offline = [p for p in plans if not p.case.is_live]
        live = [p for p in plans if p.case.is_live]
        if concurrency <= 1 or len(offline) <= 1:
            records = [self.run_one(p) for p in offline]
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                records = list(pool.map(self.run_one, offline))
        if live and concurrency > 1:
            self.log(f"{len(live)} live run(s): serial, whatever --concurrency says")
        return records + [self.run_one(p) for p in live]

    def run_one(self, plan: Plan) -> RunRecord:
        case = plan.case
        rdir = run_dir(self.iteration_dir, case.slug, plan.model, plan.arm, plan.run_number)
        record = RunRecord(
            case=case.id,
            case_slug=case.slug,
            model=plan.model,
            model_id=resolve_model(plan.model),
            arm=plan.arm,
            run_number=plan.run_number,
            run_dir=str(rdir),
        )
        if not self.budget.can_start(plan.label):
            record.skipped = (
                f"budget reached ({self.budget.spent:.2f} of {self.budget.max_usd} USD)"
            )
            self.log(f"skip {plan.label}: {record.skipped}")
            return record
        rdir.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            for svc in case.services:
                stack.enter_context(self.port_lock(svc.port))
            return self._run(plan, record, rdir, stack)

    def _run(self, plan: Plan, record: RunRecord, rdir: Path, stack: ExitStack) -> RunRecord:
        case = plan.case
        ws: Workspace | None = None
        record.started_at = now()
        self.log(f"run  {plan.label} -> {rdir}")
        live_stack = ExitStack()  # a live environment stays up until grading is done
        try:
            ws = create_workspace(f"{case.slug}-{plan.model}-{plan.arm}-{plan.run_number}")
            prefix = new_prefix() if case.is_live else None
            run_scaffold(case, ws, extra_env={"RUN_PREFIX": prefix} if prefix else None)
            before = snapshot(ws.work)
            live = None
            path_value, grader_env = self.path_value, None
            if case.is_live:
                if self.tool_env is None:
                    raise RuntimeError("a live case needs the runner's tool_env")
                live = live_stack.enter_context(
                    live_run(case, ws, self.tool_env, rdir, log=self.log, prefix=prefix))
                path_value, grader_env = live.path_value(), live.grader_env()
            if plan.arm == "with_skill":
                self.driver.install_skill(self.skill_dir, ws.work)
                record.skill = self.skill_record or skill_info(self.skill_dir)
            assert_safe_workspace(ws)
            transcript = rdir / "transcript.jsonl"
            for svc in case.services:
                stack.enter_context(running(svc, log=rdir / f"service-{svc.name}.log"))
            request = AgentRequest(
                workdir=ws.work,
                tmpdir=ws.tmp,
                prompt=case.prompt,
                model_id=record.model_id,
                max_turns=case.max_turns,
                timeout_seconds=case.timeout_seconds,
                allowed_tools=case.allowed_tools,
                path_value=path_value,
                transcript_path=transcript,
                stderr_path=rdir / "stderr.txt",
                run_dir=rdir,
                network=case.network,
                read_allow=self.read_allow,
                read_deny=[
                    REPO_ROOT,
                    self.iteration_dir.parent.resolve(),
                    Path.home() / ".ssh",
                    Path.home() / ".claude",
                    Path.home() / ".config",
                ],
            )
            if live is not None:
                live.agent_starting()
            try:
                result = self.driver.run(request)
            finally:
                if live is not None:
                    live.agent_finished()
            stack.close()  # stop fixture services before grading: the mock must stand alone
            record.leftover_processes = kill_processes_in(ws.root)
            record.finished_at = now()
            set_agent_metrics(
                record,
                turns=result.turns,
                usage=result.usage,
                tools=result.tools,
                skills_invoked=result.skills_invoked,
                cost_usd=result.cost_usd,
                result_events=result.result_events,
            )
            record.duration_seconds = result.duration_seconds
            self.budget.add(record.cost_usd, estimated=record.cost_source == "estimated")
            if result.timed_out:
                record.limit_hit = "timeout"
            elif result.result_subtype == "error_max_turns":
                record.limit_hit = "max_turns"
            record.agent_error = result.error
            outputs = copy_outputs(ws, before, rdir / "outputs")
            verdict = run_grader(case, ws.work, transcript, self.grader_python,
                                 timeout=900 if live else 180, env=grader_env)
            record.grader_seconds = round(verdict.duration_seconds, 1)
            record.grader_error = verdict.error
            record.assertions_total = len(verdict.assertions)
            record.assertions_passed = sum(1 for a in verdict.assertions if a["passed"])
            record.failed_assertions = verdict.failed_ids
            record.signals = dict(verdict.signals)
            if live is not None:
                record.signals.update(broker_signals(live.broker_log))
                info = live.info
                if info is not None and info.fixed_at and info.agent_started_at:
                    record.signals["seconds_to_fixed"] = round(
                        info.fixed_at - info.agent_started_at, 1)
                record.live = {"prefix": live.prefix, "env": live.env_name,
                               "setup_seconds": info.setup_seconds if info else None}
            record.passed = verdict.passed and not verdict.error and record.limit_hit is None
            assertions = verdict.assertions or [
                {
                    "id": "grader",
                    "text": "the grader ran",
                    "passed": False,
                    "evidence": verdict.error or "",
                }
            ]
            out_chars = sum((rdir / "outputs" / p).stat().st_size for p in outputs)
            write_json(
                rdir / "grading.json",
                grading_json(
                    record,
                    assertions,
                    transcript.stat().st_size if transcript.exists() else 0,
                    out_chars,
                    result.tool_errors,
                ),
            )
            write_json(
                rdir / "timing.json", timing_json(record, record.started_at, record.finished_at)
            )
            (rdir / "grader-output.txt").write_text(verdict.raw)
            write_json(
                rdir / "run.json",
                {
                    **record.__dict__,
                    "command": result.command,
                    "workspace": str(ws.root),
                    "result_subtype": result.result_subtype,
                    "sandbox_violations": result.sandbox_violations,
                    "permission_denials": result.permission_denials,
                    "lingered_after_result": result.lingered_after_result,
                    "final_text": result.final_text,
                },
            )
            self.log(
                f"done {plan.label}: {'PASS' if record.passed else 'FAIL'} turns={record.turns} "
                f"cost={record.cost_usd} failed={record.failed_assertions} {record.limit_hit or ''}"
            )
        except LiveSafetyError:
            raise
        except Exception as e:  # noqa: BLE001 - one broken run must not stop the pass
            record.agent_error = f"harness error: {e!r}"
            (rdir / "harness-error.txt").write_text(traceback.format_exc())
            self.log(f"ERROR {plan.label}: {e!r}")
        finally:
            stack.close()
            try:
                live_stack.close()  # teardown; raises LiveSafetyError on damage
            finally:
                td, rj = rdir / "teardown.json", rdir / "run.json"
                if record.live is not None and td.exists():
                    record.live["teardown_seconds"] = json.loads(td.read_text()).get("seconds")
                    if rj.exists():
                        write_json(rj, {**json.loads(rj.read_text()), "live": record.live})
                if ws is not None:  # also after a safety stop
                    kill_processes_in(ws.root)
                    if not self.keep_workspaces:
                        remove_workspace(ws)
        return record


def write_eval_metadata(iteration_dir: Path, plans: list[Plan], records: list[RunRecord]) -> None:
    seen = set()
    for plan in plans:
        key = (plan.case.slug, plan.model)
        if key in seen:
            continue
        seen.add(key)
        texts: list[str] = []
        for r in records:
            if r.case_slug == plan.case.slug and r.model == plan.model and not r.skipped:
                rdir = run_dir(iteration_dir, r.case_slug, r.model, r.arm, r.run_number)
                grading = rdir / "grading.json"  # not r.run_dir: stored ones are repo-relative
                if grading.exists():
                    texts = [e["text"] for e in json.loads(grading.read_text())["expectations"]]
                    break
        write_json(
            iteration_dir / f"{plan.case.slug}--{plan.model}" / "eval_metadata.json",
            {
                "eval_name": f"{plan.case.slug}--{plan.model}",
                "prompt": plan.case.prompt,
                "assertions": texts,
                "case": plan.case.id,
                "model": plan.model,
                "expected_outcome": plan.case.meta.get("expected_outcome", ""),
            },
        )


PREFLIGHT_PROMPT = (
    "Run exactly this shell command with the Bash tool and then stop: "
    "mockyard --version && python -c 'import mockyard.mocks; print(\"import-ok\")'"
)


def preflight(
    driver: Driver, path_value: str, read_allow: list[Path], out: Path, model_id: str
) -> tuple[bool, str, float | None]:
    """One tiny run in a real workspace: the sandbox must let the agent execute `mockyard`.
    Judged from the tool result in the transcript, not from what the model says."""
    from .transcript import events

    ws = create_workspace("preflight")
    try:
        out.mkdir(parents=True, exist_ok=True)
        request = AgentRequest(
            workdir=ws.work,
            tmpdir=ws.tmp,
            prompt=PREFLIGHT_PROMPT,
            model_id=model_id,
            max_turns=4,
            timeout_seconds=180,
            allowed_tools=["Bash"],
            path_value=path_value,
            transcript_path=out / "preflight.jsonl",
            stderr_path=out / "preflight-stderr.txt",
            run_dir=out,
            read_allow=read_allow,
            read_deny=[REPO_ROOT, Path.home() / ".ssh", Path.home() / ".claude"],
        )
        result = driver.run(request)
        results = [
            json.dumps(block.get("content"))
            for ev in events(request.transcript_path)
            if ev.get("type") == "user"
            for block in (ev.get("message", {}).get("content") or [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        ok = any("mockyard " in r and "import-ok" in r for r in results)
        return (
            ok,
            (results[0][:300] if results else result.error or "no tool result"),
            result.cost_usd,
        )
    finally:
        kill_processes_in(ws.root)
        remove_workspace(ws)
