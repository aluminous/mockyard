"""``runJob`` / ``runJobManifest`` (Kubernetes): apply a Job, wait for it, read its output.

From the 1.25.4 sources (no recording yet; FIDELITY rows "runJob"):

* Orca resolves a stage by ``type`` or by its ``alias`` (``DefaultStageResolver``): the
  builder is ``RunJobStage`` (type ``runJob``). Deck saves "Run Job (Manifest)" as
  ``type: runJobManifest`` with ``alias: runJob``; a ``runJobManifest`` stage without that
  alias fails when it starts (``NoSuchStageDefinitionBuilderException``), in Orca as here;
* tasks (``RunJobStage.taskGraph`` + ``KubernetesRunJobStageDecorator``): ``runJob``
  (RunJobTask), ``monitorDeploy`` (MonitorJobTask), ``promoteOutputs`` (with ``source`` or
  ``manifest`` in the context), ``waitOnJobCompletion`` (unless ``waitForCompletion`` is
  false; every 10 s, 120 minutes or ``stageTimeoutMs``), ``bindProducedArtifacts`` (with
  ``expectedArtifacts``), ``consumeArtifact`` (``consumeArtifactSource: artifact``);
* the manifest is resolved like deployManifest's (``ManifestEvaluator``: text or artifact,
  required/optional artifacts); exactly one manifest, of kind Job (Clouddriver's
  ``KubernetesRunJobOperation``); a ``generateName`` Job is created (``kubectl create``),
  any other is deleted first and applied with ``strategy.spinnaker.io/recreate``;
* ``WaitOnJobCompletion``: ``jobStatus`` (Clouddriver ``KubernetesJobStatus``),
  ``completionDetails``; ``Succeeded`` (succeeded >= completions) -> SUCCEEDED, a ``Failed``
  condition -> TERMINAL, otherwise RUNNING; with ``propertyFile`` (a container name: Deck's
  "capture output from logs", ``consumeArtifactSource: propertyFile``) the container's log
  lines ``SPINNAKER_PROPERTY_<KEY>=value`` (key lower-cased) and ``SPINNAKER_CONFIG_JSON=
  {...}`` become outputs and ``propertyFileContents`` (Clouddriver ``PropertyParser``);
* canceling does not delete the Job (Kubernetes ``cancelJob`` is not implemented in
  Clouddriver 7.3.3); the Job is in the applied ledger, so a reset deletes it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any

from mockyard_emulators.spinnaker.artifacts import ArtifactError, resolved_expected, with_account
from mockyard_emulators.spinnaker.deployer import DeployError
from mockyard_emulators.spinnaker.manifests import (
    Prepared,
    annotate,
    replace_artifacts,
    spinnaker_kind,
    to_floats,
    unbound_required,
)
from mockyard_emulators.spinnaker.model import Task, jmap
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult
from mockyard_emulators.spinnaker.stages.bake import bind_expected
from mockyard_emulators.spinnaker.stages.deploy import (
    CLOUDDRIVER,
    DeployManifestStage,
    _ops_url,
    optional_artifacts,
    parse_manifests,
    required_artifacts,
    retrofit_error,
    task_exception,
)

P = "com.netflix.spinnaker.orca.clouddriver.tasks"
RUN_JOB = TaskDef("runJob", f"{P}.job.RunJobTask")
MONITOR = TaskDef("monitorDeploy", f"{P}.job.MonitorJobTask")
PROMOTE = TaskDef("promoteOutputs", f"{P}.manifest.PromoteManifestKatoOutputsTask")
WAIT = TaskDef("waitOnJobCompletion", f"{P}.job.WaitOnJobCompletion", timeout="job_timeout",
               overridable=True)
BIND = TaskDef("bindProducedArtifacts",
               "com.netflix.spinnaker.orca.pipeline.tasks.artifacts.BindProducedArtifactsTask")
CONSUME = TaskDef("consumeArtifact", f"{P}.artifacts.ConsumeArtifactTask")

KNOWN_TYPES = "runJob"
"""Stands in for Orca's ``knownTypes`` list in the resolver's message (assumed)."""


def parse_properties(log: str) -> dict[str, Any]:
    """Clouddriver ``PropertyParser.extractPropertiesFromLog`` (7.3.3)."""
    out: dict[str, Any] = {}
    for line in (raw.strip() for raw in log.split("\n")):
        if not line:
            continue
        if "SPINNAKER_PROPERTY_" in line:
            parts = [p.strip() for p in line.split("=") if p.strip()]
            if len(parts) == 2:
                out[parts[0].replace("SPINNAKER_PROPERTY_", "", 1).lower()] = parts[1]
        if line.startswith("SPINNAKER_CONFIG_JSON="):
            data = json.loads(line.replace("SPINNAKER_CONFIG_JSON=", "", 1))
            if isinstance(data, dict):
                out.update(data)
    return out


def job_state(job: Mapping[str, Any]) -> str:
    """``KubernetesJobStatus.getJobState``."""
    status = job.get("status")
    if not isinstance(status, Mapping):
        return "Running"
    completions = (job.get("spec") or {}).get("completions") or 1
    if int(status.get("succeeded") or 0) < int(completions):
        failed = any(str(c.get("type")).lower() == "failed" and
                     str(c.get("status")).lower() == "true"
                     for c in status.get("conditions") or [] if isinstance(c, Mapping))
        return "Failed" if failed else "Running"
    return "Succeeded"


def job_status(job: Mapping[str, Any], account: str, pods: list[Mapping[str, Any]]
               ) -> dict[str, Any]:
    """Clouddriver's ``KubernetesJobStatus`` as Orca stores it in ``jobStatus`` (assumed:
    null fields dropped; ``message``/``reason``/``exitCode`` are never set in 7.3.3)."""
    meta = job.get("metadata") or {}
    out: dict[str, Any] = {"name": meta.get("name"), "account": account,
                           "location": meta.get("namespace"), "provider": "kubernetes"}
    created = meta.get("creationTimestamp")
    if created:  # Joda millis (recorded: 1795100236000)
        from datetime import datetime

        try:
            out["createdTime"] = int(datetime.fromisoformat(
                str(created).replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            out["createdTime"] = created
    out["jobState"] = job_state(job)
    out["completionDetails"] = completion_details()
    out["pods"] = [{"name": (p.get("metadata") or {}).get("name"), "status": p.get("status")}
                   for p in pods]
    return out


def completion_details() -> dict[str, str]:
    return jmap({"exitCode": "", "signal": "", "message": "", "reason": ""})


class RunJobStage(StageType):
    type = "runJob"
    task_defs = (RUN_JOB, MONITOR, PROMOTE, WAIT, BIND, CONSUME)
    supported_keys = frozenset({
        "account", "credentials", "cloudProvider", "source", "manifest", "manifests",
        "manifestArtifact", "manifestArtifactId", "manifestArtifactAccount",
        "requiredArtifactIds", "requiredArtifacts", "skipExpressionEvaluation",
        "application", "alias", "namespace", "waitForCompletion", "propertyFile",
        "consumeArtifactSource", "consumeArtifactId", "consumeArtifactAccount",
        "expectedArtifacts", "moniker", "cloudProviderType"})

    def planning_error(self, stage: Any) -> dict[str, Any] | None:
        if stage.type == "runJobManifest" and stage.context.get("alias") != "runJob":
            return task_exception(self._no_builder(stage.context.get("alias")),
                                  "NoSuchStageDefinitionBuilderException", stage.name)
        return None

    @staticmethod
    def _no_builder(alias: Any) -> str:
        return (f"No StageDefinitionBuilder implementation for runJobManifest(alias: "
                f"{alias if alias is not None else 'null'}) found (knownTypes: {KNOWN_TYPES})")

    def predicted_failures(self, stage: Mapping[str, Any]) -> list[str]:
        if stage.get("type") == "runJobManifest" and stage.get("alias") != "runJob":
            return ["no alias 'runJob': Orca 2.19.0 has no builder for type runJobManifest "
                    "(DefaultStageResolver resolves by type or alias; Deck adds alias: runJob), "
                    "so the stage fails when it starts: " + self._no_builder(stage.get("alias"))]
        return []

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        if str(stage.get("cloudProvider") or "kubernetes") != "kubernetes":
            problems.append(f"runJob cloudProvider {stage.get('cloudProvider')!r} is not "
                            "supported (kubernetes only)")
        source = stage.get("source", "text")
        if source not in ("text", "artifact"):
            problems.append(f"runJob source {source!r} is not supported")
        if source == "text" and not stage.get("manifest") and not stage.get("manifests"):
            problems.append("runJob with source text needs manifest")
        if stage.get("consumeArtifactSource") not in (None, "", "none", "propertyFile",
                                                      "artifact"):
            problems.append(f"consumeArtifactSource {stage.get('consumeArtifactSource')!r} "
                            "is not supported")
        return problems

    def tasks(self, stage: Any) -> list[Task]:
        ctx = stage.context
        defs = [RUN_JOB, MONITOR]
        if str(ctx.get("cloudProvider") or "").lower() == "kubernetes" and (
                "source" in ctx or "manifest" in ctx):
            defs.append(PROMOTE)
        if str(ctx.get("waitForCompletion", "true")).lower() != "false":
            defs.append(WAIT)
        if "expectedArtifacts" in ctx:
            defs.append(BIND)
        if str(ctx.get("consumeArtifactSource") or "").lower() == "artifact":
            defs.append(CONSUME)
        stage.scratch["task_defs"] = defs
        n = len(defs)
        return [Task(str(i + 1), d.name, d.implementing_class, stage_start=i == 0,
                     stage_end=i == n - 1) for i, d in enumerate(defs)]

    def task_def(self, task: Task) -> TaskDef:
        return next(d for d in (RUN_JOB, MONITOR, PROMOTE, WAIT, BIND, CONSUME)
                    if d.name == task.name)

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        handler = {"runJob": self._run_job, "monitorDeploy": self._monitor,
                   "promoteOutputs": self._promote, "waitOnJobCompletion": self._wait,
                   "bindProducedArtifacts": self._bind, "consumeArtifact": self._consume
                   }[task.name]
        return await handler(run, task)

    # ------------------------------------------------------------------ runJob

    async def _manifests(self, run: StageRun) -> tuple[list[dict[str, Any]] | None,
                                                       dict[str, Any] | None]:
        ctx = run.context
        if ctx.get("source", "text") != "artifact":
            items = [ctx["manifest"]] if isinstance(ctx.get("manifest"), Mapping) else list(
                ctx.get("manifests") or [])
            return [dict(m) for m in items if isinstance(m, Mapping)], None
        artifact = dict(ctx.get("manifestArtifact") or {})
        if not artifact and ctx.get("manifestArtifactId"):
            bound = resolved_expected(run.execution, [run.stage] + run.executor.ancestors(
                run.execution, run.stage), str(ctx["manifestArtifactId"]))
            if bound is None:
                return None, task_exception("No manifest artifact was specified.",
                                            "IllegalArgumentException", "runJob")
            artifact = with_account(bound, ctx.get("manifestArtifactAccount"))
        try:
            with run.timing.io():
                text = await run.services.artifacts.fetch(artifact,
                                                          ctx.get("manifestArtifactAccount"))
        except ArtifactError as exc:
            return None, retrofit_error(status=500, error="Internal Server Error",
                                        errors=[str(exc)], url=f"{CLOUDDRIVER}/artifacts/fetch/",
                                        operation="runJob")
        manifests = parse_manifests(text)
        if str(ctx.get("skipExpressionEvaluation")).lower() != "true":
            evaluated = await run.executor.evaluate_for_stage_async(run.execution, run.stage,
                                                                    manifests)
            manifests = evaluated.value
            run.executor.merge_summary(run.stage, evaluated.summary)
        return [dict(m) for m in manifests if isinstance(m, Mapping)], None

    async def _run_job(self, run: StageRun, task: Task) -> TaskResult:
        ctx = run.context
        manifests, error = await self._manifests(run)
        if error is not None:
            return TaskResult.fail(exception=error)
        assert manifests is not None
        if len(manifests) != 1:
            return TaskResult.fail(exception=task_exception(
                "Run Job only supports manifests with a single Job.",
                "IllegalArgumentException", "runJob"))
        required, problem = required_artifacts(run)
        if problem is not None:
            return TaskResult.fail(exception=task_exception(problem, "IllegalStateException",
                                                            "runJob"))
        name = str(ctx.get("account") or ctx.get("credentials") or "")
        accounts = run.services.accounts
        account = accounts.kube(name)
        if account is None:
            names = ",".join(sorted(accounts.names, reverse=True))
            return TaskResult.fail(exception=retrofit_error(
                status=400, error="Bad Request",
                errors=[f"credentials not found (name: {name}, names: {names})"],
                url=_ops_url(run.execution.id, run.stage.id), operation="runJob"))
        kato_id = str(uuid.uuid4())
        run.stage.scratch["kato"] = run.executor.spawn(run.execution, self._kato_run(
            run, account, jmap(manifests[0]), required, optional_artifacts(run), kato_id))
        return TaskResult.ok({"notification.type": "runjob", "kato.result.expected": False,
                              "kato.last.task.id": {"id": kato_id},
                              "deploy.account.name": name})

    async def _kato_run(self, run: StageRun, account: Any, manifest: dict[str, Any],
                        required: list[dict[str, Any]], optional: list[Any],
                        kato_id: str) -> dict[str, Any]:
        """Clouddriver ``KubernetesRunJobOperation`` -> ``KubernetesDeployManifestOperation``."""
        ctx = run.context
        history: list[tuple[str, str]] = run.stage.scratch.setdefault("kato_history", [])
        history += [("ORCHESTRATION", "Initializing Orchestration Task"),
                    ("ORCHESTRATION", "Processing op: KubernetesRunJobOperation"),
                    ("RUN_KUBERNETES_JOB", "Running Kubernetes job...")]
        fail = DeployManifestStage._kato_failed
        if manifest.get("kind") != "Job":
            return fail(kato_id, history, "Only kind of Job is accepted for the Run Job "
                        "operation.", prefix="", exception="IllegalArgumentException")
        meta = manifest.setdefault("metadata", {})
        if ctx.get("namespace"):
            meta["namespace"] = str(ctx["namespace"])
        namespace = str(meta.get("namespace") or run.services.default_namespace(account))
        meta["namespace"] = namespace
        generate = not meta.get("name") and bool(meta.get("generateName"))
        # recorded for both named and generateName Jobs (features/run-job)
        ann = dict(meta.get("annotations") or {})
        ann["strategy.spinnaker.io/recreate"] = "true"
        meta["annotations"] = ann
        kind = spinnaker_kind(manifest)
        title = f"{kind} {meta.get('name')}" if not generate else f"{kind} null"
        D = "DEPLOY_KUBERNETES_MANIFEST"
        history += [(D, "Beginning deployment of manifest..."),
                    (D, f"Swapping out artifacts in {title} from context..."),
                    (D, f"Finding deployer for {kind}...")]
        context = [a for a in optional if isinstance(a, Mapping)] + required
        manifest, bound = replace_artifacts(manifest, context, namespace, account.name)
        history.append((D, "Checking if all requested artifacts were bound..."))
        unbound = unbound_required(required, bound)
        if unbound is not None:
            return fail(kato_id, history, unbound, prefix="",
                        exception="IllegalArgumentException")
        history += [(D, "Sorting manifests by priority..."), (D, f"Deploy order is: {title}"),
                    (D, f"Finding deployer for {kind}..."),
                    (D, f"Annotating manifest {title} with artifact, relationships & "
                        "moniker...")]
        app = str(ctx.get("application") or run.execution.application)
        base = str(manifest["metadata"].get("name") or "null")
        annotate(manifest, app=app, kind=kind, base_name=base, namespace=namespace,
                 version="", sequence=None)
        if generate:
            # the artifact has no name: no name annotation, cluster "job null" (recorded)
            template = (manifest.get("spec") or {}).get("template") or {}
            for m in (manifest["metadata"], template.get("metadata") or {}):
                m.get("annotations", {}).pop("artifact.spinnaker.io/name", None)
        history += [(D, f"Swapping out artifacts in {title} from other deployments..."),
                    (D, f"Submitting manifest {title} to kubernetes master...")]
        deployer = run.services.deployer
        await run.timing.sleep(run.timing.apply_manifest)
        try:
            with run.timing.io():
                if generate:
                    result = await deployer.create(account, manifest)
                else:
                    await deployer.delete(account, "Job", str(manifest.get("apiVersion")),
                                          base, namespace)
                    result = await deployer.apply(account, manifest)
        except DeployError as exc:
            return fail(kato_id, history, exc.text)
        live = result.live
        job_name = str((live.get("metadata") or {}).get("name"))
        item = Prepared(live, job_name, kind, "", namespace, manifest)
        run.services.record_applied(run.execution, run.stage, account.name, item,
                                    created_namespace=False)
        created = item.created_artifact(account.name)
        if generate:  # ArtifactConverter: name and reference from metadata.name (unset)
            created.pop("name", None)
            created.pop("reference", None)
        history += [("DEPLOY_KUBERNETES_MANIFEST", "Deploy manifest task completed "
                     "successfully."), ("ORCHESTRATION", "Orchestration completed.")]
        names = {namespace: [f"job {job_name}"]}
        result_object = {"createdArtifacts": [created],
                         "manifests": [to_floats(live)], "manifestNamesByNamespace": names,
                         "boundArtifacts": bound, "deployedNamesByLocation": names}
        return {"ok": True, "job": (account, namespace, job_name), "kato": {
            "resultObjects": [result_object], "id": kato_id,
            "history": [{"phase": p, "status": s} for p, s in history],
            "status": {"retryable": False, "completed": True, "failed": False}}}

    async def _monitor(self, run: StageRun, task: Task) -> TaskResult:
        result = await DeployManifestStage()._monitor(run, task)
        outcome = run.stage.scratch.get("deploy") or {}
        if result.status == "SUCCEEDED":
            names = ((outcome.get("kato") or {}).get("resultObjects") or [{}])[0].get(
                "deployedNamesByLocation") or {}
            result.context["deploy.jobs"] = names
        return result

    async def _promote(self, run: StageRun, task: Task) -> TaskResult:
        """PromoteManifestKatoOutputsTask; the created artifacts also become ``artifacts``
        (recorded for runJob, which has no bindProducedArtifacts)."""
        result = await DeployManifestStage()._promote(run, task)
        created = list(result.context.get("outputs.createdArtifacts") or [])
        result.context["artifacts"] = created
        result.outputs["artifacts"] = created
        return result

    # ------------------------------------------------------------- the waiting

    async def _wait(self, run: StageRun, task: Task) -> TaskResult:
        outcome = run.stage.scratch.get("deploy") or {}
        if not outcome.get("job"):
            return TaskResult.fail(exception=task_exception(
                "No jobs in stage context.", "IllegalStateException", task.name))
        account, namespace, name = outcome["job"]
        deployer = run.services.deployer
        while True:
            try:
                with run.timing.io():
                    job = await deployer.get(account, "Job", "batch/v1", name, namespace)
                    pods = [p for p in await deployer.list(account, "Pod", "v1", namespace)
                            if _owned_by(p, job)] if job else []
            except DeployError as exc:
                return TaskResult.fail(exception=task_exception(
                    exc.text.strip(), "RetrofitError", task.name))
            if job is None:
                # collectJob is retried 6 times 5 s apart, then Clouddriver's 404
                # (features/run-job/ttl-seconds-after-finished-0)
                missing = run.stage.scratch.get("job_missing", 0) + 1
                run.stage.scratch["job_missing"] = missing
                if missing < 7:
                    await run.sleep(5.0)
                    continue
                app = str((run.context.get("moniker") or {}).get("app") or
                          run.context.get("application") or run.execution.application)
                msg = (f"Job not found (account: {account.name}, location: {namespace}, "
                       f"id: job {name})")
                return TaskResult.fail(exception=retrofit_error(
                    status=404, error="Not Found", errors=[msg],
                    url=f"{CLOUDDRIVER}/applications/{app}/jobs/{account.name}/{namespace}/"
                        f"job%20{name}", operation=task.name))
            status = job_status(job, account.name, pods)
            state = status["jobState"]
            values: dict[str, Any] = {"jobStatus": status,
                                      "completionDetails": status["completionDetails"]}
            if state in ("Succeeded", "Failed"):
                break
            run.update(values)
            await run.sleep(run.timing.job_poll)
        container = run.context.get("propertyFile")
        if container:
            try:
                with run.timing.io():
                    text = await deployer.job_logs(account, namespace, name, str(container))
                props = parse_properties(text)
            except (DeployError, ValueError):
                props = {}
            if not props:
                why = " (this may be because the job failed)" if state == "Failed" else ""
                return TaskResult.fail(values, exception=task_exception(
                    f"Expected properties file {container} but it was either missing, empty "
                    f"or contained invalid syntax{why}", "ConfigurationException", task.name))
            values.update(props)
            values["propertyFileContents"] = props
        if state == "Succeeded":
            return TaskResult.ok(values, values)
        result = TaskResult.fail(values)
        result.outputs = dict(values)
        return result

    async def _bind(self, run: StageRun, task: Task) -> TaskResult:
        expected = [e for e in run.context.get("expectedArtifacts") or []
                    if isinstance(e, Mapping)]
        produced = [a for a in run.context.get("outputs.createdArtifacts") or []
                    if isinstance(a, Mapping)]
        resolved, missing = bind_expected(expected, produced)
        if missing:
            return TaskResult.fail(exception=task_exception(
                "; ".join(f"Unmatched expected artifact {m}" for m in missing),
                "IllegalStateException", task.name))
        values = {"resolvedExpectedArtifacts": resolved, "artifacts": produced}
        return TaskResult.ok(values, values)

    async def _consume(self, run: StageRun, task: Task) -> TaskResult:
        """``ConsumeArtifactTask``: the bound artifact's content, a JSON object, becomes the
        stage outputs (nulls dropped)."""
        ctx = run.context
        aid = str(ctx.get("consumeArtifactId") or "")
        bound = resolved_expected(run.execution, [run.stage] + run.executor.ancestors(
            run.execution, run.stage), aid)
        if bound is None:
            return TaskResult.fail(exception=task_exception(
                f"No artifact could be bound to '{aid}'", "IllegalArgumentException",
                task.name))
        artifact = with_account(bound, ctx.get("consumeArtifactAccount"))
        try:
            with run.timing.io():
                text = await run.services.artifacts.fetch(artifact)
        except ArtifactError:
            return TaskResult.fail(exception=task_exception(
                "Failed to fetch artifact.", "IllegalStateException", task.name))
        try:
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("not a JSON object")
        except ValueError as exc:
            return TaskResult.fail(exception=task_exception(
                f"Failed to deserialize artifact as JSON: {exc}", "IllegalStateException",
                task.name))
        outputs = {k: v for k, v in parsed.items() if v is not None}
        return TaskResult(status="SUCCEEDED", outputs=outputs)


def _owned_by(pod: Mapping[str, Any], job: Mapping[str, Any] | None) -> bool:
    """The Job's ``spec.selector.matchLabels`` select its pods (``collectJob``)."""
    if not job:
        return False
    want = (((job.get("spec") or {}).get("selector") or {}).get("matchLabels") or {})
    labels = (pod.get("metadata") or {}).get("labels") or {}
    return bool(want) and all(labels.get(k) == v for k, v in want.items())


class RunJobManifestStage(RunJobStage):
    """``runJobManifest``: Deck's type for "Run Job (Manifest)", resolved through its
    ``alias: runJob`` (a stage without the alias fails at start, as in Orca)."""

    type = "runJobManifest"


__all__ = ["RunJobManifestStage", "RunJobStage", "job_state", "parse_properties"]
