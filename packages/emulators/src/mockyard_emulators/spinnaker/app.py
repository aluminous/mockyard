"""The Spinnaker emulator: configuration, state, executor, Echo, Gate API, admin API.

``SpinnakerEmulator(sink, config_dir=...)`` is an ASGI app: Gate at ``/`` and the emulator's
admin API at ``/__spinnaker``. ``mockyard serve spinnaker`` runs it as a component
(``SpinnakerComponent``); ``mockyard spinnaker serve`` standalone.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from starlette.types import Receive, Scope, Send

from mockyard_emulators.core import EventSink, entity_path
from mockyard_emulators.core.config import ConfigRegistry
from mockyard_emulators.core.service import ServiceLayer
from mockyard_emulators.spinnaker.artifacts import ArtifactFetcher
from mockyard_emulators.spinnaker.clock import RealClock, VirtualClock
from mockyard_emulators.spinnaker.config import KubeAccount, SpinnakerConfig
from mockyard_emulators.spinnaker.deployer import (
    Deployer,
    DeployError,
    KubectlDeployer,
    RecordingDeployer,
)
from mockyard_emulators.spinnaker.echo import EchoPublisher
from mockyard_emulators.spinnaker.executor import Executor
from mockyard_emulators.spinnaker.expressions import Expressions
from mockyard_emulators.spinnaker.manifests import Prepared
from mockyard_emulators.spinnaker.model import Execution, Stage, now_ms
from mockyard_emulators.spinnaker.plugins import load_plugins
from mockyard_emulators.spinnaker.stages import StageRegistry, StageRun, builtin_registry
from mockyard_emulators.spinnaker.store import AppliedRecord, SpinnakerStore

if TYPE_CHECKING:
    from mockyard_emulators.spinnaker.gate import TriggerRoute

log = logging.getLogger(__name__)
ADMIN_PREFIX = "/__spinnaker"


class Services:
    """What stage types use: accounts, deployer, artifacts, HTTP, the applied ledger."""

    def __init__(self, emulator: SpinnakerEmulator) -> None:
        self.emulator = emulator

    @property
    def accounts(self) -> Any:
        return self.emulator.config.accounts

    @property
    def deployer(self) -> Deployer:
        return self.emulator.deployer

    @property
    def artifacts(self) -> ArtifactFetcher:
        return ArtifactFetcher(self.emulator.config.accounts, self.http_client(),
                               self.emulator.ghes_url(), self.emulator.host_aliases)

    def http_client(self) -> httpx.AsyncClient:
        return self.emulator.http()

    def default_namespace(self, account: KubeAccount) -> str:
        return "default"

    def record_applied(self, execution: Execution, stage: Stage, account: str, item: Prepared,
                       *, created_namespace: bool) -> None:
        manifest = item.manifest
        kind = str(manifest.get("kind"))
        rec = AppliedRecord(account=account, namespace=item.namespace, kind=kind,
                            name=item.name, api_version=str(manifest.get("apiVersion")),
                            execution_id=execution.id, stage=stage.name, applied_at=now_ms(),
                            created_namespace=created_namespace)
        self.emulator.store.record_applied(rec, manifest)

    @property
    def git_repos(self) -> Any:
        emu = self.emulator
        cache = getattr(emu, "_git_repos", None)
        if cache is None or cache.configured != emu.config.git_cache:  # bake.git_cache reloads
            from mockyard_emulators.spinnaker.artifacts import GitRepoCache

            cache = emu._git_repos = GitRepoCache(emu.config.git_cache)
        cache.rewrite = self.artifacts.url
        return cache

    @property
    def kustomize(self) -> Any:
        """The kustomize runner (``SpinnakerEmulator.kustomize`` overrides it, e.g. tests)."""
        emu = self.emulator
        made = getattr(emu, "_kustomize_from", False)
        if getattr(emu, "kustomize", None) is None or (
                made is not False and made != emu.config.kustomize):  # bake.kustomize reloads
            from mockyard_emulators.spinnaker.stages.bake import BinaryKustomize

            emu.kustomize = BinaryKustomize(emu.config.kustomize)
            emu._kustomize_from = emu.config.kustomize
        return emu.kustomize

    def journal(self, kind: str, execution: Execution, stage: Stage,
                data: Mapping[str, Any]) -> None:
        """A journal entry about what a stage asked a backing service (Rosco requests)."""
        self.emulator.store.sink.emit(kind, {"execution": execution.id, "stage": stage.name,
                                             **dict(data)}, correlation=execution.id)

    def record_patched(self, execution: Execution, stage: Stage, account: str,
                       live: Mapping[str, Any]) -> None:
        """A patched object stays in the ledger (with its new state) when the emulator
        created it; objects it did not create are not adopted (reset deletes only what the
        emulator applied)."""
        meta = live.get("metadata") or {}
        key = (account, str(meta.get("namespace") or "") or "_cluster", str(live.get("kind")),
               str(meta.get("name")))
        old = self.emulator.store.applied.get(key)
        if old is None:
            return
        self.emulator.store.record_applied(old, dict(live))

    def forget_applied(self, account: str, kind: str, namespace: str, name: str) -> None:
        """A deleted object leaves the ledger."""
        key = (account, namespace or "_cluster", kind, name)
        rec = self.emulator.store.applied.get(key)
        if rec is not None:
            self.emulator.store.forget_applied(rec)

    async def wait_stable(self, run: StageRun, prepared: list[Prepared]) -> list[str]:
        """Recorded: Services, Rollouts (no controller) and VirtualServices were stable at
        once. For Deployments the emulator waits for the rollout when the deployer can read
        status (assumed rule: observedGeneration and available replicas), polling every
        ``timing.stable_poll``; the wait ends with the task's timeout (30 minutes, or the
        stage's ``stageTimeoutMs``: the executor interrupts it, WaitForManifestStableTask)."""
        deployer = self.deployer
        if isinstance(deployer, RecordingDeployer):
            return []
        account_name = str(run.context.get("account") or "")
        account = self.accounts.kube(account_name)
        if account is None:
            return []
        for item in prepared:
            if item.manifest.get("kind") not in ("Deployment", "StatefulSet", "DaemonSet"):
                continue
            while True:
                try:
                    with run.timing.io():
                        live = await deployer.get(account, str(item.manifest["kind"]),
                                              str(item.manifest.get("apiVersion")), item.name,
                                              item.namespace)
                except DeployError:
                    live = None
                if live is None or _workload_stable(live):
                    break
                await run.sleep(run.timing.stable_poll)
        return []


def _workload_stable(live: Mapping[str, Any]) -> bool:
    meta = live.get("metadata") or {}
    status = live.get("status") or {}
    spec = live.get("spec") or {}
    if status.get("observedGeneration", 0) < meta.get("generation", 0):
        return False
    replicas = spec.get("replicas", 1)
    if live.get("kind") == "DaemonSet":
        return status.get("numberAvailable", 0) >= status.get("desiredNumberScheduled", 0)
    return status.get("availableReplicas", 0) >= replicas and \
        status.get("updatedReplicas", 0) >= replicas


GHES_URL_ENV = "MOCKYARD_GHES_URL"
GHES_DEFAULT_URL = "http://127.0.0.1:7301"
"""Where ``mockyard serve all`` puts the GHES emulator."""


class SpinnakerEmulator:
    def __init__(self, sink: EventSink, *, config_dir: str | Path | None = None,
                 config: SpinnakerConfig | None = None, deployer: Deployer | None = None,
                 http_transport: httpx.AsyncBaseTransport | None = None,
                 scale: float | None = None, clock: Any = None,
                 io_timeout: float | None = None) -> None:
        self.sink = sink
        self.host_aliases: dict[str, str] = {}
        """``PUT /__spinnaker/hosts`` (the test facade: the host-side GHES URL -> ``ghes``,
        or where ``ghes`` is); environment wiring, so a reset keeps it."""
        self.config_dir = Path(config_dir) if config_dir is not None else None
        self.config = config or SpinnakerConfig.load(self.config_dir)
        self._scale_override = scale
        self._clock_override = clock
        self._io_override = io_timeout
        if io_timeout is not None:
            self.config.timing.io_timeout = io_timeout
        if scale is not None:
            self.config.timing.scale = scale
        if clock is not None:
            self.config.timing.clock = clock
        self._explicit_deployer = deployer
        self._deployer_key = self._deployer_choice(self.config)
        self.deployer: Deployer = deployer or self._make_deployer(self.config)
        self.http_transport = http_transport
        self.store = SpinnakerStore(sink)
        self.expressions = Expressions(pipeline_lookup=self._pipeline_id)
        self.registry: StageRegistry = builtin_registry()
        self.plugins: list[dict[str, Any]] = []
        self.services = Services(self)
        self.echo = EchoPublisher(self.config.echo, self.config.timing, sink, self.store,
                                  self.http)
        self.executor = Executor(self.store, self.registry, self.config.timing,
                                 self.expressions, self.services, self.echo)
        self._client: httpx.AsyncClient | None = None
        self.background: set[asyncio.Task[Any]] = set()
        """Gate's background work (application tasks finishing): a reset cancels it."""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = False
        self._start_lock: asyncio.Lock | None = None
        """Concurrent first requests start the emulator once (as the GHES emulator does)."""
        self.config_registry: ConfigRegistry | None = None
        if self.config_dir is not None and config is None:
            self.config_registry = ConfigRegistry(self.config_dir, sink, "spinnaker")
            self.config_registry.register("spinnaker", "spinnaker/", self._load_section)
        self._config_error: str | None = None
        self._load_plugins()
        from mockyard_emulators.spinnaker.gate import build_gate

        self.app_inner = build_gate(self)
        from mockyard_emulators.spinnaker.faults import GateErrors

        self.layer = ServiceLayer("spinnaker", ADMIN_PREFIX, errors=GateErrors(), sink=sink)
        """Faults and the call journal (``/__spinnaker/faults``, ``/calls``; docs/runtime.md)."""

    # ---------------------------------------------------------------- plumbing

    @property
    def timing(self) -> Any:
        return self.config.timing

    def http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            t = self.config.timing
            self._client = httpx.AsyncClient(
                transport=self.http_transport,
                timeout=httpx.Timeout(t.read_timeout() + 1.0,
                                      connect=max(t.s(t.webhook_connect_timeout),
                                                  t.read_timeout()) + 1.0),
                follow_redirects=False, trust_env=False)
        return self._client

    @staticmethod
    def _deployer_choice(config: SpinnakerConfig) -> tuple[str, float | None]:
        """The deployer kind and its settings (a reload keeps a deployer whose key is
        unchanged, with what it recorded)."""
        accounts = config.accounts
        choice = accounts.deployer
        if choice is None:
            choice = "kubectl" if any(a.kubeconfig for a in accounts.kubernetes) else "recording"
        if choice == "kubectl":
            return choice, config.timing.kubectl_timeout
        return "recording", None

    def _make_deployer(self, config: SpinnakerConfig) -> Deployer:
        choice, timeout = self._deployer_choice(config)
        if choice == "kubectl":
            return KubectlDeployer(timeout=timeout or config.timing.kubectl_timeout)
        return RecordingDeployer()

    def _load_plugins(self) -> None:
        registry = builtin_registry()
        self.plugins = load_plugins(self.config.plugin_dir, registry)
        self.registry = registry
        if hasattr(self, "executor"):
            self.executor.registry = registry

    def _pipeline_id(self, application: str, name: str) -> str | None:
        cfg = self.store.find_pipeline(application, name, by_id=False)
        return str(cfg["id"]) if cfg else None

    def track(self, task: asyncio.Task[Any]) -> None:
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def _cancel_background(self) -> None:
        tasks = list(self.background)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def now(self) -> float:
        """Emulated seconds (the timing's clock)."""
        return self.config.timing.now()

    def ghes_url(self) -> str | None:
        """Where this environment's GHES emulator answers, seen from the emulator (the target
        of ``hosts: {<host>: ghes}``): ``PUT /__spinnaker/hosts {"ghes": url}``, else
        ``$MOCKYARD_GHES_URL``, else, with a ``ghes.yaml`` next to ``spinnaker/``, its default
        port on this machine (``serve all``, the hub's emulator Pod)."""
        import os

        url = self.host_aliases.get("ghes") or os.environ.get(GHES_URL_ENV)
        if url:
            return url.rstrip("/")
        if self.config_dir is not None and (self.config_dir / "ghes.yaml").is_file():
            return GHES_DEFAULT_URL
        return None

    async def create_execution(self, cfg: Mapping[str, Any], body: Mapping[str, Any],
                               route: TriggerRoute, *, trigger: dict[str, Any] | None = None,
                               identity: Any = None) -> Execution:
        """Plan (templated), check, build and start an execution, as ``route`` does it
        (``gate.TriggerRoute``; a ``pipeline`` stage passes the complete ``trigger``); ``identity``:
        the caller with auth on (``auth.Identity``)."""
        from mockyard_emulators.spinnaker.gate import create_execution

        return await create_execution(self, cfg, body, route, trigger=trigger,
                                      identity=identity)

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._started:
            return
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if not self._started:
                await self._start()

    async def _start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.store.bind_loop(self._loop)
        if self.config_registry is not None:
            status = await asyncio.to_thread(self.config_registry.reconcile, force=True)
            rejected = [f"{n}: {s.get('error')}" for n, s in status["sections"].items()
                        if s and s["status"] == "rejected"]
            if rejected:
                raise RuntimeError("Spinnaker config rejected: " + "; ".join(rejected))
        start_clock = getattr(self.config.timing.clock, "start", None)
        if start_clock is not None:
            start_clock()
        self.echo.start()
        self.seed()
        self._started = True

    async def stop(self) -> None:
        await self.executor.cancel_all()
        await self._cancel_background()
        await self.echo.stop()
        stop_clock = getattr(self.config.timing.clock, "stop", None)
        if stop_clock is not None:
            stop_clock()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def seed(self) -> None:
        """Restore applications, templates and pipelines from ``config/spinnaker/``."""
        seeds = self.config.seeds
        ts = str(int(time.time()) * 1000)
        for app in seeds.applications:
            attrs = {"name": app["name"], "email": app.get("email", ""), "updateTs": ts,
                     "lastModifiedBy": "anonymous",
                     "cloudProviders": app.get("cloudProviders", "kubernetes"),
                     "trafficGuards": [], "instancePort": app.get("instancePort", 80)}
            attrs.update({k: v for k, v in app.items() if k not in attrs})
            self.store.put_application(app["name"], attrs, kind="spinnaker.application.seeded")
        from mockyard_emulators.spinnaker.gate import stored_template

        for template in seeds.templates:
            self.store.put_template(stored_template(template), kind="spinnaker.template.seeded")
        counts: dict[str, int] = {}
        for raw in seeds.pipelines:
            cfg = copy.deepcopy(raw)
            app = str(cfg["application"])
            cfg.setdefault("id", f"seed-{app}-{cfg['name']}")
            cfg.setdefault("lastModifiedBy", "anonymous")
            cfg.setdefault("updateTs", ts)
            cfg["index"] = counts.get(app, 0)
            counts[app] = cfg["index"] + 1
            self.store.put_pipeline(cfg)

    async def reset(self) -> dict[str, Any]:
        """Reset protocol step 1: cancel executions, delete what was applied, re-seed."""
        await self.start()
        await self.executor.cancel_all()
        await self._cancel_background()
        await self.echo.reset()
        deleted, errors = await self.delete_applied()
        self.store.clear()
        self.seed()
        self.layer.reset()
        self.sink.emit("spinnaker.reset", {"deleted": len(deleted), "errors": errors})
        return {"deleted": deleted, "errors": errors}

    async def delete_applied(self) -> tuple[list[str], list[str]]:
        """Delete every ledger object (namespaces only if the emulator created them), then
        wait (bounded) until they are gone."""
        deleted: list[str] = []
        errors: list[str] = []
        records = list(self.store.applied_records())
        accounts = {a.name: a for a in self.config.accounts.kubernetes}
        later = [r for r in records if r.kind == "Namespace"]
        first = [r for r in records if r.kind != "Namespace"]
        for rec in first + later:
            account = accounts.get(rec.account)
            if rec.kind == "Namespace" and not rec.created_namespace:
                self.store.forget_applied(rec)
                continue
            if account is None:
                errors.append(f"{rec.account}: account no longer configured")
                self.store.forget_applied(rec)
                continue
            try:
                await self.deployer.delete(account, rec.kind, rec.api_version, rec.name,
                                           rec.namespace)
                deleted.append(f"{rec.account}/{rec.namespace}/{rec.kind}/{rec.name}")
            except DeployError as exc:
                errors.append(f"{rec.account}/{rec.kind}/{rec.name}: {exc.text.strip()}")
            self.store.forget_applied(rec)
        deadline = time.monotonic() + self.config.timing.delete_timeout
        for rec in first + later:
            account = accounts.get(rec.account)
            if account is None or (rec.kind == "Namespace" and not rec.created_namespace):
                continue
            while time.monotonic() < deadline:
                try:
                    if not await self.deployer.exists(account, rec.kind, rec.api_version,
                                                      rec.name, rec.namespace):
                        break
                except DeployError:
                    break
                await asyncio.sleep(0.2)
            else:
                errors.append(f"{rec.account}/{rec.kind}/{rec.name}: still present after "
                              f"{self.config.timing.delete_timeout:g}s")
        return deleted, errors

    def publish_baseline(self) -> dict[str, Any]:
        if self.config_registry is not None:
            self.sink.emit("spinnaker.config.baseline", {},
                           entity=self.config_registry.status_entity,
                           state=self.config_registry.status())
        self.sink.emit("spinnaker.accounts", {}, entity=entity_path("spinnaker", "accounts"),
                       state={"kubernetes": [{"name": a.name, "context": a.context,
                                              "kubeconfig": a.kubeconfig, "kinds": a.kinds}
                                             for a in self.config.accounts.kubernetes],
                              "artifacts": [{"name": a.name, "type": a.type}
                                            for a in self.config.accounts.artifacts],
                              "deployer": type(self.deployer).__name__,
                              "plugins": self.plugins})
        for name, attrs in sorted(self.store.applications.items()):
            self.store.put_application(name, attrs, kind="spinnaker.application.baseline")
        for tid in sorted(self.store.templates):
            self.store._emit_template(tid, "spinnaker.template.baseline")
        for cfg in list(self.store.pipelines.values()):
            self.store.put_pipeline(cfg)
        return {"applications": len(self.store.applications),
                "templates": len(self.store.templates),
                "pipelines": len(self.store.pipelines)}

    async def reconcile(self) -> dict[str, Any]:
        if self.config_registry is None:
            return {"component": "spinnaker", "sections": {}, "detail": "explicit config"}
        return await asyncio.to_thread(self.config_registry.reconcile)

    def _load_section(self, path: Path) -> dict[str, Any]:
        """Config loader (worker thread): reload everything under ``config/spinnaker/``, all or
        nothing: the new config, plugins and deployer are built first and swapped in together
        only when all of them loaded (a rejected reload leaves the previous state in effect).
        Echo follows a changed endpoint list with its next event."""
        new = SpinnakerConfig.load(self.config_dir)
        if self._scale_override is not None:
            new.timing.scale = self._scale_override
        if self._clock_override is not None:
            new.timing.clock = self._clock_override
        elif isinstance(self.config.timing.clock, VirtualClock):  # what runs sleeps on it
            new.timing.clock = self.config.timing.clock
        else:
            new.timing.clock = RealClock(new.timing)
        if self._io_override is not None:
            new.timing.io_timeout = self._io_override
        registry = builtin_registry()
        plugins = load_plugins(new.plugin_dir, registry)
        deployer, key = self.deployer, self._deployer_choice(new)
        if self._explicit_deployer is None and key != self._deployer_key:
            deployer = self._make_deployer(new)
        # the swap (plain assignments, nothing above can fail any more)
        self.config = new
        self.registry = self.executor.registry = registry
        self.plugins = plugins
        self.deployer, self._deployer_key = deployer, key
        self.echo.config = new.echo
        self.echo.timing = new.timing
        self.executor.timing = new.timing
        x509_listener = None
        if self._started and self._loop is not None:
            self._loop.call_soon_threadsafe(self.seed)
            x509_listener = self._sync_x509()
        return {"accounts": [a.name for a in new.accounts.kubernetes],
                "echo_endpoints": len(new.echo.endpoints),
                "templates": len(new.seeds.templates), "pipelines": len(new.seeds.pipelines),
                "plugins": self.plugins, "scale": new.timing.scale,
                **({"x509_listener": x509_listener} if x509_listener else {})}

    def _sync_x509(self) -> str | None:
        """The x509 listener follows a reloaded ``auth.yaml`` (from the loader's worker
        thread: wait for it on the emulator's loop)."""
        from mockyard_emulators.spinnaker.auth import sync_listener

        assert self._loop is not None
        try:
            on_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            on_loop = False
        if on_loop:  # a loader called on the loop itself: cannot wait here
            self.track(self._loop.create_task(sync_listener(self)))
            return "pending"
        try:
            return asyncio.run_coroutine_threadsafe(sync_listener(self), self._loop).result(30)
        except Exception as exc:  # noqa: BLE001 - reported in the section status
            return f"error: {type(exc).__name__}: {exc}"

    def health(self) -> dict[str, Any]:
        running = sum(1 for e in self.store.executions.values() if e.status == "RUNNING")
        return {"healthy": self._started, "started": self._started,
                "executions": len(self.store.executions), "running": running,
                "applications": len(self.store.applications),
                "templates": len(self.store.templates), "pipelines": len(self.store.pipelines),
                "applied": len(self.store.applied),
                "deployer": type(self.deployer).__name__,
                "echo": {"endpoints": len(self.config.echo.endpoints),
                         "pending": self.echo.pending},
                "scale": self.config.timing.scale, **self._x509_health()}

    def _x509_health(self) -> dict[str, Any]:
        from mockyard_emulators.spinnaker.auth import x509_url, x509_warnings

        warnings = x509_warnings(self)
        url = x509_url(self)
        return {**({"x509": url} if url else {}), **({"warnings": warnings} if warnings else {})}

    # ---------------------------------------------------------------------- ASGI

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self.start()
                except Exception as exc:  # noqa: BLE001
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                await send({"type": "lifespan.startup.complete"})
            message = await receive()
            with contextlib.suppress(Exception):
                await self.stop()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] == "http" and not self._started:
            await self.start()
        if scope["type"] == "http":
            await self.layer(scope, receive, send, self.app_inner)
            return
        await self.app_inner(scope, receive, send)

    @property
    def app(self) -> SpinnakerEmulator:
        return self
