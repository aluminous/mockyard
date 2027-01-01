"""``deployManifest``: the nine recorded tasks, with a real apply through a :class:`Deployer`.

Task list and context/outputs follow ``reference/run1-final.json`` (``deployA``):
resolveDeploySourceManifest, deployManifest, monitorDeploy, promoteOutputs,
waitForManifestToStabilize, cleanupArtifacts, monitorCleanup, promoteOutputs,
bindProducedArtifacts. Failures follow ``failures/deploy-*``: artifact download failures in
the first task (``RetrofitError`` from ``/artifacts/fetch/``), unknown account and kinds
outside the account's ``kinds`` in ``deployManifest`` (``RetrofitError`` 400 from
``/kubernetes/ops``), kubectl errors in ``monitorDeploy`` (``kato.tasks[].exception``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

import yaml

from mockyard_emulators.spinnaker.artifacts import (
    ArtifactError,
    artifact_json,
    resolved_expected,
    with_account,
)
from mockyard_emulators.spinnaker.deployer import DeployError
from mockyard_emulators.spinnaker.manifests import (
    VERSIONED,
    Prepared,
    deploy_order,
    is_versioned,
    manifest_name,
    prepare,
    replace_artifacts,
    spinnaker_kind,
    target_namespace,
    to_floats,
    unbound_required,
)
from mockyard_emulators.spinnaker.model import Task, java_hash_order, jmap, now_ms
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult

CLOUDDRIVER = "http://spin-clouddriver.spinnaker.svc.cluster.local:7002"
P = "com.netflix.spinnaker.orca.clouddriver.tasks"

TASKS = (
    TaskDef("resolveDeploySourceManifest", f"{P}.manifest.ResolveDeploySourceManifestTask"),
    TaskDef("deployManifest", f"{P}.manifest.DeployManifestTask"),
    TaskDef("monitorDeploy", f"{P}.MonitorKatoTask"),
    TaskDef("promoteOutputs", f"{P}.manifest.PromoteManifestKatoOutputsTask"),
    TaskDef("waitForManifestToStabilize", f"{P}.manifest.WaitForManifestStableTask",
            timeout="stable_timeout", overridable=True),
    TaskDef("cleanupArtifacts", f"{P}.artifacts.CleanupArtifactsTask"),
    TaskDef("monitorCleanup", f"{P}.MonitorKatoTask"),
    TaskDef("promoteOutputs", f"{P}.manifest.PromoteManifestKatoOutputsTask"),
    TaskDef("bindProducedArtifacts",
            "com.netflix.spinnaker.orca.pipeline.tasks.artifacts.BindProducedArtifactsTask"),
)

SUPPORTED = frozenset({
    "account", "cloudProvider", "moniker", "source", "manifests", "manifestArtifact",
    "manifestArtifactAccount", "skipExpressionEvaluation", "trafficManagement",
    "namespaceOverride", "notifications", "stageEnabled", "failPipeline", "continuePipeline",
    "completeOtherBranchesThenFail", "failOnFailedExpressions", "comments",
    "requiredArtifactIds", "requiredArtifacts", "relationships", "credentials",
    "manifestArtifactId",
})


def retrofit_error(*, status: int, error: str, errors: list[str], url: str, operation: str,
                   message: str | None = None) -> dict[str, Any]:
    """Orca's view of a failed Clouddriver call (``failures/deploy-kind-not-allowed``)."""
    body: dict[str, Any] = {"error": error}
    if message is not None:
        body["errors"] = errors
        body["message"] = message
    else:
        body["message"] = errors[0] if errors else error
    body["status"] = status
    body["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S.000+00:00", time.gmtime())
    return {
        "exceptionType": "RetrofitError",
        "shouldRetry": False,
        "details": {
            "responseBody": json.dumps(body, separators=(",", ":")),
            "kind": "HTTP",
            "error": error,
            "errors": errors,
            "url": url,
            "status": status,
        },
        "operation": operation,
        "timestamp": now_ms(),
    }


def _ops_url(execution_id: str, stage_id: str) -> str:
    digest = hashlib.sha256(f"{execution_id}-{stage_id}".encode()).hexdigest()
    return f"{CLOUDDRIVER}/kubernetes/ops?clientRequestId={digest}"


def parse_manifests(text: str) -> list[dict[str, Any]]:
    docs = []
    for doc in yaml.safe_load_all(text):
        if doc is None:
            continue
        if isinstance(doc, dict) and doc.get("kind") == "List" and \
                isinstance(doc.get("items"), list):
            docs.extend(d for d in doc["items"] if isinstance(d, dict))
        elif isinstance(doc, dict):
            docs.append(doc)
    return docs


def _truthy(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.lower() == "true")


def _mask(live: Mapping[str, Any]) -> dict[str, Any]:
    """Clouddriver drops Secret contents from returned live objects (configmap-versioning:
    the Secret in ``outputs.manifests`` has no ``data``)."""
    out = dict(live)
    if out.get("kind") == "Secret":
        out.pop("data", None)
        out.pop("stringData", None)
    return out


def bound_artifacts(prepared: list[Prepared], account: str) -> list[dict[str, Any]]:
    """ConfigMaps/Secrets of this deploy that its workloads reference (versioned or not):
    Clouddriver's ``boundArtifacts`` (variants/configmap-versioning)."""
    from mockyard_emulators.spinnaker.manifests import referenced_names

    refs: set[tuple[str, str]] = set()
    for item in prepared:
        refs |= referenced_names(item.manifest)
    return [p.created_artifact(account) for p in prepared
            if (str(p.manifest.get("kind")), p.name) in refs]


def task_exception(message: str, exc_type: str, operation: str) -> dict[str, Any]:
    """An exception thrown by an Orca task, as ``DefaultExceptionHandler`` stores it
    (assumed: the webhook timeout shape, without the stack frames)."""
    return {"exceptionType": exc_type, "shouldRetry": False,
            "details": {"stackTrace": f"java.lang.{exc_type}: {message}\n",
                        "error": "Unexpected Task Failure", "errors": [message]},
            "operation": operation, "timestamp": now_ms()}


def required_artifacts(run: StageRun) -> tuple[list[dict[str, Any]], str | None]:
    """``ManifestEvaluator.getRequiredArtifacts`` (orca-clouddriver 2.19.0):
    ``requiredArtifactIds`` (bound expected artifacts of this stage, upstream stages or the
    trigger) and ``requiredArtifacts`` (``{expectedArtifactId}`` or an inline ``artifact``).
    Returns the artifacts, or the IllegalStateException message."""
    stages = [run.stage] + run.executor.ancestors(run.execution, run.stage)
    out: list[dict[str, Any]] = []
    for aid in run.context.get("requiredArtifactIds") or []:
        bound = resolved_expected(run.execution, stages, str(aid))
        if bound is None:
            return [], f"No artifact with id {aid} could be found in the pipeline context."
        out.append(artifact_json(bound))
    for entry in run.context.get("requiredArtifacts") or []:
        if not isinstance(entry, Mapping):
            continue
        aid = entry.get("expectedArtifactId")
        bound = resolved_expected(run.execution, stages, str(aid)) if aid else \
            (dict(entry["artifact"]) if isinstance(entry.get("artifact"), Mapping) else None)
        if bound is None:
            return [], f"No artifact with id {aid} could be found in the pipeline context."
        out.append(artifact_json(bound))
    return out, None


def optional_artifacts(run: StageRun) -> list[Any]:
    """``ArtifactUtils.getArtifacts``: every ``artifacts`` list in reach (``StageContext
    .getAll``: upstream stages' outputs, nearest first, then the trigger's)."""
    optional: list[Any] = []
    for ancestor in run.executor.ancestors(run.execution, run.stage):
        optional += list(ancestor.outputs.get("artifacts") or [])
    optional += list(run.execution.trigger.get("artifacts") or [])
    return optional


class DeployManifestStage(StageType):
    type = "deployManifest"
    task_defs = TASKS
    supported_keys = SUPPORTED

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        source = stage.get("source", "text")
        if source not in ("text", "artifact"):
            problems.append(f"deployManifest.source {source!r} is not supported")
        if source == "artifact" and not stage.get("manifestArtifact") and \
                not stage.get("manifestArtifactId"):
            problems.append("deployManifest with source artifact needs manifestArtifact or "
                            "manifestArtifactId")
        art = stage.get("manifestArtifact") or {}
        if art and str(art.get("type")) not in ("http/file", "github/file", "embedded/base64"):
            problems.append(f"artifact type {art.get('type')!r} is not supported")
        traffic = stage.get("trafficManagement") or {}
        if traffic.get("enabled"):
            problems.append("deployManifest.trafficManagement.enabled is not supported")
        for key in ("strategy", "rolloutStrategy", "expectedArtifacts"):
            if stage.get(key):
                problems.append(f"deployManifest.{key} is not supported")
        return problems

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        name = task.name if task.id != "8" else "promoteOutputs#2"
        handler = {
            "resolveDeploySourceManifest": self._resolve,
            "deployManifest": self._deploy,
            "monitorDeploy": self._monitor,
            "promoteOutputs": self._promote,
            "waitForManifestToStabilize": self._stabilize,
            "cleanupArtifacts": self._cleanup,
            "monitorCleanup": self._monitor_cleanup,
            "promoteOutputs#2": self._promote,
            "bindProducedArtifacts": self._bind,
        }[name]
        started = run.timing.now()
        result = await handler(run, task)
        rest = run.timing.deploy_task(name) - (run.timing.now() - started)
        if result.status != "TERMINAL" and rest > 0 and name != "monitorDeploy":
            await run.sleep(rest)
        return result

    # ----------------------------------------------------------------------- tasks

    async def _resolve(self, run: StageRun, task: Task) -> TaskResult:
        ctx = run.context
        if ctx.get("source", "text") == "artifact":
            artifact = dict(ctx.get("manifestArtifact") or {})
            if not artifact and ctx.get("manifestArtifactId"):
                # stages/bake-manifest/overlay-then-deploy: the bake's expected artifact; a
                # pipeline expected artifact bound at trigger time (ManifestEvaluator).
                bound = resolved_expected(run.execution, [run.stage] + run.executor.ancestors(
                    run.execution, run.stage), str(ctx["manifestArtifactId"]))
                if bound is None:
                    return TaskResult.fail(exception=task_exception(
                        "No manifest artifact was specified.", "IllegalArgumentException",
                        "resolveDeploySourceManifest"))
                artifact = with_account(bound, ctx.get("manifestArtifactAccount"))
                if not artifact.get("artifactAccount"):
                    return TaskResult.fail(exception=task_exception(
                        "No manifest artifact account was specified.",
                        "IllegalArgumentException", "resolveDeploySourceManifest"))
            fetcher = run.services.artifacts
            deadline = run.timing.now() + run.timing.artifact_timeout
            while True:
                try:
                    with run.timing.io():
                        text = await fetcher.fetch(artifact,
                                                   ctx.get("manifestArtifactAccount"))
                    break
                except ArtifactError as exc:
                    if not exc.retryable or run.timing.now() >= deadline:
                        return TaskResult.fail(exception=retrofit_error(
                            status=500, error="Internal Server Error", errors=[str(exc)],
                            url=f"{CLOUDDRIVER}/artifacts/fetch/",
                            operation="resolveDeploySourceManifest"))
                    await run.sleep(run.timing.artifact_retry)
            try:
                manifests = parse_manifests(text)
            except yaml.YAMLError as exc:
                return TaskResult.fail(exception=retrofit_error(
                    status=500, error="Internal Server Error",
                    errors=[f"Failed to read manifest: {exc}"],
                    url=f"{CLOUDDRIVER}/artifacts/fetch/",
                    operation="resolveDeploySourceManifest"))
            # skipExpressionEvaluation only decides whether the task's *outputs* hold the
            # evaluated manifests; the context is evaluated again before the next task
            # either way, so the deployed objects are evaluated in both cases
            # (variants/skip-expression-evaluation: stage outputs raw only with skip=true).
            if not _truthy(ctx.get("skipExpressionEvaluation")):
                evaluated = await run.executor.evaluate_for_stage_async(
                    run.execution, run.stage, manifests)
                manifests = evaluated.value
                run.executor.merge_summary(run.stage, evaluated.summary)
        else:
            manifests = list(ctx.get("manifests") or [])
        manifests = [jmap(m) for m in manifests if isinstance(m, Mapping)]
        required, problem = required_artifacts(run)  # after the manifests (ManifestEvaluator)
        if problem is not None:
            return TaskResult.fail(exception=task_exception(
                problem, "IllegalStateException", "resolveDeploySourceManifest"))
        values = {"manifests": manifests, "requiredArtifacts": required,
                  "optionalArtifacts": optional_artifacts(run)}
        return TaskResult.ok(values, values)

    async def _deploy(self, run: StageRun, task: Task) -> TaskResult:
        ctx = run.context
        accounts = run.services.accounts
        name = str(ctx.get("account") or ctx.get("credentials") or "")
        account = accounts.kube(name)
        url = _ops_url(run.execution.id, run.stage.id)
        if account is None:
            names = ",".join(sorted(accounts.names, reverse=True))
            msg = f"credentials not found (name: {name}, names: {names})"
            return TaskResult.fail(exception=retrofit_error(
                status=400, error="Bad Request", errors=[msg], url=url,
                operation="deployManifest"))
        from mockyard_emulators.spinnaker.auth import account_denial

        denied = account_denial(run.services.emulator, run.execution, run.stage, name)
        if denied:
            return TaskResult.fail(exception=retrofit_error(
                status=400, error="Bad Request", errors=[denied], url=url,
                operation="deployManifest", message="Validation Failed"))
        manifests = [m for m in ctx.get("manifests") or [] if isinstance(m, Mapping)]
        if account.kinds is not None:
            allowed = {k.lower() for k in account.kinds}
            errors = []
            for m in manifests:
                kind = spinnaker_kind(m)
                if kind.lower() not in allowed:
                    errors.append(f"deployKubernetesManifest.deployKubernetesManifest.{kind}."
                                  f"Kind [{kind}] missing in 'kinds' of kubernetes account "
                                  "configuration")
            if errors:
                return TaskResult.fail(exception=retrofit_error(
                    status=400, error="Bad Request", errors=errors, url=url,
                    operation="deployManifest", message="Validation Failed"))
        kato_id = str(uuid.uuid4())
        run.stage.scratch["kato"] = run.executor.spawn(
            run.execution, self._kato_deploy(run, account, manifests, kato_id))
        return TaskResult.ok({"kato.result.expected": True, "kato.last.task.id": {"id": kato_id},
                              "deploy.account.name": name})

    async def _kato_deploy(self, run: StageRun, account: Any, manifests: list[Mapping[str, Any]],
                           kato_id: str) -> dict[str, Any]:
        """Clouddriver's KubernetesDeployManifestOperation: annotate, version, apply."""
        ctx = run.context
        deployer = run.services.deployer
        app = str((ctx.get("moniker") or {}).get("app") or run.execution.application)
        override = ctx.get("namespaceOverride") or None
        default_ns = run.services.default_namespace(account)
        history: list[tuple[str, str]] = run.stage.scratch.setdefault("kato_history", [])
        history += [("ORCHESTRATION", "Initializing Orchestration Task"),
                    ("ORCHESTRATION", "Processing op: KubernetesDeployManifestOperation"),
                    ("DEPLOY_KUBERNETES_MANIFEST", "Beginning deployment of manifest...")]
        raw = [dict(m) for m in manifests]
        for m in raw:
            if not (m.get("metadata") or {}).get("name") or not m.get("kind"):
                return self._kato_failed(kato_id, history, "error: error validating "
                                         "\"STDIN\": error validating data: [apiVersion, kind "
                                         "or metadata.name not set]")
        required = [a for a in ctx.get("requiredArtifacts") or [] if isinstance(a, Mapping)]
        context_artifacts = [a for a in ctx.get("optionalArtifacts") or []
                             if isinstance(a, Mapping)] + required
        swapped: list[dict[str, Any]] = []
        replaced_bound: list[dict[str, Any]] = []
        for m in raw:
            history.append(("DEPLOY_KUBERNETES_MANIFEST",
                            f"Swapping out artifacts in {manifest_name(m)} from context..."))
            history.append(("DEPLOY_KUBERNETES_MANIFEST",
                            f"Finding deployer for {spinnaker_kind(m)}..."))
            new, hits = replace_artifacts(m, context_artifacts,
                                          target_namespace(m, override, default_ns),
                                          account.name)
            swapped.append(new)
            replaced_bound += [h for h in hits if h not in replaced_bound]
        raw = swapped
        history.append(("DEPLOY_KUBERNETES_MANIFEST",
                        "Checking if all requested artifacts were bound..."))
        unbound = unbound_required(required, replaced_bound)
        if unbound is not None:
            return self._kato_failed(kato_id, history, unbound, prefix="",
                                     exception="IllegalArgumentException")
        history.append(("DEPLOY_KUBERNETES_MANIFEST", "Sorting manifests by priority..."))
        existing: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        try:
            for m in raw:
                if is_versioned(m) and m.get("kind") in VERSIONED:
                    ns = target_namespace(m, override, default_ns)
                    base = str((m.get("metadata") or {}).get("name"))
                    with run.timing.io():
                        found = await deployer.list(account, str(m["kind"]),
                                                    str(m.get("apiVersion", "v1")), ns)
                    existing[(ns, str(m["kind"]), base)] = [
                        o for o in found
                        if ((o.get("metadata") or {}).get("annotations") or {}).get(
                            "artifact.spinnaker.io/name") == base]
            prepared = prepare(raw, app=app, override=override, default_namespace=default_ns,
                               existing=existing)
        except DeployError as exc:
            return self._kato_failed(kato_id, history, exc.text)
        ordered = deploy_order(prepared, lambda text: history.append(
            ("DEPLOY_KUBERNETES_MANIFEST", text)))
        history.append(("DEPLOY_KUBERNETES_MANIFEST", "Deploy order is: " + ", ".join(
            f"{p.kind} {p.base_name}" for p in ordered)))
        live: list[dict[str, Any]] = []
        for item in ordered:
            history += [
                ("DEPLOY_KUBERNETES_MANIFEST", f"Finding deployer for {item.kind}..."),
                ("DEPLOY_KUBERNETES_MANIFEST", f"Annotating manifest {item.kind} "
                 f"{item.base_name} with artifact, relationships & moniker..."),
                ("DEPLOY_KUBERNETES_MANIFEST", f"Swapping out artifacts in {item.kind} "
                 f"{item.name} from other deployments..."),
                ("DEPLOY_KUBERNETES_MANIFEST", f"Submitting manifest {item.kind} {item.name} "
                 "to kubernetes master..."),
            ]
            # kubectl per manifest (several seconds each under the capture's emulation; the
            # monitor's first poll sees the operation mid-way: skip-expression-evaluation).
            # A Clouddriver-side wait: canceling the Orca stage does not interrupt it
            # (failures/deploy-namespace-missing), only a reset does.
            await run.timing.sleep(run.timing.apply_manifest)
            try:
                created_ns = False
                with run.timing.io():
                    if item.manifest.get("kind") == "Namespace":
                        created_ns = not await deployer.exists(account, "Namespace", "v1",
                                                               item.name, "")
                    result = await deployer.apply(account, item.manifest)
            except DeployError as exc:
                return self._kato_failed(kato_id, history, exc.text)
            except asyncio.CancelledError:
                # A reset interrupts the operation (kubectl is killed), possibly after the
                # API server accepted the object: the ledger gets it anyway, so the reset's
                # delete pass (which runs after the interrupted jobs ended) removes it.
                run.services.record_applied(run.execution, run.stage, account.name, item,
                                            created_namespace=created_ns)
                raise
            live.append(result.live)
            run.services.record_applied(run.execution, run.stage, account.name, item,
                                        created_namespace=created_ns)
        history += [("DEPLOY_KUBERNETES_MANIFEST", "Deploy manifest task completed successfully."),
                    ("ORCHESTRATION", "Orchestration completed.")]
        created = [p.created_artifact(account.name) for p in prepared]
        bound = replaced_bound + [b for b in bound_artifacts(prepared, account.name)
                                  if b not in replaced_bound]
        # A Set<String> per namespace in Clouddriver: Java HashSet order (recorded).
        by_ns: dict[str, list[str]] = {}
        for p in ordered:
            by_ns.setdefault(p.namespace, []).append(f"{p.kind} {p.name}")
        by_ns = {ns: java_hash_order(names) for ns, names in by_ns.items()}
        result_object = {"createdArtifacts": created,
                         "manifests": [to_floats(_mask(m)) for m in live],
                         "manifestNamesByNamespace": by_ns, "boundArtifacts": bound}
        return {"ok": True, "prepared": ordered, "kato": {
            "resultObjects": [result_object], "id": kato_id,
            "history": [{"phase": p, "status": s} for p, s in history],
            "status": {"retryable": False, "completed": True, "failed": False}}}

    @staticmethod
    def _kato_failed(kato_id: str, history: list[tuple[str, str]], text: str, *,
                     prefix: str = "Deploy failed: ", exception: str = "KubectlException"
                     ) -> dict[str, Any]:
        message = f"{prefix}{text}"
        exc = {"cause": message, "details": [{"message": message}], "message": message,
               "type": "EXCEPTION", "operation": "KubernetesDeployManifestOperation"}
        history = history + [("ORCHESTRATION", "Orchestration failed: "
                               f"KubernetesDeployManifestOperation | {exception}: "
                               f"[{message}]")]
        return {"ok": False, "kato": {
            "exception": exc, "resultObjects": [dict(exc)], "id": kato_id,
            "history": [{"phase": p, "status": s} for p, s in history],
            "status": {"retryable": False, "completed": True, "failed": True}}}

    async def _monitor(self, run: StageRun, task: Task) -> TaskResult:
        """MonitorKatoTask: a first poll right away (operation still running), then one
        every ``kato_poll`` seconds until Clouddriver's task completed."""
        job = run.stage.scratch.get("kato")
        kato_id = (run.context.get("kato.last.task.id") or {}).get("id")
        await run.sleep(0.06)
        if job is not None and not job.done():
            history = list(run.stage.scratch.get("kato_history") or [])
            run.update({
                "kato.tasks": [{"resultObjects": [], "id": kato_id,
                                "history": [{"phase": p, "status": s} for p, s in history],
                                "status": {"retryable": False, "completed": False,
                                           "failed": False}}],
                "kato.task.terminalRetryCount": 0, "kato.task.firstNotFoundRetry": -1,
                "kato.task.notFoundRetryCount": 0, "kato.task.lastStatus": "RUNNING"})
            while not job.done():
                await run.sleep(run.timing.kato_poll)
        outcome = await job if job is not None else {"ok": False, "kato": {}}
        run.stage.scratch["deploy"] = outcome
        values: dict[str, Any] = {
            "kato.tasks": [outcome["kato"]],
            "kato.task.terminalRetryCount": 0,
            "kato.task.firstNotFoundRetry": -1,
            "kato.task.notFoundRetryCount": 0,
        }
        if not outcome["ok"]:
            values["kato.task.lastStatus"] = "TERMINAL"
            return TaskResult.fail(values)
        values["kato.task.lastStatus"] = "SUCCEEDED"
        values["deploy.server.groups"] = {}
        values["kato.result.expected"] = False
        return TaskResult.ok(values)

    async def _promote(self, run: StageRun, task: Task) -> TaskResult:
        outcome = run.stage.scratch.get("deploy") or {}
        kato = outcome.get("kato") or {}
        result = (kato.get("resultObjects") or [{}])[0]
        values = {
            "outputs.createdArtifacts": result.get("createdArtifacts", []),
            "outputs.manifestNamesByNamespace": result.get("manifestNamesByNamespace", {}),
            "outputs.boundArtifacts": result.get("boundArtifacts", []),
            "outputs.manifests": result.get("manifests", []),
        }
        return TaskResult.ok(values, values)

    async def _stabilize(self, run: StageRun, task: Task) -> TaskResult:
        outcome = run.stage.scratch.get("deploy") or {}
        prepared: list[Prepared] = outcome.get("prepared") or []
        result = ((outcome.get("kato") or {}).get("resultObjects") or [{}])[0]
        stable = [{"manifestName": name, "location": ns}
                  for ns, names in (result.get("manifestNamesByNamespace") or {}).items()
                  for name in names]
        waited = await run.services.wait_stable(run, prepared)
        if waited:
            return TaskResult.fail({"messages": waited, "failedManifests": [],
                                    "stableManifests": []},
                                   exception={"details": {"errors": waited}})
        return TaskResult.ok({"stableManifests": stable, "messages": [], "failedManifests": []})

    async def _cleanup(self, run: StageRun, task: Task) -> TaskResult:
        kato_id = str(uuid.uuid4())
        run.stage.scratch["cleanup"] = kato_id
        return TaskResult.ok({"kato.last.task.id": {"id": kato_id}})

    async def _monitor_cleanup(self, run: StageRun, task: Task) -> TaskResult:
        kato_id = run.stage.scratch.get("cleanup") or str(uuid.uuid4())
        cleanup = {
            "resultObjects": [{"createdArtifacts": [], "manifestNamesByNamespace": {},
                               "boundArtifacts": []}],
            "id": kato_id,
            "history": [
                {"phase": "ORCHESTRATION", "status": "Initializing Orchestration Task"},
                {"phase": "ORCHESTRATION",
                 "status": "Processing op: KubernetesCleanupArtifactsOperation"},
                {"phase": "ORCHESTRATION", "status": "Orchestration completed."},
            ],
            "status": {"retryable": False, "completed": True, "failed": False},
        }
        tasks = list(run.context.get("kato.tasks") or []) + [cleanup]
        return TaskResult.ok({"kato.tasks": tasks, "kato.task.lastStatus": "SUCCEEDED"})

    async def _bind(self, run: StageRun, task: Task) -> TaskResult:
        artifacts = list(run.context.get("outputs.createdArtifacts") or [])
        return TaskResult.ok({"artifacts": artifacts}, {"artifacts": artifacts})
