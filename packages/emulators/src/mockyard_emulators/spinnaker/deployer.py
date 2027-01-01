"""Where ``deployManifest`` puts objects: a cluster through ``kubectl`` or an in-memory record.

Both implement :class:`Deployer`. Errors are :class:`DeployError` carrying kubectl's text,
which the stage wraps as ``Deploy failed: <text>`` (``failures/deploy-namespace-missing``,
``deploy-invalid-manifest``).
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from mockyard_emulators.spinnaker.config import KubeAccount
from mockyard_emulators.spinnaker.manifests import CLUSTER_SCOPED


class DeployError(Exception):
    """``text`` is kubectl's stderr (ends with a newline, as Clouddriver passes it on)."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text if text.endswith("\n") else text + "\n"


@dataclass
class Applied:
    live: dict[str, Any]
    created: bool
    """The object did not exist before this apply."""


RESOURCES = {
    "Deployment": "deployments.apps", "ReplicaSet": "replicasets.apps",
    "StatefulSet": "statefulsets.apps", "DaemonSet": "daemonsets.apps",
    "ConfigMap": "configmaps", "Secret": "secrets", "Service": "services", "Pod": "pods",
    "Namespace": "namespaces", "ServiceAccount": "serviceaccounts", "Job": "jobs.batch",
    "CronJob": "cronjobs.batch", "Ingress": "ingresses.networking.k8s.io",
    "Rollout": "rollouts.argoproj.io",
    "VirtualService": "virtualservices.networking.istio.io",
}
"""kubectl's ``<plural>.<group>`` in NotFound texts (stages/patch-manifest/missing-object:
``deployments.apps "golden-nope" not found``); kinds not listed: lower-case kind + ``s``."""


def resource_name(kind: str, api_version: str = "") -> str:
    if kind in RESOURCES:
        return RESOURCES[kind]
    group = api_version.split("/", 1)[0] if "/" in api_version else ""
    plural = kind.lower() + ("es" if kind.lower().endswith("s") else "s")
    return f"{plural}.{group}" if group else plural


def not_found(kind: str, api_version: str, name: str) -> str:
    resource = resource_name(kind, api_version)
    return f"Error from server (NotFound): {resource} \"{name}\" not found\n"


class Deployer(Protocol):
    async def apply(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied: ...

    async def list(self, account: KubeAccount, kind: str, api_version: str,
                   namespace: str) -> list[dict[str, Any]]: ...

    async def get(self, account: KubeAccount, kind: str, api_version: str, name: str,
                  namespace: str) -> dict[str, Any] | None: ...

    async def delete(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str, *, cascading: bool = True,
                     grace_period: int | None = None) -> bool:
        """Delete if present (``--ignore-not-found``); True when something was deleted."""
        ...

    async def patch(self, account: KubeAccount, kind: str, api_version: str, name: str,
                    namespace: str, patch_type: str, body: Any,
                    change_cause: str | None = None) -> dict[str, Any]:
        """``kubectl patch --type <strategic|merge|json>``; with ``change_cause`` the object
        gets ``kubernetes.io/change-cause`` (``--record``). Returns the live object; raises
        :class:`DeployError` with kubectl's text."""
        ...

    async def exists(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str) -> bool: ...

    async def create(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied:
        """``kubectl create`` (a ``generateName`` object: Clouddriver's ``CanDeploy.deploy``
        creates instead of applying); the live object carries the generated name."""
        ...

    async def job_logs(self, account: KubeAccount, namespace: str, job: str,
                       container: str) -> str:
        """``kubectl logs job/<job> -c <container>`` (Clouddriver ``jobLogs``)."""
        ...


JobOutcome = Callable[[str, dict[str, Any]], "dict[str, Any] | None"]
"""``(account, job manifest) -> {"state": "Succeeded"|"Failed"|"Running", "logs": str}`` or
None (the default: Succeeded, no logs) for the recording deployer's Jobs."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def last_applied(manifest: Mapping[str, Any]) -> str:
    """``kubectl.kubernetes.io/last-applied-configuration``: compact JSON with sorted keys."""
    body = copy.deepcopy(dict(manifest))
    ann = (body.get("metadata") or {}).get("annotations") or {}
    ann.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # Go's encoding/json escapes HTML characters (features/run-job/failure-exit-code:
    # ``echo failing \u003e\u00262``)
    for ch, esc in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"),
                    ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(ch, esc)
    return text + "\n"


# ---------------------------------------------------------------------------- recording


_SERVER_META = ("uid", "creationTimestamp", "resourceVersion", "generation", "managedFields",
                "selfLink")


def _prune(live: Any, last: Any, new: Any) -> Any:
    """Remove from ``live`` what the previous apply set (``last``) and the new manifest no
    longer has; keep what others added (kubectl apply's three-way merge, maps only)."""
    if not (isinstance(live, dict) and isinstance(last, dict) and isinstance(new, dict)):
        return live
    out = dict(live)
    for key, value in last.items():
        if key not in new:
            out.pop(key, None)
        elif isinstance(value, dict):
            out[key] = _prune(out.get(key), value, new[key])
    return out


def three_way(old: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """``kubectl apply`` onto an existing object: fields the previous apply set and the new
    manifest dropped are removed, fields other writers added (a patch's labels and
    ``kubernetes.io/change-cause``) stay, the new manifest wins; lists are taken from the
    new manifest whole (kubectl merges named lists item by item: not modelled).
    Recorded: stages/composite/mid-pipeline-failure and patch-manifest/invalid-json-patch,
    where objects patched by an earlier run kept those labels when deployed again."""
    from mockyard_emulators.spinnaker.patching import merge_patch

    ann = ((old.get("metadata") or {}).get("annotations") or {})
    try:
        last = json.loads(ann.get("kubectl.kubernetes.io/last-applied-configuration") or "{}")
    except ValueError:
        last = {}
    live = copy.deepcopy(old)
    live.pop("status", None)
    meta = live.get("metadata") or {}
    for key in _SERVER_META:
        meta.pop(key, None)
    live = _prune(live, last, manifest)
    return merge_patch(live, copy.deepcopy(manifest))


Rule = Callable[[str, dict[str, Any]], str | None]
"""``(account, manifest) -> kubectl error text or None``."""


@dataclass
class RecordingDeployer:
    """In memory, per account. Simulates the recorded apiserver/kubectl failures:

    * a namespaced object into a namespace that does not exist, when ``namespaces`` lists
      the existing ones for that account (default: every namespace exists);
    * ConfigMap ``data`` with a non-string value (``variants/skip-expression-evaluation``);
    * a Deployment with a non-integer ``replicas`` or without ``selector``
      (``failures/deploy-invalid-manifest``);
    * anything from ``rules`` (callables returning an error text).
    """

    namespaces: dict[str, set[str]] | None = None
    rules: list[Rule] = field(default_factory=list)
    objects: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = field(default_factory=dict)
    applied_log: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    deleted_log: list[tuple[str, str, str, str]] = field(default_factory=list)
    patched_log: list[tuple[str, str, str, str, str]] = field(default_factory=list)
    job_outcome: JobOutcome | None = None
    generate_suffix: Callable[[], str] | None = None
    """The 5 characters after a ``generateName`` (default random; tests pin them)."""
    logs: dict[tuple[str, str, str], str] = field(default_factory=dict)
    """Job logs by (account, namespace, job name), from ``job_outcome``."""

    def _store(self, account: str) -> dict[tuple[str, str, str], dict[str, Any]]:
        return self.objects.setdefault(account, {})

    def _validate(self, account: str, manifest: dict[str, Any]) -> str | None:
        for rule in self.rules:
            text = rule(account, manifest)
            if text:
                return text
        kind = manifest.get("kind")
        meta = manifest.get("metadata") or {}
        ns = meta.get("namespace") or ""
        if kind == "Deployment":
            spec = manifest.get("spec") or {}
            errors = []
            if "replicas" in spec and not isinstance(spec["replicas"], int):
                got = "string" if isinstance(spec["replicas"], str) else type(
                    spec["replicas"]).__name__
                errors.append("ValidationError(Deployment.spec.replicas): invalid type for "
                              "io.k8s.api.apps.v1.DeploymentSpec.replicas: got "
                              f"\"{got}\", expected \"integer\"")
            if "selector" not in spec:
                errors.append("ValidationError(Deployment.spec): missing required field "
                              "\"selector\" in io.k8s.api.apps.v1.DeploymentSpec")
            if errors:
                return ("error: error validating \"STDIN\": error validating data: ["
                        + ", ".join(errors) + "]; if you choose to ignore these errors, turn "
                        "validation off with --validate=false\n")
        if kind == "ConfigMap":
            for value in (manifest.get("data") or {}).values():
                if not isinstance(value, str):
                    what = "number" if isinstance(value, int | float) else "value"
                    return ("Error from server (BadRequest): error when creating \"STDIN\": "
                            "ConfigMap in version \"v1\" cannot be handled as a ConfigMap: "
                            f"json: cannot unmarshal {what} into Go struct field "
                            "ConfigMap.data of type string\n")
        if ns and kind not in CLUSTER_SCOPED and self.namespaces is not None:
            known = self.namespaces.get(account, set())
            created = {k[2] for k in self._store(account) if k[0] == "Namespace"}
            if ns not in known and ns not in created:
                return ("Error from server (NotFound): error when creating \"STDIN\": "
                        f"namespaces \"{ns}\" not found\n")
        return None

    async def apply(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied:
        error = self._validate(account.name, manifest)
        if error:
            raise DeployError(error)
        body = copy.deepcopy(manifest)
        if body.get("kind") == "Secret" and isinstance(body.get("stringData"), dict):
            # The API server folds stringData into data (base64), as the live Secret shows.
            import base64

            data = dict(body.get("data") or {})
            for k, v in body.pop("stringData").items():
                data[k] = base64.b64encode(str(v).encode()).decode()
            body["data"] = data
        meta = body.setdefault("metadata", {})
        key = (str(body.get("kind")), str(meta.get("namespace") or ""), str(meta.get("name")))
        store = self._store(account.name)
        old = store.get(key)
        if old is not None:
            body = three_way(old, body)
            meta = body.setdefault("metadata", {})
        ann = dict(meta.get("annotations") or {})
        ann["kubectl.kubernetes.io/last-applied-configuration"] = last_applied(manifest)
        meta["annotations"] = dict(sorted(ann.items()))
        if old is None:
            meta["uid"] = str(uuid.uuid4())
            meta["creationTimestamp"] = _now()
            meta["resourceVersion"] = "1"
            meta["generation"] = 1
        else:
            om = old["metadata"]
            meta["uid"] = om["uid"]
            meta["creationTimestamp"] = om["creationTimestamp"]
            meta["resourceVersion"] = str(int(om["resourceVersion"]) + 1)
            changed = old.get("spec") != body.get("spec")
            meta["generation"] = om.get("generation", 1) + (1 if changed else 0)
        store[key] = body
        self.applied_log.append((account.name, copy.deepcopy(body)))
        live = copy.deepcopy(body)
        if body.get("kind") == "Job":
            self._finish_job(account.name, key)
            live = copy.deepcopy(store.get(key, live))
        return Applied(live, old is None)

    async def list(self, account: KubeAccount, kind: str, api_version: str,
                   namespace: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for (k, ns, _), o in self._store(account.name).items()
                if k == kind and ns == namespace]

    async def get(self, account: KubeAccount, kind: str, api_version: str, name: str,
                  namespace: str) -> dict[str, Any] | None:
        obj = self._store(account.name).get((kind, namespace, name))
        return copy.deepcopy(obj) if obj else None

    async def exists(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str) -> bool:
        if (kind, namespace, name) in self._store(account.name):
            return True
        if kind == "Namespace" and self.namespaces is not None:
            return name in self.namespaces.get(account.name, set())
        return False

    async def delete(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str, *, cascading: bool = True,
                     grace_period: int | None = None) -> bool:
        found = self._store(account.name).pop((kind, namespace, name), None)
        self.deleted_log.append((account.name, kind, namespace, name))
        return found is not None

    async def patch(self, account: KubeAccount, kind: str, api_version: str, name: str,
                    namespace: str, patch_type: str, body: Any,
                    change_cause: str | None = None) -> dict[str, Any]:
        from mockyard_emulators.spinnaker.patching import PatchError, apply_patch

        store = self._store(account.name)
        old = store.get((kind, namespace, name))
        if old is None:
            raise DeployError(not_found(kind, api_version, name))
        try:
            new = apply_patch(copy.deepcopy(old), patch_type, body)
        except PatchError:
            raise DeployError("The request is invalid\n") from None
        if not isinstance(new, dict):
            raise DeployError("The request is invalid\n")
        meta = new.setdefault("metadata", {})
        om = old["metadata"]
        for key in ("uid", "creationTimestamp", "name", "namespace"):
            if key in om:
                meta[key] = om[key]
        if change_cause is not None:
            ann = dict(meta.get("annotations") or {})
            ann["kubernetes.io/change-cause"] = change_cause
            meta["annotations"] = dict(sorted(ann.items()))
        if new == old:
            return copy.deepcopy(old)
        meta["resourceVersion"] = str(int(om.get("resourceVersion", "1")) + 1)
        meta["generation"] = om.get("generation", 1) + (
            1 if old.get("spec") != new.get("spec") else 0)
        store[(kind, namespace, name)] = new
        self.patched_log.append((account.name, kind, namespace, name, patch_type))
        return copy.deepcopy(new)

    async def create(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied:
        """``kubectl create``: ``generateName`` + 5 random characters (as the API server);
        an existing name is ``AlreadyExists``."""
        import secrets

        body = copy.deepcopy(manifest)
        meta = body.setdefault("metadata", {})
        if not meta.get("name") and meta.get("generateName"):
            alphabet = "bcdfghjklmnpqrstvwxz2456789"  # the API server's (no vowels)
            suffix = self.generate_suffix() if self.generate_suffix else "".join(
                secrets.choice(alphabet) for _ in range(5))
            meta["name"] = str(meta["generateName"]) + suffix
        key = (str(body.get("kind")), str(meta.get("namespace") or ""), str(meta.get("name")))
        if key in self._store(account.name):
            resource = resource_name(str(body.get("kind")), str(body.get("apiVersion", "")))
            raise DeployError(f"Error from server (AlreadyExists): error when creating "
                              f"\"STDIN\": {resource} \"{meta['name']}\" already exists\n")
        applied = await self.apply(account, body)
        stored = self._store(account.name).get(key)
        if stored is None:  # a Job deleted at once (ttlSecondsAfterFinished: 0)
            return applied
        # kubectl create writes no last-applied-configuration
        ann = (stored.get("metadata") or {}).get("annotations") or {}
        ann.pop("kubectl.kubernetes.io/last-applied-configuration", None)
        return Applied(copy.deepcopy(stored), True)

    def _finish_job(self, account: str, key: tuple[str, str, str]) -> None:
        """No Job controller: the Job is finished as soon as it exists; ``job_outcome``
        says how (``Succeeded`` (default), ``Failed``, ``Running``, or ``Deleted``: gone at
        once, as with ``ttlSecondsAfterFinished: 0``; assumed)."""
        store = self._store(account)
        job = store[key]
        outcome = (self.job_outcome(account, copy.deepcopy(job)) if self.job_outcome
                   else None) or {}
        state = str(outcome.get("state") or "Succeeded")
        self.logs[(account,) + key[1:]] = str(outcome.get("logs") or "")
        if state == "Deleted":
            store.pop(key, None)
            return
        status: dict[str, Any] = {"startTime": _now()}
        if state == "Succeeded":
            status.update({"succeeded": 1, "completionTime": _now(), "conditions": [
                {"type": "Complete", "status": "True"}]})
        elif state == "Failed":
            status.update({"failed": 1, "conditions": [
                {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded",
                 "message": "Job has reached the specified backoff limit"}]})
        else:
            status["active"] = 1
        job["status"] = status

    async def job_logs(self, account: KubeAccount, namespace: str, job: str,
                       container: str) -> str:
        return self.logs.get((account.name, namespace, job), "")

    def set_up(self, data: Mapping[str, Any]) -> None:
        """``PUT /__spinnaker/deployer``: forget everything and start with ``objects``
        (account -> manifests that exist already), ``namespaces`` (account -> the only ones
        that exist; absent: all do), ``jobs`` (Job name, or ``generateName``, -> ``{state,
        logs}``) and ``generateNameSuffix`` (absent: random)."""
        unknown = set(data) - {"objects", "namespaces", "jobs", "generateNameSuffix"}
        if unknown:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        jobs = {str(k): dict(v) for k, v in (data.get("jobs") or {}).items()}
        for name, job in jobs.items():
            if job.get("state", "Succeeded") not in ("Succeeded", "Failed", "Running",
                                                     "Deleted"):
                raise ValueError(f"jobs.{name}.state must be Succeeded, Failed, Running or "
                                 "Deleted")
        names, suffix = data.get("namespaces"), data.get("generateNameSuffix")
        fresh = RecordingDeployer(
            namespaces=None if names is None else {str(k): set(v) for k, v in names.items()},
            generate_suffix=(lambda: str(suffix)) if suffix else None)
        for account, objects in (data.get("objects") or {}).items():
            fresh.seed(str(account), list(objects))

        def outcome(account: str, job: dict[str, Any]) -> dict[str, Any] | None:
            meta = job["metadata"]
            return jobs.get(str(meta.get("name"))) or jobs.get(str(meta.get("generateName")))

        fresh.job_outcome = outcome if jobs else None
        self.__dict__.update(fresh.__dict__)

    def seed(self, account: str, objects: list[dict[str, Any]]) -> None:
        """Objects that exist before a run (not applied by the emulator: no ledger entry)."""
        store = self._store(account)
        for obj in objects:
            meta = obj.get("metadata") or {}
            store[(str(obj.get("kind")), str(meta.get("namespace") or ""),
                   str(meta.get("name")))] = copy.deepcopy(obj)


# ------------------------------------------------------------------------------ kubectl


class KubectlDeployer:
    """``kubectl --kubeconfig <file> --context <ctx> apply -f - -o json`` per manifest (the
    kubectl on PATH, or ``$MOCKYARD_KUBECTL``; Clouddriver 7.3.3 bundles kubectl v1.18.10)."""

    def __init__(self, *, kubectl: str | None = None, timeout: float = 120.0) -> None:
        self.kubectl = kubectl or os.environ.get("MOCKYARD_KUBECTL") or shutil.which(
            "kubectl") or "kubectl"
        self.timeout = timeout

    def _base(self, account: KubeAccount) -> list[str]:
        cmd = [self.kubectl]
        if account.kubeconfig:
            cmd += ["--kubeconfig", account.kubeconfig]
        if account.context:
            cmd += ["--context", account.context]
        return cmd

    async def _run(self, args: list[str], stdin: bytes | None = None) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=self.timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise DeployError(f"kubectl timed out after {self.timeout:g}s") from None
        except asyncio.CancelledError:  # a reset interrupts the operation: stop kubectl too
            if proc.returncode is None:
                proc.kill()
                await asyncio.shield(proc.wait())
            raise
        return proc.returncode or 0, out.decode(), err.decode()

    @staticmethod
    def _resource(kind: str, api_version: str) -> str:
        group = api_version.split("/", 1)[0] if "/" in api_version else ""
        return f"{kind}.{group}" if group else kind

    async def apply(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied:
        meta = manifest.get("metadata") or {}
        existed = await self.exists(account, str(manifest.get("kind")),
                                    str(manifest.get("apiVersion")), str(meta.get("name")),
                                    str(meta.get("namespace") or ""))
        code, out, err = await self._run(self._base(account) + ["apply", "-f", "-", "-o",
                                                                "json"],
                                         json.dumps(manifest).encode())
        if code != 0:
            raise DeployError(err or out)
        try:
            live = json.loads(out)
        except ValueError as exc:
            raise DeployError(f"kubectl apply printed no JSON: {out[:200]}") from exc
        return Applied(live, not existed)

    async def create(self, account: KubeAccount, manifest: dict[str, Any]) -> Applied:
        code, out, err = await self._run(self._base(account) + ["create", "-f", "-", "-o",
                                                                "json"],
                                         json.dumps(manifest).encode())
        if code != 0:
            raise DeployError(err or out)
        try:
            return Applied(json.loads(out), True)
        except ValueError as exc:
            raise DeployError(f"kubectl create printed no JSON: {out[:200]}") from exc

    async def job_logs(self, account: KubeAccount, namespace: str, job: str,
                       container: str) -> str:
        args = self._base(account) + ["logs", f"job/{job}", "-c", container]
        if namespace:
            args += ["-n", namespace]
        code, out, err = await self._run(args)
        if code != 0:
            raise DeployError(err or out)
        return out

    async def list(self, account: KubeAccount, kind: str, api_version: str,
                   namespace: str) -> list[dict[str, Any]]:
        args = self._base(account) + ["get", self._resource(kind, api_version), "-o", "json"]
        if namespace:
            args += ["-n", namespace]
        code, out, err = await self._run(args)
        if code != 0:
            if "NotFound" in err or "not found" in err:
                return []
            raise DeployError(err)
        return list(json.loads(out).get("items") or [])

    async def get(self, account: KubeAccount, kind: str, api_version: str, name: str,
                  namespace: str) -> dict[str, Any] | None:
        args = self._base(account) + ["get", self._resource(kind, api_version), name, "-o",
                                      "json", "--ignore-not-found"]
        if namespace:
            args += ["-n", namespace]
        code, out, err = await self._run(args)
        if code != 0:
            raise DeployError(err)
        return json.loads(out) if out.strip() else None

    async def exists(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str) -> bool:
        try:
            return await self.get(account, kind, api_version, name, namespace) is not None
        except DeployError:
            return False

    async def delete(self, account: KubeAccount, kind: str, api_version: str, name: str,
                     namespace: str, *, cascading: bool = True,
                     grace_period: int | None = None) -> bool:
        args = self._base(account) + ["delete", self._resource(kind, api_version), name,
                                      "--ignore-not-found", "--wait=false", "-o", "name"]
        if namespace:
            args += ["-n", namespace]
        if not cascading:
            args.append("--cascade=orphan")
        if grace_period is not None:
            args.append(f"--grace-period={int(grace_period)}")
        code, out, err = await self._run(args)
        if code != 0:
            raise DeployError(err)
        return bool(out.strip())

    async def patch(self, account: KubeAccount, kind: str, api_version: str, name: str,
                    namespace: str, patch_type: str, body: Any,
                    change_cause: str | None = None) -> dict[str, Any]:
        resource = self._resource(kind, api_version)
        ns = ["-n", namespace] if namespace else []
        args = self._base(account) + ["patch", resource, name, *ns, "--type", patch_type,
                                      "-p", json.dumps(body, separators=(",", ":")),
                                      "-o", "json"]
        code, out, err = await self._run(args)
        if code != 0:
            raise DeployError(err or out)
        if change_cause is not None:
            # Clouddriver passes --record (deprecated in kubectl >= 1.22): the annotation is
            # written explicitly with Clouddriver's text instead.
            code, out, err = await self._run(self._base(account) + [
                "annotate", resource, name, *ns, "--overwrite",
                f"kubernetes.io/change-cause={change_cause}", "-o", "json"])
            if code != 0:
                raise DeployError(err or out)
        try:
            return dict(json.loads(out))
        except ValueError as exc:
            raise DeployError(f"kubectl patch printed no JSON: {out[:200]}") from exc
