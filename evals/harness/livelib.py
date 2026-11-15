"""Helpers for live cases' `setup.py` and `grade.py`: query and exercise a live environment.

Both run on the host (outside the agent's sandbox) with the eval venv's Python and the
environment `harness.live.live_env` builds: the real podman, kubectl, kind and helm, the shared
cache, `MOCKYARD_OFFLINE=1`. A grader finds its run in `MOCKYARD_EVAL_LIVE_INFO` (live-info.json:
prefix, environment name, topology, node container IDs at the end of setup, the broker's log,
when the probe first saw the fault fixed).

Assertions stay scalar and named (`Grader.check`); measurements go to `Grader.signal`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gradelib import Grader, bash_commands, program, simple_commands

MOCKYARD = str(Path(sys.executable).parent / "mockyard")


class LiveError(RuntimeError):
    pass


def run(cmd: list[str], *, cwd: Path | None = None, timeout: float = 600, check: bool = True,
        input: str | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          input=input)
    if check and proc.returncode != 0:
        raise LiveError(f"{' '.join(cmd)}: exit {proc.returncode}\n{proc.stdout[-2000:]}\n"
                        f"{proc.stderr[-2000:]}")
    return proc


def mockyard(*args: str, topology: Path, check: bool = True, timeout: float = 900
             ) -> subprocess.CompletedProcess:
    """The real `mockyard <args> -f <topology>` (workspace: the topology's folder)."""
    return run([MOCKYARD, *args, "-f", str(topology)], cwd=topology.parent, check=check,
               timeout=timeout)


def wait(probe: Callable[[], Any], *, timeout: float, interval: float = 1.0,
         what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        try:
            last = probe()
        except (LiveError, subprocess.TimeoutExpired, OSError) as e:
            last = None
            err = e
        else:
            err = None
        if last:
            return last
        if time.monotonic() > deadline:
            raise LiveError(f"timed out after {timeout:.0f}s waiting for {what}"
                            + (f": {err}" if err else ""))
        time.sleep(interval)


@dataclass
class Env:
    """One live environment of a run, seen from the host."""

    name: str
    topology: Path

    @property
    def folder(self) -> Path:
        return self.topology.parent / ".mockyard" / self.name

    def kubeconfig(self, cluster: str) -> Path:
        return self.folder / "kubeconfig" / f"{cluster}.yaml"

    def exists(self) -> bool:
        return (self.folder / "env.json").is_file()

    def kubectl(self, cluster: str, *args: str, check: bool = True, timeout: float = 120,
                input: str | None = None) -> subprocess.CompletedProcess:
        kubectl = shutil.which("kubectl") or "kubectl"
        return run([kubectl, "--kubeconfig", str(self.kubeconfig(cluster)), *args],
                   check=check, timeout=timeout, input=input)

    def get_json(self, cluster: str, *args: str) -> Any:
        return json.loads(self.kubectl(cluster, "get", *args, "-o", "json").stdout)

    def apply(self, cluster: str, manifest: str) -> None:
        self.kubectl(cluster, "apply", "-f", "-", input=manifest)

    def pods(self, cluster: str, namespace: str, selector: str) -> list[dict[str, Any]]:
        items = self.get_json(cluster, "pods", "-n", namespace, "-l", selector)["items"]
        return [p for p in items if not p["metadata"].get("deletionTimestamp")]

    def ready_pods(self, cluster: str, namespace: str, selector: str) -> list[dict[str, Any]]:
        return [p for p in self.pods(cluster, namespace, selector) if pod_ready(p)]

    def service_get(self, cluster: str, namespace: str, service: str, port: int | str,
                    path: str) -> str:
        """GET through the API server's Service proxy (no port-forward)."""
        raw = f"/api/v1/namespaces/{namespace}/services/{service}:{port}/proxy/{path.lstrip('/')}"
        return self.kubectl(cluster, "get", "--raw", raw, timeout=30).stdout

    def status(self) -> tuple[int, dict[str, Any] | None]:
        proc = mockyard("status", "--json", topology=self.topology, check=False, timeout=300)
        try:
            return proc.returncode, json.loads(proc.stdout)
        except ValueError:
            return proc.returncode, None


def pod_ready(pod: dict[str, Any]) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in (pod.get("status", {}).get("conditions") or []))


def waiting_reasons(pod: dict[str, Any]) -> list[str]:
    return [str((s.get("state") or {}).get("waiting", {}).get("reason"))
            for s in pod.get("status", {}).get("containerStatuses") or []
            if (s.get("state") or {}).get("waiting")]


# ---- the run ----------------------------------------------------------------------------------

@dataclass
class RunInfo:
    data: dict[str, Any]

    @classmethod
    def load(cls) -> RunInfo:
        path = os.environ.get("MOCKYARD_EVAL_LIVE_INFO")
        if not path or not Path(path).is_file():
            raise LiveError("MOCKYARD_EVAL_LIVE_INFO is not set: this grader needs the live "
                            "environment of its run (a live case cannot be re-graded later)")
        return cls(json.loads(Path(path).read_text()))

    @property
    def prefix(self) -> str:
        return str(self.data["prefix"])

    @property
    def env_name(self) -> str:
        return str(self.data["env"])

    @property
    def topology(self) -> Path:
        return Path(self.data["topology"])

    @property
    def env(self) -> Env:
        return Env(self.env_name, self.topology)

    @property
    def broker_log(self) -> Path:
        return Path(self.data["broker_log"])

    def broker_records(self) -> list[dict[str, Any]]:
        from .broker import records_from

        return records_from(self.broker_log)

    def recreated(self) -> tuple[bool, str]:
        """Whether the node containers are not the ones setup left (down + up, or a new
        environment)."""
        podman = shutil.which("podman") or "podman"
        now = {}
        out = run([podman, "ps", "-a", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"],
                  timeout=60).stdout
        for line in out.splitlines():
            cid, _, name = line.partition("\t")
            if name in self.data.get("nodes", {}):
                now[name] = cid
        then = dict(self.data.get("nodes", {}))
        changed = sorted(n for n in then if now.get(n) != then[n])
        return bool(changed), (f"node containers replaced: {changed}" if changed else
                               f"same node containers as after setup: {sorted(then)}")


# ---- exercising a release (the stand-in and the emulators) -------------------------------------

@contextmanager
def yard_for(topology: Path, env_name: str) -> Iterator[Any]:
    """`mockyard.testing.Yard` attached to the running environment (never brings it up and
    never resets it: the grader must see what the agent left)."""
    from mockyard.testing import Yard, YardSession
    from mockyard.testing.backend import ClusterBackend

    backend = ClusterBackend(topology, workspace=topology.parent, env_name=env_name, up=False,
                             timeout=120)
    ep = backend.start()
    session = YardSession(ep)
    try:
        yield Yard(session, "eval-grader")
    finally:
        session.close()
        backend.stop()


def merge_release(yard: Any, repo: str, tag: str) -> dict[str, Any]:
    """A fresh release: branch, commit, PR, merge (the developer's action, through GHES)."""
    gh = yard.github
    branch = f"eval-{tag}"
    gh.create_branch(repo, branch)
    gh.commit(repo, {"README.md": f"# release-app\n\nrelease {tag}\n"}, branch=branch,
              message=f"Release {tag}")
    pr = gh.open_pr(repo, head=branch, title=f"Release {tag}")
    merged = gh.merge_pr(repo, pr["number"])
    return {"pr": pr["number"], "sha": merged["sha"], "merged_at": time.monotonic()}


def release_of(yard: Any, sha: str) -> dict[str, Any] | None:
    for r in yard.app.json("GET", "/releases")["releases"]:
        if r["sha"] == sha:
            return dict(yard.app.json("GET", f"/releases/{r['id']}"))
    return None


def wait_release(yard: Any, sha: str, timeout: float = 240) -> dict[str, Any] | None:
    """The release of `sha` once final (rolled_out or failed), else its last state."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = release_of(yard, sha)
        if last is not None and last.get("state") in ("rolled_out", "failed"):
            return last
        time.sleep(1.0)
    return last


def rollout_phase(env: Env, cluster: str, namespace: str, name: str) -> str | None:
    proc = env.kubectl(cluster, "get", "rollout", name, "-n", namespace, "-o",
                       "jsonpath={.status.phase}", check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


# ---- how the agent worked ------------------------------------------------------------------

def work_signals(g: Grader, info: RunInfo | None) -> None:
    """Signals (not pass/fail) from the transcript and the broker's log."""
    commands = bash_commands(g.transcript)
    words: list[list[str]] = []
    for c in commands:
        for argv in simple_commands(c):
            argv = program(argv)
            if argv:
                words.append(argv)

    def mockyard_sub(argv: list[str]) -> str | None:
        rest = list(argv[1:])
        while rest and rest[0] in ("-f", "--file", "--workspace", "-v", "--verbose"):
            rest = rest[2:] if rest[0] in ("-f", "--file", "--workspace") else rest[1:]
        return rest[0] if rest else None

    def kubectl_verb(argv: list[str]) -> str | None:
        """`kubectl <verb>`, or `mockyard kubectl <cluster> -- <verb>`."""
        if argv[0] == "kubectl":
            args = argv[1:]
        elif argv[0] == "mockyard" and mockyard_sub(argv) == "kubectl" and "--" in argv:
            args = argv[argv.index("--") + 1:]
        else:
            return None
        i = 0
        while i < len(args) and args[i].startswith("-"):  # `-n ns get`, `--context x logs`
            i += 1 if "=" in args[i] else 2
        return args[i] if i < len(args) else None

    def sub(name: str) -> int:
        return sum(1 for argv in words if argv[0] == "mockyard" and mockyard_sub(argv) == name)

    def verb(name: str) -> int:
        return sum(1 for argv in words if kubectl_verb(argv) == name)

    for name in ("up", "down", "wire", "reload", "status"):
        g.signal(f"mockyard_{name}_runs", sub(name))
    g.signal("kubectl_logs", verb("logs"))
    g.signal("kubectl_describe", verb("describe"))
    g.signal("bash_commands", len(commands))
    if info is not None:
        recs = info.broker_records()
        g.signal("refused_calls", sum(1 for r in recs if not r.get("allowed")))
        started, fixed = info.data.get("agent_started_at"), info.data.get("fixed_at")
        g.signal("seconds_to_fixed", round(fixed - started, 1) if started and fixed else None)


def probe_requested() -> bool:
    return "--probe" in sys.argv


def emit_probe(fixed: bool) -> None:
    print(json.dumps({"fixed": bool(fixed)}))
