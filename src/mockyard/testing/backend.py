"""Where the emulators run for a test session: the backend protocol and its implementations.

A backend starts (or finds) the stack and hands the facades an :class:`Endpoints`: URLs as
seen from the test process, the state directory on this machine, and backend-specific handles.
The facades only ever use :class:`Endpoints`, so a cluster backend (port-forwards to the hub
pod, per-cluster kubeconfigs) plugs in without changing them.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from mockyard.core import timing
from mockyard.core.portforward import PortForward, PortForwardError
from mockyard_emulators.core.http import trust_env


class BackendError(RuntimeError):
    """The stack could not be started or reached; the message says what to look at."""


@dataclass
class Endpoints:
    """Everything the facades need. ``components`` maps a component name to its base URL."""

    control: str
    components: dict[str, str]
    state_dir: Path | None = None
    workspace: Path | None = None
    clusters: dict[str, Any] = field(default_factory=dict)
    """Cluster backend: name -> handle (kubeconfig path, contexts); empty locally."""
    info: dict[str, Any] = field(default_factory=dict)
    environment: Any = None
    """Cluster backend: the ``mockyard.cluster.Environment`` (``yard.credentials``)."""
    close: Callable[[], None] | None = None
    """Called on session end (port-forwards, temp files); the backend's ``stop`` calls it."""

    @property
    def admin(self) -> str:
        return self.control.rstrip("/") + "/__admin"

    def component(self, name: str) -> str:
        try:
            return self.components[name]
        except KeyError:
            running = ", ".join(sorted(self.components)) or "none"
            raise BackendError(
                f"component {name!r} is not running (running: {running}); for ghes the config "
                "directory needs a ghes.yaml (--mockyard-config)"
            ) from None


class Backend(Protocol):
    """``start`` returns the endpoints once every component is healthy; ``stop`` undoes it.

    A cluster backend implements the same two methods: ``start`` brings up (or attaches to) the
    environment, opens port-forwards to the hub pod's control/ghes/mocks ports and returns them
    as ``Endpoints.control``/``components``, the host-side ``state/`` mount (or a local sync
    target) as ``state_dir``, and per-cluster handles in ``clusters``; ``stop`` closes the
    forwards (and tears down only what it created).
    """

    name: str

    def start(self) -> Endpoints: ...

    def stop(self) -> None: ...


def wait_healthy(control: str, timeout: float, *, alive: Callable[[], str | None] | None = None,
                 interval: float = 0.05) -> dict[str, Any]:
    """Poll ``GET /__admin/healthz`` until ``ok``; ``alive()`` returns an error to stop early."""
    deadline = time.monotonic() + timeout
    last: Any = None
    with httpx.Client(timeout=5.0, trust_env=trust_env(control)) as http:
        while True:
            if alive is not None and (problem := alive()):
                raise BackendError(problem)
            try:
                resp = http.get(control.rstrip("/") + "/__admin/healthz")
                last = resp.json()
                if resp.status_code == 200 and last.get("ok"):
                    return dict(last)
            except (httpx.HTTPError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if time.monotonic() > deadline:
                raise BackendError(f"mockyard at {control} not healthy after {timeout:g}s; "
                                   f"last health: {json.dumps(last, default=str)[:2000]}")
            time.sleep(interval)


def endpoints_from_control(control: str, *, timeout: float = 10.0) -> Endpoints:
    """Ask a running control for its components and state directory (attach mode)."""
    try:
        info = httpx.get(control.rstrip("/") + "/__admin/info", timeout=timeout,
                         trust_env=trust_env(control)).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BackendError(f"cannot reach mockyard control at {control}: {exc}; start it with "
                           "`mockyard serve all ...` or check the URL") from None
    components = {c["name"]: c["url"] for c in info.get("components", []) if c.get("url")}
    state = Path(info["state_dir"]) if info.get("state_dir") else None
    if state is not None and not state.is_dir():
        state = None  # not on this machine (e.g. inside a pod without a mount)
    return Endpoints(control=control.rstrip("/"), components=components, state_dir=state,
                     info=info)


class LocalBackend:
    """``mockyard serve all`` in a subprocess, in a workspace laid out like the cluster one::

        <workspace>/share/config     copy of --mockyard-config (what the pod mounts)
        <workspace>/share/state      projected state (what the pod's control writes)
        <workspace>/data             pod-local: journal, GHES bare repositories
        <workspace>/serve.log        the subprocess's structured log
        <workspace>/endpoints.json   actual ports (free ports are picked at start)
        <workspace>/.mockyard-local-backend   marker: this backend made the folder

    The mocks directory is used in place (it hot-reloads). Only these entries are removed at
    start and, unless ``keep``, at stop (then the folder too, when it is empty). A folder with
    other content and no marker is refused: ``--mockyard-workspace .`` must not delete a
    project. ``default`` (the plugin's ``.mockyard/pytest``) is reused without a marker, as
    kept by a Mockyard from before the marker.
    """

    name = "local"
    MARKER = ".mockyard-local-backend"
    OWNED = ("share", "data", "serve.log", "endpoints.json")

    def __init__(self, workspace: Path, *, config: Path | None = None,
                 mocks: Path | None = None, keep: bool = False, timeout: float = 60.0,
                 python: str = sys.executable, extra_args: tuple[str, ...] = (),
                 default: bool = False) -> None:
        self.workspace = workspace.resolve()
        self.default = default
        self.claimed = False  # the workspace is ours: stop() may remove what start() wrote
        self.config = config.resolve() if config else None
        self.mocks = mocks.resolve() if mocks else None
        self.keep = keep
        self.timeout = timeout
        self.python = python
        self.extra_args = extra_args
        self.proc: subprocess.Popen[bytes] | None = None
        self.endpoints: Endpoints | None = None

    @property
    def log_path(self) -> Path:
        return self.workspace / "serve.log"

    def log_tail(self, lines: int = 30) -> str:
        try:
            return "\n".join(self.log_path.read_text(errors="replace").splitlines()[-lines:])
        except OSError:
            return "(no log)"

    def _claim(self) -> None:
        """Refuse an existing non-empty folder this backend did not make; mark it ours."""
        ws = self.workspace
        if ws.exists() and not ws.is_dir():
            raise BackendError(f"local backend workspace {ws} is not a folder")
        if ws.is_dir() and not self.default and not (ws / self.MARKER).exists():
            entries = sorted(p.name for p in ws.iterdir())
            if entries:
                old = set(entries) <= set(self.OWNED)
                raise BackendError(
                    f"local backend workspace {ws} is an existing folder Mockyard did not create "
                    f"({', '.join(entries[:5])}{', ...' if len(entries) > 5 else ''}); the "
                    "backend removes share/ and data/ in its workspace, so it only uses a new "
                    "or empty folder. "
                    + (f"It looks like a workspace kept by an earlier run: remove {ws}, or "
                       if old else "")
                    + "pass a new folder to --mockyard-workspace (MOCKYARD_WORKSPACE); the "
                    "cluster backend's workspace is another thing (--mockyard-backend cluster)")
        ws.mkdir(parents=True, exist_ok=True)
        (ws / self.MARKER).write_text("made by the mockyard pytest local backend; removed with "
                                      "the workspace\n")
        self.claimed = True

    def _prepare(self) -> tuple[Path, Path, Path]:
        share = self.workspace / "share"
        for stale in (share, self.workspace / "data"):
            if stale.exists():
                shutil.rmtree(stale)
        config = share / "config"
        if self.config is not None:
            if not self.config.is_dir():
                raise BackendError(f"--mockyard-config {self.config} is not a directory")
            shutil.copytree(self.config, config, symlinks=True)
        else:
            config.mkdir(parents=True)
        return config, share / "state", self.workspace / "data"

    def start(self) -> Endpoints:
        if self.mocks is not None and not self.mocks.is_dir():
            raise BackendError(f"--mockyard-mocks {self.mocks} is not a directory")
        self._claim()
        with timing.span("prepare workspace"):
            config, state, data = self._prepare()
        endpoints_file = self.workspace / "endpoints.json"
        endpoints_file.unlink(missing_ok=True)
        cmd = [self.python, "-m", "mockyard.serve", "all", "--config", str(config),
               "--state", str(state), "--data", str(data), "--port-base", "0",
               "--endpoints-file", str(endpoints_file), *self.extra_args]
        if self.mocks is not None:
            cmd += ["--mocks", str(self.mocks)]
        log = open(self.log_path, "wb")  # noqa: SIM115 - handed to the child
        try:
            self.proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, start_new_session=True,
                                         cwd=self.workspace)
        finally:
            log.close()
        deadline = time.monotonic() + self.timeout

        def alive() -> str | None:
            assert self.proc is not None
            if self.proc.poll() is not None:
                return (f"`mockyard serve all` exited with {self.proc.returncode}; log "
                        f"{self.log_path}:\n{self.log_tail()}")
            return None

        with timing.span("serve process start"):  # until it wrote its endpoints file
            while not endpoints_file.exists():
                if problem := alive():
                    raise BackendError(problem)
                if time.monotonic() > deadline:
                    self.stop()
                    raise BackendError(f"`mockyard serve all` did not start in "
                                       f"{self.timeout:g}s; log {self.log_path}:\n"
                                       f"{self.log_tail()}")
                time.sleep(0.02)
        raw = json.loads(endpoints_file.read_text())
        try:
            with timing.span("control healthy"):
                wait_healthy(raw["control"], max(deadline - time.monotonic(), 1.0), alive=alive)
        except BackendError:
            self.stop()
            raise
        self.endpoints = Endpoints(control=raw["control"], components=dict(raw["components"]),
                                   state_dir=state, workspace=self.workspace, info=raw)
        return self.endpoints

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(5)
        if not self.keep and self.claimed:  # only what start() wrote, never the folder's rest
            for name in self.OWNED:
                path = self.workspace / name
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)
            (self.workspace / self.MARKER).unlink(missing_ok=True)
            try:
                self.workspace.rmdir()
            except OSError:  # not empty: something else lives there
                pass
            self.claimed = False


class AttachBackend:
    """Use a stack someone else started (``mockyard serve all`` in another terminal, or later a
    cluster's port-forwarded control). Nothing is started or stopped."""

    name = "attach"

    def __init__(self, control: str, *, timeout: float = 30.0) -> None:
        self.control = control.rstrip("/")
        self.timeout = timeout

    def start(self) -> Endpoints:
        wait_healthy(self.control, self.timeout)
        return endpoints_from_control(self.control)

    def stop(self) -> None:
        pass


CI_VARIABLES = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "JENKINS_URL", "BUILDKITE", "TF_BUILD")


def in_ci(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return any(env.get(k, "").lower() not in ("", "0", "false", "no") for k in CI_VARIABLES)


def check_takeovers(takeovers: list[Any], *, offline: bool = False,
                    environ: dict[str, str] | None = None) -> list[Any]:
    """A session refuses a stale `mockyard dev` takeover (calls to that application fail),
    and in CI or offline any takeover (the environment then depends on a laptop process).
    Locally an active takeover is allowed with a warning: tests reach the laptop process."""
    stale = [tk for tk in takeovers if tk.live.state not in ("active", "connecting")]
    if stale:
        raise BackendError("; ".join(tk.line for tk in stale))
    if takeovers and (offline or in_ci(environ)):
        where = "offline" if offline else "in CI"
        raise BackendError(
            f"refusing to run {where} while a workload is taken over by mockyard dev (the "
            f"environment depends on a laptop process): "
            + "; ".join(tk.line for tk in takeovers))
    for tk in takeovers:
        print(f"[mockyard] note: {tk.line}", file=sys.stderr)
    return takeovers


def check_app_service(kubectl: Any, spec: Any) -> None:
    """Fail at once when the `app:` Service exists without `app.port` (a port-forward to it
    would fail only after the health wait: `does not have a service port`)."""
    svc = kubectl.get_optional("service", spec.service, namespace=spec.namespace)
    if svc is None:
        return  # still being created: the health wait reports it
    ports = [p.get("port") for p in (svc.get("spec") or {}).get("ports") or []]
    if spec.port not in ports:
        raise BackendError(
            f"app.port {spec.port}: Service {spec.namespace}/{spec.service} has no port "
            f"{spec.port} (its ports: {', '.join(map(str, ports)) or 'none'}); set `app.port` "
            "in the topology to one of them")


def reset_hook_info(topology: Any) -> dict[str, Any] | None:
    """The topology's `reset_hook` as ``Endpoints.info["reset_hook"]``: ``YardSession`` runs
    it on every reset (testing/reset_hook.py), with or without pytest."""
    hook = getattr(topology, "reset_hook", None)
    if hook is None:
        return None
    return {"path": str(hook.path), "function": hook.function, "timeout": hook.timeout}


def forwarded_ports(containers: list[dict[str, Any]]) -> list[int]:
    """The emulator Pod ports forwarded to this machine: each container's ``http`` port only.
    Extra ports (Spinnaker's ``x509``, 8085) are for workloads in the hub; nothing listens on
    8085 unless ``auth.yaml`` enables x509, and one connection to a forwarded port nothing
    listens on makes ``kubectl port-forward`` exit ("lost connection to pod"), taking control,
    GHES, mocks and Gate down with it until the watchdog restarts it."""
    return sorted(p["containerPort"] for c in containers for p in c.get("ports", [])
                  if p.get("name", "http") == "http")


def _start_forward(forward: PortForward) -> None:
    try:
        forward.start()
    except PortForwardError as exc:
        raise BackendError(str(exc)) from None


class ClusterBackend:
    """The hub's emulator Pod in a Kind environment (``mockyard up``).

    ``start``: if the environment is up, attach to it; otherwise bring it up (unless ``up`` is
    false: then fail with how to start it). Opens a supervised port-forward to the emulator
    Deployment (control and every component), maps the in-pod ``127.0.0.1`` URLs control
    reports to the forwards, and returns the host side of ``share/state`` and a handle per
    cluster. ``stop`` closes the forward and deletes the environment only if it created it
    (and not ``keep``).
    """

    name = "cluster"

    def __init__(self, topology: Path | None = None, *, workspace: Path | None = None,
                 env_name: str | None = None, up: bool = True, keep: bool = False,
                 timeout: float = 120.0, environment: Any = None, offline: bool = False,
                 bundle: Path | None = None) -> None:
        self.topology = topology
        self.workspace = workspace
        self.env_name = env_name
        self.up = up
        self.keep = keep
        self.timeout = timeout
        self.env = environment
        self.offline = offline or bundle is not None
        self.bundle = bundle
        self.created = False
        self.forward: PortForward | None = None
        self.jenkins_forward: PortForward | None = None
        self.app_forward: PortForward | None = None

    def _environment(self) -> Any:
        if self.env is None:
            if self.topology is None:
                raise BackendError("the cluster backend needs --mockyard-topology <file>")
            from mockyard.cluster import Environment

            self.env = Environment.load(self.topology, workspace=self.workspace,
                                        name=self.env_name, offline=self.offline or None,
                                        bundle=self.bundle)
        return self.env

    def start(self) -> Endpoints:
        from mockyard.cluster.emulators import DEPLOYMENT, NAMESPACE
        from mockyard.core.errors import MockyardError

        try:
            env = self._environment()
            if not env.emulators_enabled:
                raise BackendError(f"topology {env.topology.source} runs no emulators; add "
                                   "`emulators: {enabled: true}` (docs/topology.md)")
            with timing.span("environment status"):
                st = env.status(probes=False)
            if st.exists and any(c.paused for c in st.clusters):  # left paused (a killed run)
                from mockyard.cluster import pause

                with timing.span("resume paused clusters"):
                    for c in st.clusters:
                        if c.paused:
                            pause.resume(env.engine, env.cluster(c.key))
            if not st.exists:
                if not self.up:
                    raise BackendError(
                        f"environment {env.name!r} is not up and --mockyard-no-up was given; "
                        f"run `mockyard up -f {env.topology.source}`")
                self.created = True  # also when `up` fails half-way: stop() cleans up
                env.up()
            elif not all(c.infra_healthy or c.paused for c in st.clusters):
                raise BackendError(f"environment {env.name!r} is not healthy: "
                                   f"{'; '.join(st.problems())}; {st.hint or ''}")
            elif not st.complete:  # the last `up` failed late: this `up` finishes it
                if not self.up:
                    raise BackendError(f"environment {env.name!r}: {'; '.join(st.problems())}; "
                                       f"run `mockyard up -f {env.topology.source}` again")
                env.up()
            with timing.span("config pushed"):
                unpushed = env.unpushed_config()
            if unpushed:
                more = f" and {len(unpushed) - 3} more" if len(unpushed) > 3 else ""
                raise BackendError(
                    f"environment {env.name!r} does not run your current config: "
                    f"{', '.join(unpushed[:3])}{more} changed since it was last applied; run "
                    f"`mockyard config push -f {env.topology.source}`")
            with timing.span("dev takeovers"):
                takeovers = check_takeovers(env.dev_takeovers(), offline=self.offline)
            with timing.span("emulator deployment"):
                deploy = env.hub.kubectl.get_json("deployment", DEPLOYMENT, namespace=NAMESPACE)
        except MockyardError as exc:
            raise BackendError(f"{exc.message}" + (f" ({exc.hint})" if exc.hint else "")) from None
        containers = deploy["spec"]["template"]["spec"]["containers"]
        ports = forwarded_ports(containers)
        self.forward = PortForward(env.hub.kubeconfig, NAMESPACE, f"deployment/{DEPLOYMENT}",
                                   ports)
        with timing.span("port-forward emulators", ports=len(ports)):
            _start_forward(self.forward)
        control = self.forward.url(min(ports))
        try:
            with timing.span("control healthy"):
                wait_healthy(control, self.timeout)
                ep = endpoints_from_control(control)
        except BackendError:
            self.stop()
            raise
        for name, url in list(ep.components.items()):
            port = httpx.URL(url).port
            if port in self.forward.local:
                ep.components[name] = self.forward.url(port)
        ep.state_dir = env.layout.share_state
        ep.workspace = env.workspace
        ep.clusters = dict(env.clusters)
        ep.environment = env
        egress = env.topology.egress
        ep.info = {**ep.info, "environment": env.name, "created": self.created,
                   "dev_takeovers": [tk.to_dict() for tk in takeovers],
                   "egress": {"mode": egress.mode, "fail_tests": egress.fail_tests,
                              "allow": list(egress.allow)},
                   "topology": str(env.topology.source), "forwards": dict(self.forward.local),
                   "variables": env.emulator_variables(),
                   "rollouts": {"time_scale": env.topology.rollouts.time_scale}}
        if env.emulators_enabled:
            from mockyard.cluster.env_ca import ca_file

            ep.info["cluster_ca"] = str(ca_file(env.layout.share, env.topology.tls.ca))
        if hook := reset_hook_info(env.topology):
            ep.info["reset_hook"] = hook
        try:
            if env.jenkins_enabled:
                with timing.span("port-forward jenkins"):
                    self._forward_jenkins(env, ep)
            if env.topology.app is not None:
                with timing.span("port-forward app"):
                    self._forward_app(env, ep)
        except BackendError:
            self.stop()
            raise
        ep.close = self._close_forwards
        return ep

    def _forward_jenkins(self, env: Any, ep: Endpoints) -> None:
        """A second supervised forward, to Jenkins (docs/jenkins.md); waits until it answers."""
        from mockyard.jenkins.manifests import DEPLOYMENT, NAMESPACE, PORT

        self.jenkins_forward = PortForward(env.hub.kubeconfig, NAMESPACE,
                                           f"deployment/{DEPLOYMENT}", [PORT],
                                           health_path="/login", any_response=True)
        with timing.span("forward"):
            _start_forward(self.jenkins_forward)
        from mockyard.cluster.components.jenkins import auth as jenkins_auth
        from mockyard.jenkins.manifests import ADMIN_USER

        url = self.jenkins_forward.url(PORT)
        creds = jenkins_auth(env)  # Mockyard's admin user: used once security is on
        basic = (ADMIN_USER, creds["admin_token"])
        deadline = time.monotonic() + max(self.timeout, 300.0)
        last = ""
        while True:
            try:
                resp = httpx.get(url + "/api/json", params={"tree": "mode"}, timeout=5.0,
                                 trust_env=trust_env(url), auth=basic)
                if resp.status_code == 200:
                    break
                last = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            if time.monotonic() > deadline:
                raise BackendError(f"Jenkins at {url} (port-forward) not ready: {last}")
            time.sleep(1.0)
        ep.components["jenkins"] = url
        ep.info["jenkins"] = {"url": url, "in_cluster_url": env.jenkins_plan(image=False).url,
                              "namespace": NAMESPACE,
                              "auth": {"user": ADMIN_USER, "token": creds["admin_token"]},
                              "users": creds["users"]}

    def _forward_app(self, env: Any, ep: Endpoints) -> None:
        """A supervised forward to the application under test (topology ``app:``), waited
        for until its health path answers; ``Endpoints.info["app"]`` (``yard.app``)."""
        spec = env.topology.app
        check_app_service(env.hub.kubectl, spec)
        self.app_forward = PortForward(env.hub.kubeconfig, spec.namespace,
                                       f"service/{spec.service}", [spec.port],
                                       health_path=spec.health or "/",
                                       any_response=spec.health is None, same_ports=False)
        with timing.span("forward"):
            _start_forward(self.app_forward)
        url = self.app_forward.url(spec.port)
        deadline = time.monotonic() + max(self.timeout, 120.0)
        last = ""
        while True:
            try:
                resp = httpx.get(url + (spec.health or "/"), timeout=5.0,
                                 trust_env=trust_env(url))
                if spec.health is None or resp.status_code < 500:
                    break
                last = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            if time.monotonic() > deadline:
                raise BackendError(f"app {spec.name} at {url} (port-forward to "
                                   f"{spec.namespace}/{spec.service}) not ready: {last}")
            time.sleep(1.0)
        ep.info["app"] = {
            "name": spec.name, "url": url, "health": spec.health, "reset": spec.reset,
            "reset_quiet": spec.reset_quiet, "namespace": spec.namespace,
            "service": spec.service, "port": spec.port,
            "in_cluster_url": f"http://{spec.service}.{spec.namespace}.svc.cluster.local:"
                              f"{spec.port}",
        }

    def _close_forwards(self) -> None:
        for fwd in (self.forward, self.jenkins_forward, self.app_forward):
            if fwd is not None:
                fwd.stop()

    def stop(self) -> None:
        if self.jenkins_forward is not None:
            self.jenkins_forward.stop()
            self.jenkins_forward = None
        if self.app_forward is not None:
            self.app_forward.stop()
            self.app_forward = None
        if self.forward is not None:
            self.forward.stop()
            self.forward = None
        if self.created and not self.keep and self.env is not None:
            self.env.down(purge=True)
            self.created = False
