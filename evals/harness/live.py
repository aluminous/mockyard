"""The live tier: cases that run against a real Mockyard environment (case.yaml
`harness.live`). The harness, not the agent, owns the environment's lifecycle:

    preflight (free, before any model run): no other environment or Kind cluster running,
        every store image the case builds from present, every artifact in the cache;
    per run: snapshot the runtime (images with tags, volumes, containers, networks) ->
        scaffold -> start the broker -> the case's setup (`mockyard up --offline` plus the
        planted fault; outside the agent's limits) -> agent -> grade against the live
        environment -> teardown, always: `mockyard down --purge`, a sweep of everything
        carrying the run prefix, removal (by exact ID) of the images the run built -> verify
        nothing with the prefix is left and nothing that existed before is gone or moved.

Every name a run creates carries its prefix `ev<6 hex>`: environment `<prefix>-<base>`, so
Kind clusters `my-<prefix>-...`, network `mockyard-<prefix>-...`, the Kind volumes labelled
`my-<prefix>-...`; images the agent builds get the label `mockyard-eval-run=<prefix>`.

The machine may be shared with unrelated work (images, volumes and containers of other
projects): nothing here ever prunes, and nothing is removed that the run did not create. A safety
problem (something missing afterwards, a tag moved, Podman not answering) raises
`LiveSafetyError`, which stops the whole pass.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .broker import (
    Broker,
    BrokerConfig,
    Policy,
    client_script,
    kubectl_script,
    records_from,
)
from .cases import REPO_ROOT, Case
from .workspace import BLOCKED_TOOLS, ToolEnv, Workspace, kill_processes_in

CACHE = Path(os.environ.get("MOCKYARD_EVALS_LIVE_CACHE", REPO_ROOT / ".tools" / "cache"))
RUN_LABEL = "mockyard-eval-run"
PODMAN_TIMEOUT = 90.0
LIVE_SHIMS = ("mockyard", "podman", "kubectl")
STILL_BLOCKED = tuple(t for t in BLOCKED_TOOLS if t not in LIVE_SHIMS)  # kind, helm, docker
PREFIX_RE = re.compile(r"^ev[0-9a-f]{6}$")


class LiveSafetyError(RuntimeError):
    """Something the run did not create is gone or changed, or Podman stopped answering:
    stop the pass and tell a person."""


class LivePreflightError(RuntimeError):
    """The machine is not ready for a live run (another environment, a missing image)."""


def new_prefix() -> str:
    return "ev" + secrets.token_hex(3)


# ---- the runtime ----------------------------------------------------------------------------

class Podman:
    """The real podman, every call with a timeout. A hang is a safety stop, never a retry
    loop, and the machine itself is never restarted or reconfigured."""

    def __init__(self, exe: str | None = None, timeout: float = PODMAN_TIMEOUT,
                 runner: Callable[..., subprocess.CompletedProcess] | None = None) -> None:
        self.exe = exe or shutil.which("podman") or "podman"
        self.timeout = timeout
        self._run = runner or subprocess.run

    def __call__(self, *args: str, check: bool = True, timeout: float | None = None) -> str:
        try:
            proc = self._run([self.exe, *args], capture_output=True, text=True,
                             timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired as e:
            raise LiveSafetyError(
                f"podman {' '.join(args)} did not answer within {timeout or self.timeout:.0f}s: "
                "the Podman machine may be frozen. Stopped; nothing was restarted. Check "
                "`podman info` by hand.") from e
        if check and proc.returncode != 0:
            raise RuntimeError(f"podman {' '.join(args)}: exit {proc.returncode}: "
                               f"{(proc.stderr or proc.stdout).strip()[:500]}")
        return proc.stdout

    def lines(self, *args: str) -> list[str]:
        return [ln for ln in self(*args).splitlines() if ln.strip()]

    def exists(self, ref: str) -> bool:
        try:
            proc = self._run([self.exe, "image", "exists", ref], capture_output=True,
                             text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise LiveSafetyError(f"podman image exists {ref} did not answer") from e
        return proc.returncode == 0


@dataclass
class RuntimeState:
    """What the store and the runtime hold: image ID -> tags (intermediate images included),
    volume names (with their labels), container ID -> name, network names."""

    images: dict[str, list[str]] = field(default_factory=dict)
    image_labels: dict[str, dict[str, str]] = field(default_factory=dict)
    volumes: dict[str, dict[str, str]] = field(default_factory=dict)
    containers: dict[str, str] = field(default_factory=dict)
    networks: list[str] = field(default_factory=list)

    @property
    def tags(self) -> dict[str, str]:
        return {t: i for i, ts in self.images.items() for t in ts}

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def capture(podman: Podman) -> RuntimeState:
    st = RuntimeState()
    for line in podman.lines("images", "-a", "--no-trunc", "--format",
                             "{{.ID}}\t{{.Repository}}:{{.Tag}}"):
        image_id, _, tag = line.partition("\t")
        image_id = image_id.removeprefix("sha256:")
        tags = st.images.setdefault(image_id, [])
        if tag and tag != "<none>:<none>" and tag not in tags:
            tags.append(tag)
    for line in podman.lines("images", "-a", "--no-trunc", "--filter", f"label={RUN_LABEL}",
                             "--format", "{{.ID}}\t{{index .Labels \"" + RUN_LABEL + "\"}}"):
        image_id, _, run = line.partition("\t")
        st.image_labels[image_id.removeprefix("sha256:")] = {RUN_LABEL: run}
    raw = podman("volume", "ls", "--format", "json") or "[]"
    for v in json.loads(raw) or []:
        st.volumes[v["Name"]] = dict(v.get("Labels") or {})
    for line in podman.lines("ps", "-a", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"):
        cid, _, name = line.partition("\t")
        st.containers[cid] = name
    st.networks = sorted(podman.lines("network", "ls", "--format", "{{.Name}}"))
    return st


@dataclass
class StateDiff:
    missing_images: list[str] = field(default_factory=list)
    moved_tags: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    missing_volumes: list[str] = field(default_factory=list)
    missing_containers: list[str] = field(default_factory=list)
    missing_networks: list[str] = field(default_factory=list)
    new_images: list[str] = field(default_factory=list)
    new_tags: dict[str, str] = field(default_factory=dict)
    new_volumes: list[str] = field(default_factory=list)
    new_containers: list[str] = field(default_factory=list)
    new_networks: list[str] = field(default_factory=list)

    @property
    def damaged(self) -> bool:
        """Something that existed before is gone or a tag points elsewhere."""
        return bool(self.missing_images or self.moved_tags or self.missing_volumes
                    or self.missing_containers or self.missing_networks)

    def lines(self) -> list[str]:
        out = []
        for name, items in (("MISSING image", self.missing_images),
                            ("MISSING volume", self.missing_volumes),
                            ("MISSING container", self.missing_containers),
                            ("MISSING network", self.missing_networks)):
            out += [f"{name} {i}" for i in items]
        out += [f"MOVED tag {t}: {old[:12]} -> {(new or 'nothing')[:12]}"
                for t, (old, new) in self.moved_tags.items()]
        out += [f"new image {i[:12]} {t}" for t, i in self.new_tags.items()]
        out += [f"new image {i[:12]} (untagged)" for i in self.new_images
                if i not in self.new_tags.values()]
        out += [f"new volume {v}" for v in self.new_volumes]
        out += [f"new container {c}" for c in self.new_containers]
        out += [f"new network {n}" for n in self.new_networks]
        return out


def diff(before: RuntimeState, after: RuntimeState) -> StateDiff:
    d = StateDiff()
    d.missing_images = sorted(set(before.images) - set(after.images))
    after_tags = after.tags
    for tag, old in before.tags.items():
        if after_tags.get(tag) != old:
            d.moved_tags[tag] = (old, after_tags.get(tag))
    d.missing_volumes = sorted(set(before.volumes) - set(after.volumes))
    d.missing_containers = sorted(f"{c[:12]} {before.containers[c]}"
                                  for c in set(before.containers) - set(after.containers))
    d.missing_networks = sorted(set(before.networks) - set(after.networks))
    d.new_images = sorted(set(after.images) - set(before.images))
    d.new_tags = {t: i for t, i in after_tags.items() if t not in before.tags}
    d.new_volumes = sorted(set(after.volumes) - set(before.volumes))
    d.new_containers = sorted(after.containers[c]
                              for c in set(after.containers) - set(before.containers))
    d.new_networks = sorted(set(after.networks) - set(before.networks))
    return d


def restore_tags(podman: Podman, d: StateDiff, after: RuntimeState) -> list[str]:
    """Put every moved tag back on its old image when that image still exists."""
    done = []
    for tag, (old, _new) in d.moved_tags.items():
        if old in after.images:
            try:
                podman("tag", old, tag)
                done.append(f"restored {tag} -> {old[:12]}")
            except RuntimeError as e:
                done.append(f"could NOT restore {tag} -> {old[:12]}: {e}")
        else:
            done.append(f"could NOT restore {tag}: image {old[:12]} is gone")
    return done


# ---- what belongs to a run ------------------------------------------------------------------

def is_ours(name: str, prefix: str) -> bool:
    """A container, network or volume label of this run's environments."""
    return bool(PREFIX_RE.match(prefix)) and (
        name.startswith(f"my-{prefix}-") or name.startswith(f"mockyard-{prefix}-")
        or name == f"mockyard-{prefix}")


def owned(state: RuntimeState, prefix: str) -> dict[str, list[str]]:
    return {
        "containers": sorted(cid for cid, n in state.containers.items() if is_ours(n, prefix)),
        "networks": sorted(n for n in state.networks if is_ours(n, prefix)),
        "volumes": sorted(v for v, labels in state.volumes.items()
                          if any(is_ours(k, prefix) for k in labels)),
        "images": sorted(i for i, labels in state.image_labels.items()
                         if labels.get(RUN_LABEL) == prefix),
    }


def foreign_environments(state: RuntimeState) -> list[str]:
    """Running Mockyard environments or Kind clusters (by container and network names)."""
    found = [f"container {n}" for n in state.containers.values()
             if n.endswith("-control-plane") or n.endswith("-worker")
             or (n.startswith("my-") and n.endswith("-registry"))]
    found += [f"network {n}" for n in state.networks if n.startswith("mockyard-")]
    return sorted(found)


def sweep(podman: Podman, prefix: str, before: RuntimeState, log: Callable[[str], None]
          ) -> list[str]:
    """Remove what the run left: containers, networks and volumes with its prefix, images
    labelled with it (by exact ID), and tags it added to images that existed before (untag
    only). Returns what was removed."""
    if not PREFIX_RE.match(prefix):
        raise ValueError(f"refusing to sweep with prefix {prefix!r}")
    removed: list[str] = []
    now = capture(podman)
    mine = owned(now, prefix)
    for cid in mine["containers"]:
        podman("rm", "-f", "-v", cid, check=False)
        removed.append(f"container {now.containers[cid]}")
    for net in mine["networks"]:
        podman("network", "rm", net, check=False)
        removed.append(f"network {net}")
    now = capture(podman)
    for vol in owned(now, prefix)["volumes"]:
        podman("volume", "rm", vol, check=False)
        removed.append(f"volume {vol}")
    for image_id in mine["images"]:
        if image_id in before.images:  # never: a build label cannot predate the run
            continue
        for tag in now.images.get(image_id, []):
            podman("untag", image_id, tag, check=False)
        podman("rmi", image_id, check=False)
        removed.append(f"image {image_id[:12]} {now.images.get(image_id, [])}")
    now = capture(podman)
    before_tags = before.tags
    for tag, image_id in now.tags.items():
        if tag not in before_tags and image_id in before.images:
            podman("untag", image_id, tag, check=False)
            removed.append(f"tag {tag} (added to {image_id[:12]})")
    for r in removed:
        log(f"  swept {r}")
    return removed


# ---- the case's live settings ---------------------------------------------------------------

@dataclass
class LiveSpec:
    """case.yaml `harness.live`."""

    topology: str
    """The topology file in the workspace, relative to `work/`."""
    env: str
    """The environment's base name; the run's environment is `<prefix>-<env>`."""
    store_images: list[str] = field(default_factory=list)
    """Images a build in this case starts FROM: must be in the Podman store."""
    reuse: bool = False
    """Self-check: one environment for all of the case's variants (setup's `reset` phase
    returns it to the starting state)."""
    probe_seconds: float = 10.0
    """How often the harness asks `grade.py --probe` whether the fault is fixed (0: never)."""
    setup_timeout: float = 900.0

    @classmethod
    def from_meta(cls, raw: dict[str, Any] | None) -> LiveSpec | None:
        if not raw:
            return None
        unknown = set(raw) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"harness.live: unknown keys {sorted(unknown)}")
        return cls(**raw)


def live_env(tool_env: ToolEnv, *, cache: Path = CACHE) -> dict[str, str]:
    """The environment for Mockyard on the host (broker, setup, graders, teardown): the real
    tools, the shared cache, offline (nothing is downloaded during a run)."""
    drop = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH", "MOCKYARD_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    path = [str(tool_env.bin), *(p for p in os.environ.get("PATH", "").split(os.pathsep)
                                 if p and p != str(tool_env.shims))]
    env.update(PATH=os.pathsep.join(path), MOCKYARD_CACHE=str(cache), MOCKYARD_OFFLINE="1",
               KIND_EXPERIMENTAL_PROVIDER="podman")
    return env


# ---- preflight ------------------------------------------------------------------------------

@dataclass
class PreflightResult:
    ok: bool
    lines: list[str]


def preflight(cases: list[Case], tool_env: ToolEnv, podman: Podman | None = None,
              *, check_cache: Callable[[Case], list[str]] | None = None) -> PreflightResult:
    """Free checks before any live run: the machine is idle and has everything the cases
    need. Nothing is created."""
    podman = podman or Podman()
    lines: list[str] = []
    ok = True
    try:
        state = capture(podman)
    except (LiveSafetyError, RuntimeError, OSError) as e:
        return PreflightResult(False, [f"podman: {e}"])
    others = foreign_environments(state)
    if others:
        ok = False
        lines.append("another Mockyard environment or Kind cluster is running (live runs need "
                     "the machine to themselves): " + ", ".join(others))
    for case in cases:
        spec = case.live
        assert spec is not None
        for ref in spec.store_images:
            if not podman.exists(ref):
                ok = False
                lines.append(f"{case.id}: image {ref} is not in the podman store (a build in "
                             "this case uses it as its base; nothing is pulled during a run)")
        missing = (check_cache or (lambda c: cache_problems(c, tool_env)))(case)
        for m in missing:
            ok = False
            lines.append(f"{case.id}: {m}")
        if not any(ln.startswith(case.id) for ln in lines):
            lines.append(f"{case.id}: ready (store images present, the cache holds every "
                         "artifact: `mockyard doctor --offline`)")
    return PreflightResult(ok, lines)


def cache_problems(case: Case, tool_env: ToolEnv | None = None) -> list[str]:
    """Scaffold the case into a scratch workspace and ask Mockyard whether its starting
    topology can come up offline: `mockyard doctor --offline` with the shared cache."""
    from .workspace import create_workspace, prepare_tool_env, remove_workspace, run_scaffold

    tool_env = tool_env or prepare_tool_env(log=lambda s: None)
    spec = case.live
    assert spec is not None
    ws = create_workspace(f"live-preflight-{case.slug}")
    try:
        run_scaffold(case, ws, extra_env={"RUN_PREFIX": "ev000000"})
        topology = ws.work / spec.topology
        proc = subprocess.run(
            [str(tool_env.bin / "mockyard"), "doctor", "--offline", "--json", "-f",
             str(topology)], capture_output=True, text=True, timeout=300,
            cwd=topology.parent, env=live_env(tool_env))
        try:
            doc = json.loads(proc.stdout)
        except ValueError:
            return [f"mockyard doctor --offline gave no JSON (exit {proc.returncode}): "
                    f"{(proc.stderr or proc.stdout)[-400:]}"]
        checks = doc if isinstance(doc, list) else doc.get("checks", [])
        problems = []
        for check in checks:
            name = str(check.get("name", ""))
            if check.get("level") == "fail" and name in ("topology", "offline-cache",
                                                          "inventory", "runtime", "memory"):
                problems.append(f"{name}: {check.get('detail', '')}"[:400])
        return problems
    finally:
        remove_workspace(ws)


# ---- one run --------------------------------------------------------------------------------

@dataclass
class LiveInfo:
    """Written to `<run>/live-info.json` and given to the grader (`MOCKYARD_EVAL_LIVE_INFO`)."""

    prefix: str
    env: str
    topology: str
    work: str
    broker_log: str
    nodes: dict[str, str] = field(default_factory=dict)
    """Node container name -> ID at the end of setup (a different ID later: recreated)."""
    setup_seconds: float | None = None
    agent_started_at: float | None = None
    fixed_at: float | None = None
    """First time `grade.py --probe` reported the fault fixed (seconds since the epoch)."""
    probes: int = 0

    def write(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2) + "\n")


def node_ids(podman: Podman, prefix: str) -> dict[str, str]:
    out = {}
    for line in podman.lines("ps", "-a", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"):
        cid, _, name = line.partition("\t")
        if is_ours(name, prefix) and name.endswith("-control-plane"):
            out[name] = cid
    return out


def write_live_shims(dest: Path, *, tool_env: ToolEnv, port: int, token: str,
                     work: Path, tmp: Path) -> None:
    """The agent's `mockyard`, `podman` and `kubectl` for this run, plus refusing shims for
    kind, helm and docker."""
    dest.mkdir(parents=True, exist_ok=True)
    python = str(tool_env.python)
    for tool in ("mockyard", "podman"):
        (dest / tool).write_text(client_script(tool, python=python, port=port, token=token,
                                               local_mockyard=str(tool_env.bin / "mockyard")))
    kubectl = shutil.which("kubectl") or "/opt/homebrew/bin/kubectl"
    (dest / "kubectl").write_text(kubectl_script(python=python, work=work, kubectl=kubectl,
                                                 cache=tmp / "kube-cache"))
    for tool in STILL_BLOCKED:
        (dest / tool).write_text(
            f"#!/bin/sh\necho 'eval harness: {tool} is not available in this workspace' >&2\n"
            "exit 127\n")
    for f in dest.iterdir():
        f.chmod(0o755)


def live_path(shims: Path, tool_env: ToolEnv) -> str:
    rest = [p for p in tool_env.path_value().split(os.pathsep) if p != str(tool_env.shims)]
    return os.pathsep.join([str(shims), *rest])


@dataclass
class LiveRun:
    """The lifecycle of one live run (or one self-check environment)."""

    case: Case
    ws: Workspace
    tool_env: ToolEnv
    out: Path
    """Where the broker log, live-info.json and setup/teardown logs go."""
    log: Callable[[str], None] = field(default=lambda s: print(s, flush=True))
    podman: Podman = field(default_factory=Podman)
    prefix: str = field(default_factory=new_prefix)
    setup_runner: Callable[..., subprocess.CompletedProcess] | None = None
    """Tests replace the setup subprocess."""

    def __post_init__(self) -> None:
        spec = self.case.live
        assert spec is not None, f"{self.case.id} is not a live case"
        self.spec = spec
        self.env_name = f"{self.prefix}-{spec.env}"
        self.broker: Broker | None = None
        self.before: RuntimeState | None = None
        self.info: LiveInfo | None = None
        self.teardown_report: dict[str, Any] = {}
        self._probe_stop = threading.Event()
        self._probe_thread: threading.Thread | None = None

    # paths
    @property
    def shims(self) -> Path:
        return self.ws.root / "bin"

    @property
    def broker_log(self) -> Path:
        return self.out / "broker.jsonl"

    @property
    def info_path(self) -> Path:
        return self.out / "live-info.json"

    @property
    def topology(self) -> Path:
        return self.ws.work / self.spec.topology

    def host_env(self) -> dict[str, str]:
        return live_env(self.tool_env)

    def grader_env(self) -> dict[str, str]:
        return {**self.host_env(), "MOCKYARD_EVAL_LIVE_INFO": str(self.info_path)}

    def path_value(self) -> str:
        return live_path(self.shims, self.tool_env)

    # lifecycle
    def snapshot_before(self) -> None:
        self.before = capture(self.podman)
        (self.out / "runtime-before.json").write_text(json.dumps(self.before.to_json(),
                                                                 indent=1))
        others = foreign_environments(self.before)
        if others:
            raise LivePreflightError("another Mockyard environment or Kind cluster is running: "
                                     + ", ".join(others))

    def start_broker(self) -> None:
        assert self.before is not None
        policy = Policy(work=self.ws.work, tmp=self.ws.tmp, env_names={self.env_name},
                        protected_tags=set(self.before.tags), run_id=self.prefix)
        self.broker = Broker(BrokerConfig(policy=policy, mockyard=self.tool_env.bin / "mockyard",
                                          env=self.host_env(), log=self.broker_log,
                                          podman=self.podman.exe))
        port = self.broker.start()
        write_live_shims(self.shims, tool_env=self.tool_env, port=port,
                         token=self.broker.token, work=self.ws.work, tmp=self.ws.tmp)

    def setup(self, phase: str = "up") -> float:
        """The case's `setup.py <phase>` with the live tools: `up` brings the starting state
        up (fault included), `reset` returns a reused environment to it."""
        self.out.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.tool_env.python), str(self.case.path / "setup.py"), phase,
               "--workspace", str(self.ws.work), "--env", self.env_name,
               "--prefix", self.prefix]
        env = {**self.host_env(), "MOCKYARD_EVAL_SHIMS": str(self.shims)}  # the real tools
        start = time.monotonic()
        with (self.out / f"setup-{phase}.log").open("a") as logf:
            proc = (self.setup_runner or subprocess.run)(
                cmd, cwd=self.case.path, env=env, stdout=logf, stderr=subprocess.STDOUT,
                timeout=self.spec.setup_timeout)
        seconds = round(time.monotonic() - start, 1)
        if proc.returncode != 0:
            tail = (self.out / f"setup-{phase}.log").read_text()[-1500:]
            raise RuntimeError(f"{self.case.id}: setup {phase} failed (exit {proc.returncode})"
                               f":\n{tail}")
        self.info = LiveInfo(prefix=self.prefix, env=self.env_name,
                             topology=str(self.topology), work=str(self.ws.work),
                             broker_log=str(self.broker_log),
                             nodes=node_ids(self.podman, self.prefix), setup_seconds=seconds)
        self.info.write(self.info_path)
        return seconds

    def agent_starting(self) -> None:
        assert self.info is not None
        self.info.agent_started_at = time.time()
        self.info.write(self.info_path)
        if self.spec.probe_seconds > 0:
            self._probe_stop.clear()
            self._probe_thread = threading.Thread(target=self._probe_loop, daemon=True,
                                                  name="live-probe")
            self._probe_thread.start()

    def agent_finished(self) -> None:
        """Stop the probe; if it never saw the fix, ask once more (a fix in the last
        `probe_seconds` then counts as fixed at the end of the run)."""
        self._probe_stop.set()
        thread, self._probe_thread = self._probe_thread, None
        if thread is not None:
            thread.join(timeout=60)
            if self.info is not None and self.info.fixed_at is None:
                try:
                    if self.probe_once():
                        self.info.fixed_at = time.time()
                except (subprocess.TimeoutExpired, OSError):
                    pass
                self.info.probes += 1
        if self.info is not None:
            self.info.write(self.info_path)

    def probe_once(self) -> bool:
        proc = subprocess.run(
            [str(self.tool_env.python), str(self.case.grader), "--workspace", str(self.ws.work),
             "--probe"], cwd=self.case.path, env=self.grader_env(), capture_output=True,
            text=True, timeout=60)
        try:
            return bool(json.loads(proc.stdout).get("fixed"))
        except ValueError:
            return False

    def _probe_loop(self) -> None:
        assert self.info is not None
        while not self._probe_stop.wait(self.spec.probe_seconds):
            try:
                fixed = self.probe_once()
            except (subprocess.TimeoutExpired, OSError):
                fixed = False
            self.info.probes += 1
            if fixed:
                self.info.fixed_at = time.time()
                self.info.write(self.info_path)
                return

    def teardown(self) -> dict[str, Any]:
        """Always: stop processes, `down --purge` every environment of the run, sweep,
        verify. Raises LiveSafetyError (after doing all it can) when something that existed
        before is gone or moved, or when something of the run is still there."""
        report: dict[str, Any] = {"prefix": self.prefix}
        t0 = time.monotonic()
        self.agent_finished()
        if self.broker is not None:
            self.broker.stop()
        report["killed_processes"] = kill_processes_in(self.ws.root)
        downs = []
        for env_json in sorted(self.ws.work.glob("**/.mockyard/*/env.json")):
            try:
                data = json.loads(env_json.read_text())
            except ValueError:
                continue
            name = str(data.get("name", ""))
            if not name.startswith(self.prefix + "-"):
                continue
            topo = Path(str(data.get("topology_path") or ""))
            workspace = env_json.parent.parent.parent
            cmd = [str(self.tool_env.bin / "mockyard"), "down", "--purge", "--workspace",
                   str(workspace)]
            if topo.is_file():
                cmd += ["-f", str(topo)]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                                      cwd=workspace, env=self.host_env())
                downs.append({"env": name, "exit": proc.returncode,
                              "tail": (proc.stdout + proc.stderr)[-300:]})
            except subprocess.TimeoutExpired:
                downs.append({"env": name, "exit": "timeout"})
        report["down"] = downs
        before = self.before
        problems: list[str] = []
        if before is not None:
            report["swept"] = sweep(self.podman, self.prefix, before, self.log)
            after = capture(self.podman)
            left = owned(after, self.prefix)
            report["left"] = left
            if any(left.values()):
                problems.append(f"still there after teardown: {left}")
            d = diff(before, after)
            report["diff"] = d.lines()
            if d.damaged:
                report["restored"] = restore_tags(self.podman, d, after)
                problems += [ln for ln in d.lines() if ln.startswith(("MISSING", "MOVED"))]
            (self.out / "runtime-after.json").write_text(json.dumps(after.to_json(), indent=1))
        report["seconds"] = round(time.monotonic() - t0, 1)
        self.teardown_report = report
        (self.out / "teardown.json").write_text(json.dumps(report, indent=2, default=str))
        if problems:
            raise LiveSafetyError(f"{self.case.id} ({self.prefix}): " + "; ".join(problems))
        return report


@contextmanager
def live_run(case: Case, ws: Workspace, tool_env: ToolEnv, out: Path, *,
             log: Callable[[str], None] = lambda s: print(s, flush=True),
             podman: Podman | None = None, prefix: str | None = None,
             setup_runner: Callable[..., subprocess.CompletedProcess] | None = None,
             setup: bool = True) -> Iterator[LiveRun]:
    """Snapshot, broker, setup; yield; teardown always (KeyboardInterrupt and harness errors
    included). A teardown safety error wins over the body's exception."""
    run = LiveRun(case, ws, tool_env, out, log=log, podman=podman or Podman(),
                  prefix=prefix or new_prefix(), setup_runner=setup_runner)
    out.mkdir(parents=True, exist_ok=True)
    run.snapshot_before()
    try:
        run.start_broker()
        if setup:
            seconds = run.setup("up")
            log(f"live {case.id}: {run.env_name} up in {seconds}s")
        yield run
    finally:
        run.teardown()
        log(f"live {case.id}: {run.env_name} torn down in "
            f"{run.teardown_report.get('seconds')}s")


def broker_signals(log: Path) -> dict[str, Any]:
    """How the agent used the machine, from the broker's log."""
    recs = records_from(log)
    mockyard: dict[str, int] = {}
    for r in recs:
        if r.get("tool") == "mockyard" and r.get("allowed"):
            words = [a for a in r.get("argv", []) if not a.startswith("-")]
            if words:
                mockyard[words[0]] = mockyard.get(words[0], 0) + 1
    return {
        "broker_calls": len(recs),
        "refused_calls": sum(1 for r in recs if not r.get("allowed")),
        "podman_builds": sum(1 for r in recs if r.get("tool") == "podman" and r.get("allowed")
                             and "build" in r.get("argv", [])[:2]),
        **{f"broker_mockyard_{k}": v for k, v in sorted(mockyard.items())},
    }


__all__ = ["LiveRun", "LiveSpec", "LiveSafetyError", "LivePreflightError", "Podman",
           "RuntimeState", "StateDiff", "capture", "diff", "live_run", "preflight", "sweep",
           "broker_signals", "new_prefix", "owned", "foreign_environments"]
