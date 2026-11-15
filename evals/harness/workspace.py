"""Throwaway workspaces, the `mockyard` tool environment, and process cleanup.

A run's workspace is `<tmp>/mockyard-eval-XXXX/` with `work/` (the agent's cwd), `tmp/`
(TMPDIR) and a marker file. The runner refuses to launch an agent anywhere else.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .cases import FIXTURES_DIR, REPO_ROOT, Case

MARKER = ".mockyard-eval-workspace.json"
CACHE_DIR = Path(os.environ.get("MOCKYARD_EVALS_CACHE", Path.home() / ".cache" / "mockyard-evals"))
# Tools an agent under test must never reach (clusters, containers): replaced by shims on PATH.
BLOCKED_TOOLS = ("podman", "docker", "kind", "kubectl", "helm")
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", ".pytest_cache", ".mockyard",
             ".tools"}


class UnsafeWorkspace(RuntimeError):
    pass


@dataclass
class Workspace:
    root: Path
    run_id: str

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def marker(self) -> Path:
        return self.root / MARKER


@dataclass
class ToolEnv:
    """`mockyard` installed (non-editable) from this repository into a cached venv."""

    venv: Path
    shims: Path
    digest: str
    read_paths: list[Path] = field(default_factory=list)

    @property
    def bin(self) -> Path:
        return self.venv / "bin"

    @property
    def python(self) -> Path:
        return self.bin / "python"

    def path_value(self) -> str:
        node = shutil.which("node")
        extra = [str(Path(node).resolve().parent)] if node else []
        java = shutil.which("java")
        extra += [str(Path(java).parent)] if java else []
        return os.pathsep.join(
            [
                str(self.shims),
                str(self.bin),
                *extra,
                "/usr/local/bin",
                "/opt/homebrew/bin",
                "/usr/bin",
                "/bin",
                "/usr/sbin",
                "/sbin",
            ]
        )


def source_digest(repo: Path = REPO_ROOT) -> str:
    h = hashlib.sha256()
    files = [repo / "pyproject.toml", *sorted((repo / "src").rglob("*"))]
    for f in files:
        if f.is_file() and "__pycache__" not in f.parts:
            h.update(str(f.relative_to(repo)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


def prepare_tool_env(repo: Path = REPO_ROOT, cache: Path = CACHE_DIR, *, log=print) -> ToolEnv:
    """Build once per source digest; reused by every run with the same source."""
    digest = source_digest(repo)
    python = base_python()
    venv = cache / f"venv-{digest}-py{Path(python).name.removeprefix('python')}"
    shims = cache / "shims"
    if not (venv / ".complete").exists():
        log(f"preparing mockyard venv {venv} (source digest {digest})")
        shutil.rmtree(venv, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(["uv", "venv", "--quiet", "--python", python, str(venv)], check=True)
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--quiet",
                "--python",
                str(venv / "bin" / "python"),
                f"{repo}[validate]",
            ],
            check=True,
        )
        (venv / ".complete").write_text(digest)
    shims.mkdir(parents=True, exist_ok=True)
    for tool in BLOCKED_TOOLS:
        shim = shims / tool
        shim.write_text(
            f"#!/bin/sh\necho 'eval harness: {tool} is not available in this workspace' >&2\n"
            "exit 127\n"
        )
        shim.chmod(0o755)
    base = subprocess.run(
        [str(venv / "bin" / "python"), "-c", "import sys; print(sys.base_prefix)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    reads = [venv, shims, Path(base).resolve(), *symlink_dirs(venv / "bin" / "python")]
    for exe in ("node", "java"):
        found = shutil.which(exe)
        if found:
            reads.append(Path(found).resolve().parent.parent)
    return ToolEnv(venv=venv, shims=shims, digest=digest, read_paths=reads)


def base_python() -> str:
    """A Python installed outside the home directory. The Bash sandbox denies reads of the home
    directory, and an exec through a symlink under it (uv's `cpython-3.12-...` alias) is
    refused even when the resolved folder is allowed, so a uv-managed Python cannot run there."""
    override = os.environ.get("MOCKYARD_EVALS_PYTHON")
    if override:
        return override
    home = str(Path.home())
    for minor in (14, 13, 12, 11):
        for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
            candidate = Path(prefix) / f"python3.{minor}"
            if candidate.exists() and not str(candidate.resolve()).startswith(home):
                return str(candidate)
    raise RuntimeError("no Python >= 3.11 outside the home directory; set MOCKYARD_EVALS_PYTHON")


def symlink_dirs(path: Path) -> list[Path]:
    """The installation folder (two levels up) of every hop of a symlink chain. The sandbox
    checks each path an exec goes through, so an allowed resolved path is not enough when a hop
    (uv's `cpython-3.12-...` alias) lies under a denied directory."""
    out = []
    current = path
    for _ in range(10):
        out.append(current.parent.parent)
        if not current.is_symlink():
            break
        target = Path(os.readlink(current))
        current = target if target.is_absolute() else current.parent / target
    return out


def temp_base() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def create_workspace(run_id: str, base: Path | None = None) -> Workspace:
    root = Path(tempfile.mkdtemp(prefix="mockyard-eval-", dir=base or temp_base())).resolve()
    ws = Workspace(root=root, run_id=run_id)
    ws.work.mkdir()
    ws.tmp.mkdir()
    ws.marker.write_text(json.dumps({"run_id": run_id, "created": time.time(), "pid": os.getpid()}))
    return ws


def assert_safe_workspace(
    ws: Workspace, *, repo: Path = REPO_ROOT, base: Path | None = None, fresh: bool = False
) -> None:
    """Refuse anything that is not a workspace this runner created under the temp directory."""
    root = ws.root.resolve()
    base = (base or temp_base()).resolve()
    home = Path.home().resolve()
    if not root.name.startswith("mockyard-eval-"):
        raise UnsafeWorkspace(f"{root}: not a mockyard-eval workspace")
    if root.parent != base:
        raise UnsafeWorkspace(f"{root}: not directly under the temp directory {base}")
    for forbidden in (repo.resolve(), home):
        if root == forbidden or forbidden.is_relative_to(root):
            raise UnsafeWorkspace(f"{root}: contains {forbidden}")
    if root.is_relative_to(repo.resolve()):
        raise UnsafeWorkspace(f"{root}: inside the repository")
    try:
        marker = json.loads(ws.marker.read_text())
    except (OSError, ValueError) as e:
        raise UnsafeWorkspace(f"{root}: marker missing or unreadable ({e})") from e
    if marker.get("run_id") != ws.run_id:
        raise UnsafeWorkspace(f"{root}: marker belongs to run {marker.get('run_id')!r}")
    if not ws.work.is_dir() or ws.work.resolve().parent != root:
        raise UnsafeWorkspace(f"{root}: work/ missing")
    if fresh and any(ws.work.iterdir()):
        raise UnsafeWorkspace(f"{ws.work}: not empty before the scaffold")


def run_scaffold(case: Case, ws: Workspace, extra_env: dict[str, str] | None = None) -> None:
    """`extra_env`: a live case's scaffold gets `RUN_PREFIX` (its names carry it)."""
    assert_safe_workspace(ws, fresh=True)
    if case.scaffold is None:
        return
    env = {**os.environ, "FIXTURES": str(FIXTURES_DIR), "CASE_DIR": str(case.path),
           **(extra_env or {})}
    subprocess.run(["bash", str(case.scaffold)], cwd=ws.work, env=env, check=True, timeout=120)


def snapshot(root: Path) -> dict[str, str]:
    out = {}
    for f in sorted(root.rglob("*")):
        if f.is_file() and not (set(f.relative_to(root).parts) & SKIP_DIRS):
            out[str(f.relative_to(root))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def copy_outputs(ws: Workspace, before: dict[str, str], dest: Path) -> list[str]:
    """Copy files the run created or changed into dest; returns their relative paths."""
    after = snapshot(ws.work)
    changed = [p for p, h in after.items() if before.get(p) != h]
    for rel in changed:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ws.work / rel, target)
    deleted = sorted(set(before) - set(after))
    if deleted:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "_deleted.txt").write_text("\n".join(deleted) + "\n")
    return changed


def processes_in(root: Path) -> list[int]:
    """PIDs whose cwd is inside root, or whose command line names root."""
    pids: set[int] = set()
    root_s = str(root.resolve())
    try:
        out = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-Fpn"], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    pid = None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            name = line[1:]
            if (
                name == root_s
                or name.startswith(root_s + "/")
                or name.startswith(root_s.replace("/private/", "/", 1) + "/")
            ):
                pids.add(pid)
    try:
        out = subprocess.run(
            ["pgrep", "-f", root_s.replace("/private/", "/", 1)], capture_output=True, text=True
        ).stdout
        pids |= {int(p) for p in out.split()}
    except OSError:
        pass
    pids.discard(os.getpid())
    return sorted(pids)


def kill_processes_in(root: Path) -> list[int]:
    pids = processes_in(root)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        if sig == signal.SIGTERM and pids:
            time.sleep(1.0)
    return pids


def remove_workspace(ws: Workspace) -> None:
    assert_safe_workspace(ws)
    shutil.rmtree(ws.root, ignore_errors=True)


def python_for_graders(tool_env: ToolEnv | None) -> str:
    return str(tool_env.python) if tool_env else sys.executable
