"""Every delay the emulator imitates, in one object with a global scale.

Defaults are real-time values measured in the Spinnaker 1.25.4 recordings (the FIDELITY row
for each names its file). ``scale`` multiplies all of them: ``0.01`` makes a 31 s reference
run take about 0.3 s, which is what the tests use. Configure in ``config/spinnaker/
spinnaker.yaml`` under ``timing:`` (any field, plus ``scale``).
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any

from mockyard_emulators.spinnaker.clock import Clock, RealClock, VirtualClock

# Task durations of the reference run (reference/run1-final.json, deployA), seconds.
DEPLOY_TASK_SECONDS: dict[str, float] = {
    "resolveDeploySourceManifest": 0.16,
    "deployManifest": 0.40,
    "monitorDeploy": 0.0,
    "promoteOutputs": 0.13,
    "waitForManifestToStabilize": 2.99,
    "cleanupArtifacts": 0.64,
    "monitorCleanup": 0.17,
    "promoteOutputs#2": 0.17,
    "bindProducedArtifacts": 0.21,
}


@dataclass
class Timing:
    scale: float = 1.0
    # --- Gate / Front50 (gate-api/)
    save_pipeline: float = 2.5
    """POST /pipelines answers after the save task (36-save-templated-pipeline: 2.5 s)."""
    save_visibility: float = 0.73
    """The saved config is readable this long after the save returned (visibility-timing)."""
    orca_task: float = 1.5
    """Application/template tasks run this long before they are SUCCEEDED (11, 14, 18)."""
    # --- executor (reference/run1-final.json)
    execution_start: float = 0.066
    """buildTime -> execution startTime -> first stage startTime (66 ms each)."""
    stage_to_task: float = 0.04
    """Stage startTime -> first task startTime."""
    task_gap: float = 0.055
    """Between one task's end and the next task's start."""
    stage_end: float = 0.05
    """Last task end -> stage endTime."""
    stage_to_downstream: float = 0.06
    """Stage end -> downstream stage start."""
    execution_end: float = 0.08
    """Last stage end -> execution endTime (the pipeline:complete event follows ~0.26 s later)."""
    complete_event: float = 0.26
    cancel_siblings: float = 0.4
    """A failed branch makes the execution TERMINAL while siblings still run; they become
    CANCELED this long after (gate-api/exec-by-name vs exec-by-id)."""
    start_waiting: float = 0.2
    """limitConcurrent: a queued execution starts this long after the running one ended
    (features/limit-concurrent/second-trigger-waits: within about 0.2 s)."""
    # --- Echo triggers
    webhook_trigger: float = 0.3
    """``POST /webhooks/webhook/{source}`` answers at once; Echo starts the matching
    pipelines this long later (asynchronous TriggerMonitor -> Orca; assumed)."""
    # --- runJob (Orca WaitOnJobCompletion / Clouddriver job provider)
    job_poll: float = 10.0
    """``WaitOnJobCompletion`` backoff: 10 s (orca-clouddriver 2.19.0)."""
    job_timeout: float = 7200.0
    """``WaitOnJobCompletion`` timeout: 120 minutes unless ``stageTimeoutMs`` (2.19.0)."""
    stable_poll: float = 5.0
    """``WaitForManifestStableTask`` backoff: 5 s (orca-clouddriver 2.19.0)."""
    stable_timeout: float = 1800.0
    """``WaitForManifestStableTask`` timeout: 30 minutes unless ``stageTimeoutMs``."""
    # --- synthetic stages (stages/check-preconditions/)
    synthetic_start: float = 0.15
    """Parent startTime -> its synthetic before-stages' startTime (70-290 ms recorded)."""
    continue_parent: float = 0.1
    """Last synthetic stage end -> parent endTime (60-130 ms recorded)."""
    continue_parent_retry: float = 5.0
    """``ContinueParentStage`` re-queued while siblings still run (expression-pass-several,
    expression-contexts: parent ends 5 s after its children)."""
    # --- webhook stage (failures/)
    webhook_retry: float = 10.0
    """5xx and unknown host: next attempt after ~10 s (webhook-500-default polling)."""
    webhook_timeout: float = 300.0
    """CreateWebhookTask timeout: 5 minutes."""
    webhook_read_timeout: float = 20.0
    """OkHttp read timeout: slow/10 succeeds, slow/20 and slow/150 fail with ``timeout``."""
    webhook_connect_timeout: float = 10.0
    # --- deployManifest
    deploy_tasks: dict[str, float] | None = None
    """Minimum duration per deployManifest task (reference run task times)."""
    apply_manifest: float = 2.5
    """Clouddriver's kubectl apply per manifest (4 manifests completed within the 10.5 s
    monitorDeploy of reference/run1-final.json)."""
    kato_poll: float = 10.0
    """MonitorKatoTask polls the Clouddriver task about every 10 s (monitorDeploy 10.47 s)."""
    artifact_retry: float = 10.0
    artifact_timeout: float = 100.0
    """An artifact download failing with 404 is retried for ~100 s (deploy-artifact-404)."""
    bake: float = 7.6
    """Rosco's KUSTOMIZE bake (fetch, build), recorded 7.6 s in overlay-then-deploy."""
    bake_read_timeout: float = 20.0
    """Orca's read timeout to Rosco (overlay-first-bake-timeout: ``NETWORK timeout`` after
    ~20 s)."""
    lookup_retry: float = 10.0
    lookup_retries: int = 3
    """findArtifactsFromResource retries a manifest Clouddriver does not find
    (stages/find-artifacts-from-resource/not-found: the task failed after ~30 s)."""
    kubectl_timeout: float = 120.0
    """Upper bound for one kubectl call (assumed)."""
    # --- wait stage
    wait_unit: float = 1.0
    """One second of ``waitTime``."""
    wait_poll: float = 1.0
    """``WaitTask`` runs again every second until the wait is over or skipped
    (stages/wait/short: 3 s wait, task 3.18 s; skip-remaining-wait: done 1.04 s after the
    PATCH)."""
    # --- Echo (echo/)
    echo_retry: float = 0.2
    """Attempts of a failing delivery are ~200 ms apart (toggle-500)."""
    echo_shuffle_window: float = 0.05
    """``order: shuffled`` holds events back up to this long (scaled) to reorder them."""
    # --- reset
    delete_timeout: float = 60.0
    """Waiting for deleted objects to disappear (unscaled; assumed)."""
    # --- real I/O
    io_timeout: float | None = None
    """Real seconds allowed for one HTTP call (webhook read, artifact fetch, Echo delivery).
    Default: the scaled ``webhook_read_timeout``. Tests on a virtual clock set it explicitly
    (emulated time stands still during I/O, so a real limit is needed)."""
    clock: Clock | None = field(default=None, repr=False, compare=False)
    """Where emulated time comes from: ``real`` (scaled real time, the default) or ``virtual``
    (:class:`VirtualClock`, steered with ``/__spinnaker/clock``). Read at start: a config
    reload keeps the running clock."""

    def __post_init__(self) -> None:
        if self.deploy_tasks is None:
            self.deploy_tasks = dict(DEPLOY_TASK_SECONDS)
        if self.clock is None:
            self.clock = RealClock(self)

    def now(self) -> float:
        """Emulated seconds."""
        assert self.clock is not None
        return self.clock.now()

    def io(self) -> Any:
        """Context manager around real I/O (lets a virtual clock know)."""
        assert self.clock is not None
        return self.clock.io()

    async def call(self, aw: Any, timeout: float) -> Any:
        """Await real I/O with an emulated ``timeout`` (see :meth:`Clock.call`)."""
        assert self.clock is not None
        return await self.clock.call(aw, timeout, self.read_timeout())

    def read_timeout(self) -> float:
        """Real seconds for an HTTP read (webhook stage: ~20 s recorded)."""
        if self.io_timeout is not None:
            return self.io_timeout
        return self.s(self.webhook_read_timeout)

    def s(self, seconds: float) -> float:
        """Scaled seconds."""
        return max(0.0, seconds * self.scale)

    def deploy_task(self, name: str) -> float:
        """Emulated seconds a deployManifest task lasts at least."""
        assert self.deploy_tasks is not None
        return self.deploy_tasks.get(name, 0.1)

    async def sleep(self, seconds: float) -> None:
        """Sleep ``seconds`` of emulated time."""
        assert self.clock is not None
        await self.clock.sleep(seconds)

    @classmethod
    def from_mapping(cls, data: dict[str, Any] | None) -> Timing:
        data = dict(data or {})
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(f"unknown timing keys: {', '.join(unknown)} (known: "
                             f"{', '.join(sorted(known))})")
        if "deploy_tasks" in data and data["deploy_tasks"] is not None:
            merged = dict(DEPLOY_TASK_SECONDS)
            merged.update({str(k): float(v) for k, v in data["deploy_tasks"].items()})
            data["deploy_tasks"] = merged
        clock = data.pop("clock", "real")
        if clock not in ("real", "virtual"):
            raise ValueError(f"timing.clock must be real or virtual, not {clock!r}")
        return cls(**data, clock=VirtualClock() if clock == "virtual" else None)

    def to_json(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name != "clock"}
