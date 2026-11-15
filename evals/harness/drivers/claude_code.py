"""Claude Code headless (`claude -p`) driver.

Isolation, per run:
* cwd is the workspace's `work/`; only project settings are loaded (`--setting-sources
  project`), no MCP servers (`--strict-mcp-config`), no session saved;
* tools limited to the case's `allowed_tools`, permission mode `dontAsk` (anything not
  pre-approved is denied, nobody is asked);
* Write/Edit allowed only under `work/`; Read/Glob/Grep denied on this repository (hidden
  grading material), the run's output folder and credential folders;
* Bash runs in Claude Code's OS sandbox: writes only to `work/` and `tmp/`, reads of the home
  directory and this repository denied (except the mockyard venv, Python and Node), network
  none, or localhost only for cases that start a fixture service.
* PATH starts with shims for podman, docker, kind, kubectl and helm that refuse to run.
* Claude Code persists large tool outputs to `<config>/projects/<cwd slug>/<session>/
  tool-results/` and hands the agent a preview plus that path. The run's own project folder
  (unique: the cwd is a fresh temp folder) is readable by Read and the Bash sandbox; the rest
  of `~/.claude` stays denied (see `session_project_dir`). After the run its tool results are
  copied to `<run_dir>/tool-results/` and the folder is removed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from ..transcript import metrics
from .base import AgentRequest, AgentResult, Driver

FILE_TOOLS = {"Read", "Glob", "Grep"}
WRITE_TOOLS = {"Write", "Edit", "NotebookEdit"}


def skill_name(skill_dir: Path) -> str:
    text = (skill_dir / "SKILL.md").read_text()
    if text.startswith("---"):
        for line in text.split("---", 2)[1].splitlines():
            if line.strip().startswith("name:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    return skill_dir.name


def abs_rule(path: Path) -> str:
    return "/" + str(path.resolve())  # Claude Code: `//abs/path` is an absolute path rule


RESULT_GRACE_SECONDS = 15
BASH_CANDIDATES = ("/opt/homebrew/bin/bash", "/usr/local/bin/bash")


def agent_shell() -> str | None:
    """The shell for the agent's Bash tool: a bash of version 4 or later, passed to Claude Code
    as `CLAUDE_CODE_SHELL` (it accepts a bash or zsh path; it otherwise picks the login shell,
    zsh on macOS, where `echo ====` fails and `python3 -I` breaks imports). macOS's own
    /bin/bash is 3.2, which Claude Code reports as too old and refuses some commands with, so
    it is not used. `MOCKYARD_EVALS_BASH` names one explicitly. None: keep the default shell."""
    override = os.environ.get("MOCKYARD_EVALS_BASH")
    for candidate in ([override] if override else []) + list(BASH_CANDIDATES):
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            out = subprocess.run([candidate, "-c", "echo ${BASH_VERSINFO[0]}"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.isdigit() and int(out) >= 4:
            return candidate
    return None
SLUG_MAX = 200  # Claude Code appends a hash beyond this; then the folder is not predictable


def claude_config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def session_project_dir(workdir: Path) -> Path | None:
    """Where Claude Code keeps per-project state for a session started in `workdir`:
    `<config>/projects/<realpath with every non-alphanumeric character as ->`. Large tool
    outputs go to `<that>/<session-id>/tool-results/` (also with --no-session-persistence).
    Seen on disk with 2.1.325: `-private-var-folders-...-T-mockyard-eval-1bs0wpcv-work`."""
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(workdir.resolve()))
    if len(slug) > SLUG_MAX:
        return None
    return claude_config_dir().resolve() / "projects" / slug


def read_deny_around(top: Path, keep: Path) -> list[str]:
    """Rule paths denying everything under `top` except `keep` (inside it): every existing
    entry beside the chain top -> ... -> keep. Permission deny rules beat allow rules, so
    `Read(top/**)` cannot be combined with an allow for `keep`. An entry created after the
    settings are written is not covered; Glob, Grep and the Bash sandbox still deny all of
    `top`, so the agent cannot list such a name to find it."""
    rules: list[str] = []
    chain = [keep, *keep.parents]
    current = top
    while current != keep:
        try:
            entries = sorted(current.iterdir())
        except OSError:
            break
        nxt = next(p for p in chain if p.parent == current)
        for entry in entries:
            if entry != nxt:
                rules += ["/" + str(entry), "/" + str(entry) + "/**"]
        current = nxt
    return rules


def collect_tool_results(project_dir: Path | None, run_dir: Path) -> list[str]:
    """Copy the run's persisted tool outputs next to its transcript and remove the run's
    project folder (only one this runner's workspaces produce)."""
    if project_dir is None or not project_dir.is_dir() or "-mockyard-eval-" not in project_dir.name:
        return []
    copied = []
    for f in sorted(project_dir.glob("*/tool-results/*")):
        if f.is_file():
            dest = run_dir / "tool-results" / f.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            copied.append(f.name)
    shutil.rmtree(project_dir, ignore_errors=True)
    return copied


def stop_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            continue


def wait_for_result(proc: subprocess.Popen, transcript: Path, timeout: float) -> str:
    """`exited`, `lingered` or `timeout`. `claude -p` writes its `result` event when the agent
    is done but keeps running while a background shell it started (e.g. `mockyard mock run &`)
    is alive; the agent cannot kill those under the sandbox. So a run ends at its result event
    plus a grace period, not when the process exits."""
    deadline = time.monotonic() + timeout
    seen_result_at: float | None = None
    offset = 0
    while True:
        if proc.poll() is not None:
            return "exited"
        now = time.monotonic()
        if seen_result_at is None:
            try:
                with transcript.open("rb") as f:
                    f.seek(offset)
                    chunk = f.read()
                # only complete lines; keep a partial last line for the next read
                complete = chunk[: chunk.rfind(b"\n") + 1]
                offset += len(complete)
                if b'"type":"result"' in complete or b'"type": "result"' in complete:
                    seen_result_at = now
            except OSError:
                pass
        elif now - seen_result_at > RESULT_GRACE_SECONDS:
            return "lingered"
        if now > deadline:
            return "timeout"
        time.sleep(1)


class ClaudeCodeDriver(Driver):
    name = "claude-code"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or shutil.which("claude") or "claude"

    def available(self) -> tuple[bool, str]:
        if not shutil.which(self.executable):
            return False, "claude not on PATH"
        out = subprocess.run([self.executable, "--version"], capture_output=True, text=True)
        return out.returncode == 0, out.stdout.strip() or out.stderr.strip()

    def install_skill(self, skill_dir: Path, workdir: Path) -> Path:
        dest = workdir / ".claude" / "skills" / skill_name(skill_dir)
        shutil.copytree(skill_dir, dest, ignore=shutil.ignore_patterns("__pycache__", "evals"))
        return dest

    def settings(self, req: AgentRequest) -> dict:
        work = req.workdir.resolve()
        own = session_project_dir(work)  # this run's persisted tool outputs live in there
        allow, deny = [], []
        for tool in req.allowed_tools:
            if tool in WRITE_TOOLS:
                allow.append(f"{tool}({abs_rule(work)}/**)")
            else:
                allow.append(tool)
        if own is not None and "Read" in req.allowed_tools:
            allow.append(f"Read({abs_rule(own)}/**)")
        for path in req.read_deny:
            for tool in sorted(FILE_TOOLS | WRITE_TOOLS):
                if tool == "Read" and own is not None and own.is_relative_to(path.resolve()):
                    deny += [f"Read({rule})" for rule in read_deny_around(path.resolve(), own)]
                else:
                    deny.append(f"{tool}({abs_rule(path)}/**)")
        network: dict = {"allowedDomains": []}
        if req.network == "localhost":
            network = {"allowedDomains": ["localhost", "127.0.0.1"], "allowLocalBinding": True}
        return {
            "permissions": {"allow": allow, "deny": deny, "defaultMode": "dontAsk"},
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                "network": network,
                "filesystem": {
                    "allowWrite": [abs_rule(work), abs_rule(req.tmpdir)],
                    # the whole home directory, then back in: the workspace, the venv, Python, Node
                    "denyRead": [abs_rule(Path.home()), *(abs_rule(p) for p in req.read_deny)],
                    "allowRead": [
                        abs_rule(work.parent),
                        *(abs_rule(p) for p in req.read_allow),
                        *([abs_rule(own)] if own is not None else []),
                    ],
                },
            },
            "env": {"DISABLE_AUTOUPDATER": "1"},
        }

    def command(self, req: AgentRequest, settings_file: Path) -> list[str]:
        tools = ",".join(req.allowed_tools)
        return [
            self.executable,
            "-p",
            req.prompt,
            "--model",
            req.model_id,
            "--output-format",
            "stream-json",
            "--verbose",
            "--max-turns",
            str(req.max_turns),
            "--setting-sources",
            "project",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--tools",
            tools,
            "--permission-mode",
            "dontAsk",
            "--settings",
            str(settings_file),
        ]

    def env(self, req: AgentRequest) -> dict[str, str]:
        drop = (
            "VIRTUAL_ENV",
            "UV_PROJECT_ENVIRONMENT",
            "PYTHONPATH",
            "MOCKYARD_",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
        env.update(PATH=req.path_value, TMPDIR=str(req.tmpdir) + "/", DISABLE_AUTOUPDATER="1")
        shell = agent_shell()
        if shell:
            env["CLAUDE_CODE_SHELL"] = shell
        return env

    def run(self, req: AgentRequest) -> AgentResult:
        req.run_dir.mkdir(parents=True, exist_ok=True)
        settings_file = req.run_dir / "claude-settings.json"
        settings_file.write_text(json.dumps(self.settings(req), indent=2))
        cmd = self.command(req, settings_file)
        start = time.monotonic()
        with req.transcript_path.open("w") as out, req.stderr_path.open("w") as err:
            proc = subprocess.Popen(
                cmd,
                cwd=req.workdir,
                env=self.env(req),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            outcome = wait_for_result(proc, req.transcript_path, req.timeout_seconds)
            timed_out = outcome == "timeout"
            lingered = outcome == "lingered"
            if outcome != "exited":
                stop_group(proc)
        duration = time.monotonic() - start
        collect_tool_results(session_project_dir(req.workdir), req.run_dir)
        m = metrics(req.transcript_path)
        error = None
        if timed_out:
            error = f"timed out after {req.timeout_seconds}s"
        elif m.result_subtype is None:
            error = "no result event (agent crashed?); see stderr"
        elif m.result_subtype != "success":
            error = m.result_subtype  # e.g. error_max_turns
        shown = [c if c != req.prompt else "<prompt>" for c in cmd]
        return AgentResult(
            exit_code=proc.returncode,
            timed_out=timed_out,
            duration_seconds=round(duration, 1),
            command=shown,
            model=m.model,
            turns=m.turns,
            cost_usd=m.cost_usd,
            usage=m.usage,
            tools=m.tools,
            tool_errors=m.tool_errors,
            skills_invoked=m.skills_invoked,
            result_subtype=m.result_subtype,
            final_text=m.final_text,
            error=error,
            lingered_after_result=lingered,
            sandbox_violations=m.sandbox_violations,
            permission_denials=m.permission_denials,
            result_events=m.result_events,
        )
