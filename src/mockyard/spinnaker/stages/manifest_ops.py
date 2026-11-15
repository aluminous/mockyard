"""``patchManifest``, ``deleteManifest`` and ``findArtifactsFromResource``: Clouddriver
operations on objects that already exist, through the :class:`Deployer`.

Recordings: ``stages/patch-manifest/`` (strategic/merge/json bodies, a map body, a body from
an artifact, ``record`` true/false, missing object, invalid JSON-patch path),
``stages/delete-manifest/`` (static, absent object, label selectors, dynamic ``newest``) and
``stages/find-artifacts-from-resource/`` (a Deployment's image and ConfigMap, a ConfigMap
without artifacts, dynamic mode, the Clouddriver 404). Task lists, context and outputs per
task, Kato task records and error shapes follow them; FIDELITY.md has one row per point.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

import yaml

from mockyard.spinnaker.artifacts import ArtifactError
from mockyard.spinnaker.deployer import DeployError
from mockyard.spinnaker.manifests import CORE_GROUPS, to_floats
from mockyard.spinnaker.model import Task, java_hash_order, jmap
from mockyard.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult
from mockyard.spinnaker.stages.deploy import (
    CLOUDDRIVER,
    P,
    _ops_url,
    parse_manifests,
    retrofit_error,
)

CLOUDDRIVER_KUBECONFIG = "/opt/spinnaker/kubeconfig/config"
"""The kubeconfig path Clouddriver's kubectl ran with in the capture (the
``kubernetes.io/change-cause`` text names it)."""

RESOLVE_TARGET = TaskDef("resolveTargetManifest", f"{P}.manifest.ResolveTargetManifestTask")
PROMOTE = TaskDef("promoteOutputs", f"{P}.manifest.PromoteManifestKatoOutputsTask")
STABILIZE = TaskDef("waitForManifestToStabilize", f"{P}.manifest.WaitForManifestStableTask")
BIND = TaskDef("bindProducedArtifacts",
               "com.netflix.spinnaker.orca.pipeline.tasks.artifacts.BindProducedArtifactsTask")
COMMON_KEYS = frozenset({"account", "cloudProvider", "app", "mode", "location", "manifestName",
                         "cluster", "criteria", "kind", "moniker", "notifications",
                         "stageEnabled", "failPipeline", "continuePipeline",
                         "completeOtherBranchesThenFail", "failOnFailedExpressions",
                         "comments", "credentials"})
CRITERIA = ("newest", "second_newest", "oldest")


# ---------------------------------------------------------------------------- helpers


def split_manifest_name(text: str) -> tuple[str, str, str, str]:
    """``deployment golden-web`` -> (``deployment``, ``Deployment``, apiVersion hint,
    ``golden-web``); ``Rollout.argoproj.io x`` -> (..., ``Rollout``, ``argoproj.io/v1``, x)."""
    skind, _, name = str(text).strip().partition(" ")
    if "." in skind:
        kind, _, group = skind.partition(".")
        return skind, kind, f"{group}/v1", name.strip()
    kind = skind[:1].upper() + skind[1:]
    api = "apps/v1" if kind in ("Deployment", "ReplicaSet", "StatefulSet", "DaemonSet") \
        else "v1"
    return skind, kind, api, name.strip()


def spinnaker_kind_of(kind: str, api_version: str) -> str:
    group = api_version.split("/", 1)[0] if "/" in api_version else ""
    if group in CORE_GROUPS:
        return kind[:1].lower() + kind[1:]
    return f"{kind}.{group}"


def image_artifact(image: str) -> dict[str, Any]:
    """Clouddriver's docker/image artifact: name without tag or digest."""
    name = image.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name = name[: len(name) - len(last)] + last.split(":", 1)[0]
    return {"customKind": False, "reference": image, "metadata": {}, "name": name,
            "type": "docker/image"}


def find_artifacts(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Clouddriver ``ArtifactReplacer.findAll`` for the replacers of the Kubernetes provider,
    in their order: images, then ConfigMaps/Secrets from volumes, env ``valueFrom`` and
    ``envFrom`` (stages/find-artifacts-from-resource/static-and-dynamic: Deployment ->
    ``docker/image`` then ``kubernetes/configMap``; a ConfigMap -> none)."""
    from mockyard.spinnaker.manifests import pod_template

    spec = (pod_template(manifest) or {}).get("spec")
    if manifest.get("kind") == "Pod":
        spec = manifest.get("spec")
    if not isinstance(spec, Mapping):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(art: dict[str, Any]) -> None:
        key = (art["type"], art["reference"])
        if key not in seen:
            seen.add(key)
            out.append(art)

    def ref(kind: str, name: Any) -> None:
        if name:
            add({"customKind": False, "reference": str(name), "metadata": {},
                 "name": str(name), "type": f"kubernetes/{kind}"})

    containers = [c for g in ("containers", "initContainers") for c in spec.get(g) or []
                  if isinstance(c, Mapping)]
    for c in containers:
        if c.get("image"):
            add(image_artifact(str(c["image"])))
    vols = [v for v in spec.get("volumes") or [] if isinstance(v, Mapping)]
    for v in vols:
        ref("configMap", (v.get("configMap") or {}).get("name"))
    for v in vols:
        ref("secret", (v.get("secret") or {}).get("secretName"))
    for v in vols:
        for src in (v.get("projected") or {}).get("sources") or []:
            ref("configMap", ((src or {}).get("configMap") or {}).get("name"))
            ref("secret", ((src or {}).get("secret") or {}).get("name"))
    for c in containers:
        for env in c.get("env") or []:
            vf = (env or {}).get("valueFrom") or {}
            ref("configMap", (vf.get("configMapKeyRef") or {}).get("name"))
            ref("secret", (vf.get("secretKeyRef") or {}).get("name"))
    for c in containers:
        for src in c.get("envFrom") or []:
            ref("configMap", ((src or {}).get("configMapRef") or {}).get("name"))
            ref("secret", ((src or {}).get("secretRef") or {}).get("name"))
    return out


def selector_matches(labels: Mapping[str, Any], selectors: list[Mapping[str, Any]]) -> bool:
    """``labelSelectors.selectors[]`` (Deck's kinds EQUALS, NOT_EQUALS, CONTAINS,
    NOT_CONTAINS, EXISTS, NOT_EXISTS); all must hold."""
    for sel in selectors:
        key, values = str(sel.get("key")), [str(v) for v in sel.get("values") or []]
        kind = str(sel.get("kind") or "EQUALS").upper()
        have = labels.get(key)
        ok = {"EQUALS": have is not None and str(have) in values[:1],
              "NOT_EQUALS": have is None or str(have) not in values[:1],
              "CONTAINS": have is not None and str(have) in values,
              "NOT_CONTAINS": have is None or str(have) not in values,
              "EXISTS": have is not None, "NOT_EXISTS": have is None}.get(kind, False)
        if not ok:
            return False
    return True


def _kato_record(kato_id: str, history: list[tuple[str, str]], result: Mapping[str, Any]
                 ) -> dict[str, Any]:
    return {"resultObjects": [dict(result)], "id": kato_id,
            "history": [{"phase": p, "status": s} for p, s in history],
            "status": {"retryable": False, "completed": True, "failed": False}}


def _kato_failed(kato_id: str, history: list[tuple[str, str]], operation: str, verb: str,
                 text: str) -> dict[str, Any]:
    message = f"{verb} failed: {text}"
    exc = {"cause": message, "details": [{"message": message}], "message": message,
           "type": "EXCEPTION", "operation": operation}
    history = history + [("ORCHESTRATION", f"Orchestration failed: {operation} | "
                          f"KubectlException: [{message}]")]
    return {"ok": False, "kato": {
        "exception": exc, "resultObjects": [dict(exc)], "id": kato_id,
        "history": [{"phase": p, "status": s} for p, s in history],
        "status": {"retryable": False, "completed": True, "failed": True}}}


class ManifestOperationStage(StageType):
    """Shared tasks: target resolution, the Kato monitor, promoteOutputs."""

    def _account(self, run: StageRun) -> tuple[Any, TaskResult | None]:
        accounts = run.services.accounts
        name = str(run.context.get("account") or run.context.get("credentials") or "")
        account = accounts.kube(name)
        if account is None:
            names = ",".join(sorted(accounts.names, reverse=True))
            return None, TaskResult.fail(exception=retrofit_error(
                status=400, error="Bad Request",
                errors=[f"credentials not found (name: {name}, names: {names})"],
                url=_ops_url(run.execution.id, run.stage.id), operation=self.op_task))
        return account, None

    op_task = ""

    async def _resolve_target(self, run: StageRun, task: Task) -> TaskResult:
        """ResolveTargetManifestTask: ``mode: dynamic`` picks one object of ``cluster`` by
        ``criteria`` (``newest``: highest ``moniker.spinnaker.io/sequence``, else latest
        creationTimestamp) and publishes its ``manifestName``."""
        await run.sleep(0.15)
        ctx = run.context
        if ctx.get("mode") != "dynamic":
            return TaskResult.ok()
        account, failure = self._account(run)
        if failure is not None:
            return failure
        cluster = str(ctx.get("cluster") or "")
        skind, kind, api, _ = split_manifest_name(f"{ctx.get('kind') or cluster.split(' ')[0]}"
                                                  " x")
        with run.timing.io():
            found = await run.services.deployer.list(account, kind, api,
                                                     str(ctx.get("location") or ""))
        members = [o for o in found if ((o.get("metadata") or {}).get("annotations") or {}).get(
            "moniker.spinnaker.io/cluster") == cluster]

        def age(o: Mapping[str, Any]) -> tuple[int, str]:
            from mockyard.spinnaker.manifests import sequence_of

            seq = sequence_of(o)
            return (seq if seq is not None else -1,
                    str((o.get("metadata") or {}).get("creationTimestamp") or ""))

        members.sort(key=age)
        criteria = str(ctx.get("criteria") or "newest")
        pick = {"newest": -1, "second_newest": -2, "oldest": 0}.get(criteria, -1)
        if not members or len(members) < abs(pick) + (0 if pick < 0 else 1):
            return TaskResult.fail(exception=retrofit_error(
                status=404, error="Not Found",
                errors=[f"No manifest found in cluster {cluster} matching {criteria}"],
                url=f"{CLOUDDRIVER}/manifests/{account.name}/{ctx.get('location')}/"
                    f"{quote(cluster)}/dynamic/{criteria}", operation="resolveTargetManifest"))
        name = f"{skind} {(members[pick].get('metadata') or {}).get('name')}"
        return TaskResult.ok({"manifestName": name}, {"manifestName": name})

    async def _monitor(self, run: StageRun, task: Task) -> TaskResult:
        """MonitorKatoTask (as deployManifest's): the operation's record when it completes."""
        job = run.stage.scratch.get("kato")
        await run.sleep(0.06)
        while job is not None and not job.done():
            await run.sleep(run.timing.kato_poll)
        outcome = await job if job is not None else {"ok": False, "kato": {}}
        run.stage.scratch["outcome"] = outcome
        values: dict[str, Any] = {"kato.tasks": [outcome["kato"]],
                                  "kato.task.terminalRetryCount": 0,
                                  "kato.task.firstNotFoundRetry": -1,
                                  "kato.task.notFoundRetryCount": 0}
        if not outcome["ok"]:
            values["kato.task.lastStatus"] = "TERMINAL"
            return TaskResult.fail(values)
        values["kato.task.lastStatus"] = "SUCCEEDED"
        values["deploy.server.groups"] = {}
        return TaskResult.ok(values)

    def _start_kato(self, run: StageRun, coro: Any) -> TaskResult:
        kato_id = str(uuid.uuid4())
        run.stage.scratch["kato_id"] = kato_id
        run.stage.scratch["kato"] = run.executor.spawn(run.execution, coro(kato_id))
        return TaskResult.ok({"kato.result.expected": True, "kato.last.task.id": {"id": kato_id},
                              "deploy.account.name": str(run.context.get("account") or "")})

    async def _promote(self, run: StageRun, task: Task, *, with_artifacts: bool = False
                       ) -> TaskResult:
        result = ((run.stage.scratch.get("outcome") or {}).get("kato") or {}).get(
            "resultObjects") or [{}]
        r = result[0]
        values = {"outputs.createdArtifacts": r.get("createdArtifacts", []),
                  "outputs.manifestNamesByNamespace": r.get("manifestNamesByNamespace", {}),
                  "outputs.boundArtifacts": r.get("boundArtifacts", []),
                  "outputs.manifests": r.get("manifests", [])}
        if with_artifacts:
            values["artifacts"] = list(r.get("createdArtifacts", []))
        return TaskResult.ok(values, values)


# ------------------------------------------------------------------------------ patch


class PatchManifestStage(ManifestOperationStage):
    type = "patchManifest"
    op_task = "patchManifest"
    task_defs = (RESOLVE_TARGET,
                 TaskDef("resolvePatchSourceManifest",
                         f"{P}.manifest.ResolvePatchSourceManifestTask"),
                 TaskDef("patchManifest", f"{P}.manifest.PatchManifestTask"),
                 TaskDef("monitorPatch", f"{P}.MonitorKatoTask"),
                 PROMOTE, STABILIZE, BIND)
    supported_keys = COMMON_KEYS | {"source", "patchBody", "options", "manifestArtifact",
                                    "manifestArtifactAccount", "manifestArtifactId",
                                    "requiredArtifacts", "requiredArtifactIds",
                                    "skipExpressionEvaluation"}

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        strategy = (stage.get("options") or {}).get("mergeStrategy", "strategic")
        if strategy not in ("strategic", "merge", "json"):
            problems.append(f"patchManifest.options.mergeStrategy {strategy!r} is not "
                            "supported")
        if stage.get("source", "text") == "artifact":
            art = stage.get("manifestArtifact") or {}
            if not art and not stage.get("manifestArtifactId"):
                problems.append("patchManifest with source artifact needs manifestArtifact "
                                "or manifestArtifactId")
            elif str(art.get("type")) not in ("http/file", "github/file", "embedded/base64"):
                problems.append(f"artifact type {art.get('type')!r} is not supported")
        if stage.get("mode") == "dynamic" and stage.get("criteria", "newest") not in CRITERIA:
            problems.append(f"criteria {stage.get('criteria')!r} is not supported")
        for key in ("requiredArtifactIds", "requiredArtifacts"):
            if stage.get(key):
                problems.append(f"patchManifest.{key} is not supported")
        return problems

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        handler = {"resolveTargetManifest": self._resolve_target,
                   "resolvePatchSourceManifest": self._resolve_source,
                   "patchManifest": self._patch, "monitorPatch": self._monitor,
                   "promoteOutputs": self._promote,
                   "waitForManifestToStabilize": self._stabilize,
                   "bindProducedArtifacts": self._bind}[task.name]
        return await handler(run, task)

    async def _resolve_source(self, run: StageRun, task: Task) -> TaskResult:
        """ResolvePatchSourceManifestTask: ``manifests`` = the body (a map wrapped in a list)
        or the artifact's documents; ``allArtifacts`` = artifacts of upstream stages."""
        await run.sleep(0.15)
        ctx = run.context
        if ctx.get("source", "text") == "artifact":
            artifact = dict(ctx.get("manifestArtifact") or {})
            if not artifact and ctx.get("manifestArtifactId"):
                from mockyard.spinnaker.artifacts import resolved_expected

                bound = resolved_expected(run.execution,
                                          run.executor.ancestors(run.execution, run.stage),
                                          str(ctx["manifestArtifactId"]))
                if bound is None:
                    return TaskResult.fail(exception=retrofit_error(
                        status=500, error="Internal Server Error",
                        errors=["No artifact could be bound to "
                                f"'{ctx['manifestArtifactId']}'"],
                        url=f"{CLOUDDRIVER}/artifacts/fetch/",
                        operation="resolvePatchSourceManifest"))
                artifact = bound
            try:
                with run.timing.io():
                    text = await run.services.artifacts.fetch(
                        artifact, ctx.get("manifestArtifactAccount"))
                manifests = parse_manifests(text)
            except (ArtifactError, yaml.YAMLError) as exc:
                return TaskResult.fail(exception=retrofit_error(
                    status=500, error="Internal Server Error", errors=[str(exc)],
                    url=f"{CLOUDDRIVER}/artifacts/fetch/",
                    operation="resolvePatchSourceManifest"))
            if not str(ctx.get("skipExpressionEvaluation")).lower() == "true":
                evaluated = run.executor.evaluate_for_stage(run.execution, run.stage,
                                                            manifests)
                manifests = evaluated.value
                run.executor.merge_summary(run.stage, evaluated.summary)
        else:
            body = ctx.get("patchBody")
            manifests = list(body) if isinstance(body, list) else [body]
        manifests = [jmap(m) if isinstance(m, Mapping) else m for m in manifests]
        everything: list[Any] = []
        for ancestor in run.executor.ancestors(run.execution, run.stage):
            everything += list(ancestor.outputs.get("artifacts") or [])
        everything += list(run.execution.trigger.get("artifacts") or [])
        values = {"manifests": manifests, "requiredArtifacts": [], "allArtifacts": everything}
        return TaskResult.ok(values, values)

    async def _patch(self, run: StageRun, task: Task) -> TaskResult:
        account, failure = self._account(run)
        if failure is not None:
            return failure
        await run.sleep(0.5)
        return self._start_kato(run, lambda kato_id: self._kato_patch(run, account, kato_id))

    async def _kato_patch(self, run: StageRun, account: Any, kato_id: str) -> dict[str, Any]:
        ctx = run.context
        options = ctx.get("options") or {}
        patch_type = str(options.get("mergeStrategy") or "strategic")
        manifests = list(ctx.get("manifests") or [])
        body: Any = manifests if patch_type == "json" else (manifests[0] if manifests else {})
        skind, kind, api, name = split_manifest_name(str(ctx.get("manifestName") or ""))
        ns = str(ctx.get("location") or "")
        coords = f"KubernetesCoordinates(kind={skind}, namespace={ns}, name={name})"
        op = "KubernetesPatchManifestOperation"
        history = [("ORCHESTRATION", "Initializing Orchestration Task"),
                   ("ORCHESTRATION", f"Processing op: {op}"),
                   ("PATCH_KUBERNETES_MANIFEST", "Beginning patching of manifest"),
                   ("PATCH_KUBERNETES_MANIFEST", f"Finding patch handler for {coords}...")]
        if patch_type != "json":  # a JSON patch has no artifacts to swap (recorded)
            history.append(("PATCH_KUBERNETES_MANIFEST",
                            f"Swapping out artifacts in {coords} from context..."))
        history.append(("PATCH_KUBERNETES_MANIFEST",
                        f"Submitting manifest {skind} {name} to Kubernetes master..."))
        cause = None
        if options.get("record", True) not in (False, "false"):
            flags = f"--kubeconfig={account.kubeconfig or CLOUDDRIVER_KUBECONFIG}"
            if account.context:
                flags += f" --context={account.context}"
            cause = (f"kubectl patch {skind} {name} {flags} --namespace={ns} --record=true "
                     f"--type={patch_type} --patch="
                     + json.dumps(body, separators=(",", ":"), ensure_ascii=False))
        await run.timing.sleep(run.timing.apply_manifest)
        try:
            with run.timing.io():
                live = await run.services.deployer.patch(account, kind, api, name, ns,
                                                         patch_type, body, cause)
        except DeployError as exc:
            return _kato_failed(kato_id, history, op, "Patch", exc.text)
        run.services.record_patched(run.execution, run.stage, account.name, live)
        history.append(("ORCHESTRATION", "Orchestration completed."))
        result = {"createdArtifacts": [],
                  "manifests": [{"metadata": {"name": name, "namespace": ns}, "kind": skind}],
                  "manifestNamesByNamespace": {ns: [f"{skind} {name}"]},
                  "boundArtifacts": []}
        return {"ok": True, "kato": _kato_record(kato_id, history, result), "live": live}

    async def _stabilize(self, run: StageRun, task: Task) -> TaskResult:
        await run.sleep(0.5)
        result = ((run.stage.scratch.get("outcome") or {}).get("kato") or {}).get(
            "resultObjects") or [{}]
        stable = [{"manifestName": n, "location": ns}
                  for ns, names in (result[0].get("manifestNamesByNamespace") or {}).items()
                  for n in names]
        return TaskResult.ok({"stableManifests": stable, "messages": [],
                              "failedManifests": []})

    async def _bind(self, run: StageRun, task: Task) -> TaskResult:
        artifacts = list(run.context.get("outputs.createdArtifacts") or [])
        return TaskResult.ok({"artifacts": artifacts}, {"artifacts": artifacts})


# ----------------------------------------------------------------------------- delete


class DeleteManifestStage(ManifestOperationStage):
    type = "deleteManifest"
    op_task = "deleteManifest"
    task_defs = (RESOLVE_TARGET,
                 TaskDef("deleteManifest", f"{P}.manifest.DeleteManifestTask"),
                 TaskDef("monitorDelete", f"{P}.MonitorKatoTask"),
                 PROMOTE)
    supported_keys = COMMON_KEYS | {"options", "kinds", "labelSelectors"}

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        mode = stage.get("mode", "static")
        if mode not in ("static", "label", "dynamic"):
            problems.append(f"deleteManifest.mode {mode!r} is not supported")
        if mode == "dynamic" and stage.get("criteria", "newest") not in CRITERIA:
            problems.append(f"criteria {stage.get('criteria')!r} is not supported")
        return problems

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        if task.name == "promoteOutputs":
            return await self._promote(run, task, with_artifacts=True)
        handler = {"resolveTargetManifest": self._resolve_target,
                   "deleteManifest": self._delete, "monitorDelete": self._monitor}[task.name]
        return await handler(run, task)

    async def _delete(self, run: StageRun, task: Task) -> TaskResult:
        account, failure = self._account(run)
        if failure is not None:
            return failure
        await run.sleep(0.5)
        return self._start_kato(run, lambda kato_id: self._kato_delete(run, account, kato_id))

    async def _kato_delete(self, run: StageRun, account: Any, kato_id: str) -> dict[str, Any]:
        ctx = run.context
        options = ctx.get("options") or {}
        cascading = options.get("cascading", True) not in (False, "false")
        grace = options.get("gracePeriodSeconds")
        ns = str(ctx.get("location") or "")
        op = "KubernetesDeleteManifestOperation"
        history = [("ORCHESTRATION", "Initializing Orchestration Task"),
                   ("ORCHESTRATION", f"Processing op: {op}"),
                   ("DELETE_KUBERNETES_MANIFEST", "Starting delete operation...")]
        deployer = run.services.deployer
        targets: list[tuple[str, str, str, list[str] | None]] = []
        if ctx.get("mode") == "label":
            selectors = list((ctx.get("labelSelectors") or {}).get("selectors") or [])
            for skind in ctx.get("kinds") or []:
                _, kind, api, _ = split_manifest_name(f"{skind} x")
                with run.timing.io():
                    found = await deployer.list(account, kind, api, ns)
                names = [str((o.get("metadata") or {}).get("name")) for o in found
                         if selector_matches((o.get("metadata") or {}).get("labels") or {},
                                             selectors)]
                targets.append((str(skind), kind, api, names))
        else:
            skind, kind, api, name = split_manifest_name(str(ctx.get("manifestName") or ""))
            targets.append((skind, kind, api, [name]))
        deleted: list[str] = []
        await run.timing.sleep(run.timing.apply_manifest)
        for skind, kind, api, names in targets:
            history += [("DELETE_KUBERNETES_MANIFEST",
                         f"Looking up resource properties for {skind}..."),
                        ("DELETE_KUBERNETES_MANIFEST", "Calling delete operation...")]
            for name in names or []:
                try:
                    with run.timing.io():
                        gone = await deployer.delete(account, kind, api, name, ns,
                                                     cascading=cascading,
                                                     grace_period=None if grace is None
                                                     else int(grace))
                except DeployError as exc:
                    return _kato_failed(kato_id, history, op, "Delete", exc.text)
                run.services.forget_applied(account.name, kind, ns, name)
                if gone:
                    deleted.append(f"{skind} {name}")
        history.append(("ORCHESTRATION", "Orchestration completed."))
        result = {"createdArtifacts": [], "manifests": [],
                  "manifestNamesByNamespace": {ns: java_hash_order(deleted)},
                  "boundArtifacts": []}
        return {"ok": True, "kato": _kato_record(kato_id, history, result)}


# ------------------------------------------------------------------------------- find


class FindArtifactsFromResourceStage(ManifestOperationStage):
    type = "findArtifactsFromResource"
    op_task = "findArtifactsFromResource"
    task_defs = (RESOLVE_TARGET,
                 TaskDef("findArtifactsFromResource",
                         f"{P}.artifacts.FindArtifactsFromResourceTask"),
                 BIND)
    supported_keys = COMMON_KEYS

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        if stage.get("mode") == "dynamic" and stage.get("criteria", "newest") not in CRITERIA:
            return [f"criteria {stage.get('criteria')!r} is not supported"]
        return []

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        if task.name == "resolveTargetManifest":
            return await self._resolve_target(run, task)
        if task.name == "bindProducedArtifacts":
            artifacts = list(run.context.get("artifacts") or [])
            return TaskResult.ok({"artifacts": artifacts}, {"artifacts": artifacts})
        return await self._find(run, task)

    async def _find(self, run: StageRun, task: Task) -> TaskResult:
        """``GET /manifests/{account}/{location}/{name}`` on Clouddriver; a missing resource is
        retried (``lookup_retries`` x ``lookup_retry``: ~30 s recorded) and then fails with
        Clouddriver's 404."""
        account, failure = self._account(run)
        if failure is not None:
            return failure
        ctx = run.context
        skind, kind, api, name = split_manifest_name(str(ctx.get("manifestName") or ""))
        ns = str(ctx.get("location") or "")
        live = None
        for attempt in range(run.timing.lookup_retries + 1):
            if attempt:
                await run.sleep(run.timing.lookup_retry)
            await run.sleep(0.5)
            with run.timing.io():
                live = await run.services.deployer.get(account, kind, api, name, ns)
            if live is not None:
                break
        if live is None:
            message = (f"Manifest (account: {account.name}, location: {ns}, name: "
                       f"{skind} {name}) not found")
            return TaskResult.fail(exception=retrofit_error(
                status=404, error="Not Found", errors=[message], message=None,
                url=f"{CLOUDDRIVER}/manifests/{account.name}/{ns}/"
                    f"{quote(f'{skind} {name}')}?includeEvents=false",
                operation="findArtifactsFromResource"))
        if live.get("kind") == "Secret":
            live = {k: v for k, v in live.items() if k not in ("data", "stringData")}
        manifest = to_floats(live)
        artifacts = find_artifacts(live)
        values = {"manifest": manifest, "artifacts": artifacts}
        return TaskResult.ok(values, values)
