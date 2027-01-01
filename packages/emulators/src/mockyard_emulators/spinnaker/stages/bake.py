"""``bakeManifest`` with ``templateRenderer: KUSTOMIZE``: Orca's ``createBake`` asks Rosco
(``POST /api/v2/manifest/bake/KUSTOMIZE``), Rosco has Clouddriver fetch the ``git/repo``
input artifact (``PUT /artifacts/fetch/``, a tarball of the repository at ``version``), runs
``kustomize build`` on the directory of ``kustomizeFilePath`` and answers with an
``embedded/base64`` artifact; ``bindProducedArtifacts`` binds it to the stage's
``expectedArtifacts`` (``resolvedExpectedArtifacts``), which a later deployManifest names by
``manifestArtifactId``.

Recordings: ``stages/bake-manifest/`` (``rosco-requests.json``,
``rosco-clouddriver-requests.json``, run-final.json): base, overlay (namespace, commonLabels,
commonAnnotations), broken kustomization and missing path (Rosco 500 ``Bake failed: Error:
<kustomize stderr>`` in a ``RetrofitError``). ``overlay-first-bake-timeout`` is a capture
artefact (kustomize under QEMU took longer than Orca's 20 s read timeout to Rosco); the
emulator bakes such overlays normally and fails with the recorded ``NETWORK timeout`` only if
the configured bake time exceeds ``timing.bake_read_timeout``.

The emulator runs a real kustomize (``KustomizeRunner``): Rosco 1.25.4 bundled v3.8.5
(stages/versions/service-runtime-info.json); kustomize v5 renders the recorded
kustomizations identically (docs/FIDELITY.md), error texts differ by version.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from mockyard_emulators.spinnaker.artifacts import ArtifactError, resolved_expected, with_account
from mockyard_emulators.spinnaker.model import Task, now_ms
from mockyard_emulators.spinnaker.stages import StageRun, StageType, TaskDef, TaskResult

ROSCO = "http://spin-rosco.spinnaker.svc.cluster.local:8087"
CREATE = TaskDef("createBake",
                 "com.netflix.spinnaker.orca.bakery.tasks.manifests.CreateBakeManifestTask")
BIND = TaskDef("bindProducedArtifacts",
               "com.netflix.spinnaker.orca.pipeline.tasks.artifacts.BindProducedArtifactsTask")


class KustomizeRunner(Protocol):
    async def build(self, directory: Path) -> tuple[int, str, str]:
        """``kustomize build <directory>``: (exit code, stdout, stderr)."""
        ...


class BinaryKustomize:
    """A kustomize binary (``config.kustomize``, ``$MOCKYARD_KUSTOMIZE``, ``kustomize`` on
    PATH) or, failing those, ``kubectl kustomize``."""

    def __init__(self, binary: str | None = None, *, timeout: float = 120.0) -> None:
        self.timeout = timeout
        chosen = binary or os.environ.get("MOCKYARD_KUSTOMIZE") or shutil.which("kustomize")
        if chosen:
            self.command = [chosen, "build"]
        else:
            kubectl = os.environ.get("MOCKYARD_KUBECTL") or shutil.which("kubectl") or "kubectl"
            self.command = [kubectl, "kustomize"]

    async def build(self, directory: Path) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *self.command, str(directory), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return 1, "", f"Error: kustomize timed out after {self.timeout:g}s\n"
        return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def _warnings_only(stderr: str) -> str:
    """kustomize v5 prints deprecation warnings (``# Warning: ...``) that v3 did not."""
    return "".join(line for line in stderr.splitlines(keepends=True)
                   if not line.startswith("# Warning:"))


def rosco_error(message: str) -> dict[str, Any]:
    """Orca's RetrofitError for Rosco's 500 (stages/bake-manifest/broken-kustomization)."""
    body = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000+00:00", time.gmtime()),
            "status": 500, "error": "Internal Server Error", "message": message}
    return {
        "exceptionType": "RetrofitError", "shouldRetry": False,
        "details": {"responseBody": json.dumps(body, separators=(",", ":")), "kind": "HTTP",
                    "error": "Internal Server Error", "errors": [message],
                    "url": f"{ROSCO}/api/v2/manifest/bake/KUSTOMIZE", "status": 500},
        "operation": "createBake", "timestamp": now_ms()}


def bind_expected(expected: list[Mapping[str, Any]], produced: list[Mapping[str, Any]]
                  ) -> tuple[list[dict[str, Any]], list[str]]:
    """BindProducedArtifactsTask: each expected artifact bound to the first produced one
    matching its ``matchArtifact`` (type and name; ``*`` and regexes not modelled)."""
    resolved, missing = [], []
    for exp in expected:
        match = dict(exp.get("matchArtifact") or {})
        found = next((a for a in produced
                      if all(match.get(k) in (None, "", a.get(k)) for k in ("type", "name"))),
                     None)
        if found is None:
            missing.append(str(exp.get("displayName") or exp.get("id")))
            continue
        # kork ExpectedArtifact: customKind/metadata always there, defaultArtifact only
        # when configured (features/expected-artifacts/bake-input-artifact-by-id).
        entry: dict[str, Any] = {
            "usePriorArtifact": bool(exp.get("usePriorArtifact", False)),
            "useDefaultArtifact": bool(exp.get("useDefaultArtifact", False))}
        if isinstance(exp.get("defaultArtifact"), Mapping):
            entry["defaultArtifact"] = {"customKind": False, "metadata": {}, **{
                k: v for k, v in exp["defaultArtifact"].items() if v is not None}}
        entry.update({"id": exp.get("id"), "boundArtifact": dict(found),
                      "matchArtifact": {"customKind": False, "metadata": {}, **match}})
        resolved.append(entry)
    return resolved, missing


class BakeManifestStage(StageType):
    type = "bakeManifest"
    task_defs = (CREATE, BIND)
    supported_keys = frozenset({"templateRenderer", "inputArtifact", "inputArtifacts",
                                "kustomizeFilePath", "outputName", "outputArtifactName",
                                "expectedArtifacts", "overrides", "namespace", "notifications",
                                "stageEnabled", "failPipeline", "continuePipeline",
                                "completeOtherBranchesThenFail", "failOnFailedExpressions",
                                "comments", "cloudProvider"})

    def check(self, stage: Mapping[str, Any]) -> list[str]:
        problems = []
        renderer = str(stage.get("templateRenderer") or "")
        if renderer.upper() != "KUSTOMIZE":
            problems.append(f"bakeManifest.templateRenderer {renderer!r} is not supported "
                            "(only KUSTOMIZE; HELM2/HELM3 have no recording)")
        holder = stage.get("inputArtifact") or {}
        art = holder.get("artifact") or {}
        if not art and holder.get("id"):
            pass  # bound at runtime (an expected artifact); must be a git/repo then
        elif str(art.get("type") or "") != "git/repo":
            problems.append("bakeManifest needs inputArtifact.artifact of type git/repo (or "
                            "inputArtifact.id naming an expected git/repo artifact)")
        if not stage.get("kustomizeFilePath"):
            problems.append("bakeManifest needs kustomizeFilePath")
        return problems

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        if task.name == "createBake":
            return await self._bake(run)
        return self._bind(run)

    async def _bake(self, run: StageRun) -> TaskResult:
        ctx = run.context
        timing = run.timing
        holder = ctx.get("inputArtifact") or {}
        artifact = dict(holder.get("artifact") or {})
        if not artifact and holder.get("id"):
            # CreateBakeManifestTask: getBoundArtifactForStage(id) + withAccount(account)
            bound = resolved_expected(run.execution, [run.stage] + run.executor.ancestors(
                run.execution, run.stage), str(holder["id"]))
            if bound is None:
                from mockyard_emulators.spinnaker.stages.deploy import task_exception

                return TaskResult.fail(exception=task_exception(
                    f"Input artifact (id: {holder.get('id')}, account: "
                    f"{holder.get('account')}) could not be found in execution "
                    f"({run.execution.id}).", "IllegalArgumentException", "createBake"))
            artifact = with_account(bound, holder.get("account"))
            if str(artifact.get("type") or "") != "git/repo":
                return TaskResult.fail(exception=rosco_error(
                    f"Bake failed: the emulator bakes git/repo inputs only, not "
                    f"{artifact.get('type')!r}"))
        account = run.services.accounts.artifact(str(holder.get("account") or
                                                     artifact.get("artifactAccount") or ""))
        output = str(ctx.get("outputArtifactName") or ctx.get("outputName") or "")
        path = str(ctx.get("kustomizeFilePath") or "")
        request = {"templateRenderer": "KUSTOMIZE", "outputName": ctx.get("outputName"),
                   "outputArtifactName": output,
                   "inputArtifact": {"type": artifact.get("type"), "customKind": False,
                                     "name": artifact.get("name"),
                                     "version": artifact.get("version"),
                                     "reference": artifact.get("reference"), "metadata": {},
                                     "artifactAccount": artifact.get("artifactAccount")},
                   "kustomizeFilePath": path}
        run.services.journal("spinnaker.rosco.bake", run.execution, run.stage,
                             {"request": request})
        started = timing.now()
        try:
            with timing.io():
                tree = await run.services.git_repos.checkout(artifact, account)
        except ArtifactError as exc:
            return TaskResult.fail(exception=rosco_error(f"Bake failed: {exc}"))
        rel = Path(path).parent
        directory = (tree / rel).resolve()
        with timing.io():
            code, out, err = await run.services.kustomize.build(directory)
        await run.sleep(max(timing.bake - (timing.now() - started), 0.0))
        if timing.bake > timing.bake_read_timeout:
            return TaskResult.fail(exception={
                "exceptionType": "RetrofitError", "shouldRetry": False,
                "details": {"kind": "NETWORK", "error": "timeout", "errors": []},
                "operation": "createBake", "timestamp": now_ms()})
        if code != 0:
            # Rosco works in /tmp/rosco-<n>; the message names that path.
            n = int(hashlib.sha256(str(tree).encode()).hexdigest()[:15], 16)
            text = _warnings_only(err).replace(str(tree.resolve()), f"/tmp/rosco-{n}")
            text = text.replace(str(tree), f"/tmp/rosco-{n}")
            if text.startswith("error: "):
                text = "Error: " + text[len("error: "):]  # kubectl kustomize's prefix
            return TaskResult.fail(exception=rosco_error(f"Bake failed: {text}"))
        baked = {"customKind": False,
                 "reference": base64.b64encode(out.encode()).decode(),
                 "metadata": {}, "name": output, "type": "embedded/base64"}
        values = {"artifacts": [baked], "cloudProvider": "kubernetes"}
        return TaskResult.ok(values, values)

    def _bind(self, run: StageRun) -> TaskResult:
        expected = [e for e in run.context.get("expectedArtifacts") or []
                    if isinstance(e, Mapping)]
        produced = [a for a in run.context.get("artifacts") or [] if isinstance(a, Mapping)]
        resolved, missing = bind_expected(expected, produced)
        if missing:
            return TaskResult.fail(exception={"details": {
                "error": "Unexpected Task Failure",
                "errors": [f"Unmatched expected artifact {m}" for m in missing]}})
        values = {"resolvedExpectedArtifacts": resolved}
        return TaskResult.ok(values, values)
