"""The release flow: what the owner's backend does between a merge and "deployed".

All state lives in memory and is mutated only on the event loop that serves the HTTP app.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import parse_qs

import httpx
import yaml

from mockyard.standin.config import StandinConfig
from mockyard.standin.echo import EchoEvent, parse_echo_event
from mockyard.standin.gate import EXECUTION_TERMINAL, Gate
from mockyard.standin.github import GithubApp, verify_signature
from mockyard.standin.kube import KubeContextError, KubeError, KubeReader
from mockyard.standin.outbound import call
from mockyard.standin.releases import ClusterState, Release, execution_rank, iso

log = logging.getLogger("mockyard.standin")

MAX_UNMATCHED = 500
MAX_PENDING_ECHO = 2000
"""Echo events held, in all, for executions the stand-in does not know yet (oldest dropped)."""
MAX_PENDING_ECHO_PER_EXECUTION = 500


class Clock:
    """Wall time (epoch seconds) and a monotonic clock; tests inject their own."""

    def now(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()


class JenkinsHook(Protocol):
    """EXTENSION POINT (out of scope here): the real backend also creates a Jenkins job per
    branch. Called once per release after the GHES reads and before Spinnaker is touched;
    raising fails the release with the message."""

    async def on_release(self, release: Release) -> None: ...


class NoJenkins:
    async def on_release(self, release: Release) -> None:
        return None


@dataclass
class Reply:
    status: int
    body: dict[str, Any]


def _json(body: bytes) -> Any:
    try:
        return json.loads(body or b"null")
    except ValueError:
        return None


def _error(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


class Standin:
    def __init__(self, cfg: StandinConfig, *, clock: Clock | None = None,
                 jenkins: JenkinsHook | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.cfg = cfg
        self.clock = clock or Clock()
        self.sleep = sleep
        self.jenkins = jenkins or NoJenkins()
        self.client = httpx.AsyncClient(follow_redirects=False)
        key = str(cfg.resolve(cfg.github.private_key_path)) if cfg.github.private_key_path \
            else None
        # JWT claims and token expiry follow the real wall clock (GHES checks them), not the
        # injectable clock that drives release timing.
        self.github = GithubApp(cfg.github, cfg.http, self.client, key_path=key,
                                now=time.time, sleep=sleep)
        self.gate = Gate(cfg.gate, cfg.http, self.client, sleep=sleep,
                         monotonic=self.clock.monotonic)
        self.kube = KubeReader(cfg.resolve(cfg.kube.kubeconfig), cfg.http, sleep=sleep)
        self.webhook_stage_fail = cfg.webhook_stage.fail
        self.webhook_stage_status = cfg.webhook_stage.status
        self._reconciler: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._pipeline_locks: dict[str, asyncio.Lock] = {}
        self._init_state()

    # ------------------------------------------------------------------------ state

    def _init_state(self) -> None:
        self.releases: OrderedDict[str, Release] = OrderedDict()
        self.deliveries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.unmatched: list[dict[str, Any]] = []
        self.by_execution: dict[str, str] = {}
        self.pending_echo: dict[str, list[tuple[float, EchoEvent, Any]]] = {}
        self.tasks: set[asyncio.Task[Any]] = set()
        self.template_synced: str | None = None
        self.counter = 0

    async def reset(self) -> dict[str, Any]:
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        cleared = len(self.releases)
        self._init_state()
        self.github.clear()
        self.webhook_stage_fail = self.cfg.webhook_stage.fail
        self.webhook_stage_status = self.cfg.webhook_stage.status
        log.info("reset", extra={"releases": cleared})
        return {"reset": True, "releases_cleared": cleared}

    def runtime_config(self) -> dict[str, Any]:
        return {"webhook_stage_fail": self.webhook_stage_fail,
                "webhook_stage_status": self.webhook_stage_status}

    def set_runtime_config(self, body: Mapping[str, Any]) -> dict[str, Any]:
        unknown = set(body) - {"webhook_stage_fail", "webhook_stage_status"}
        if unknown:
            raise ValueError(f"unknown keys: {', '.join(sorted(unknown))}")
        if "webhook_stage_fail" in body:
            self.webhook_stage_fail = bool(body["webhook_stage_fail"])
        if "webhook_stage_status" in body:
            status = int(body["webhook_stage_status"])
            if not 100 <= status <= 599:
                raise ValueError("webhook_stage_status must be an HTTP status")
            self.webhook_stage_status = status
        log.info("runtime config", extra=self.runtime_config())
        return self.runtime_config()

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _unmatched(self, kind: str, why: str, **data: Any) -> None:
        self.unmatched.append({"at": iso(self.clock.now()), "kind": kind, "why": why, **data})
        del self.unmatched[:-MAX_UNMATCHED]
        log.info("unmatched", extra={"kind": kind, "why": why})

    # -------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._reconciler = asyncio.create_task(self._reconcile_loop(), name="reconciler")

    async def stop(self) -> None:
        if self._reconciler:
            self._reconciler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconciler
        for task in list(self.tasks):
            task.cancel()
        await self.client.aclose()
        await self.kube.aclose()

    def health(self) -> dict[str, Any]:
        contexts = [t.context_name for t in self.cfg.kube.targets]
        kube = self.kube.check(contexts)
        problems = [msg for msg in kube.values() if msg]
        template_error = None
        try:
            self.load_template()
        except (OSError, ValueError) as exc:
            template_error = _error(exc)
            problems.append(template_error)
        return {
            "ok": not problems,
            "problems": problems,
            "kube_contexts": {name: msg or "ok" for name, msg in kube.items()},
            "template": template_error or "ok",
            "jwt": "signed RS256" if self.github.jwt.signed else "unsigned",
            "releases": len(self.releases),
            "active": sum(1 for r in self.releases.values() if not r.final),
            "runtime": self.runtime_config(),
        }

    # ------------------------------------------------------------------- GitHub side

    async def github_webhook(self, headers: Mapping[str, str], body: bytes) -> Reply:
        now = self.clock.now()
        event = headers.get("x-github-event", "")
        guid = headers.get("x-github-delivery", "")
        record: dict[str, Any] = {"at": iso(now), "guid": guid, "event": event}
        secret = self.cfg.github.webhook_secret
        if secret and not verify_signature(secret, body, headers.get("x-hub-signature-256")):
            record.update(outcome="rejected", reason="bad or missing X-Hub-Signature-256")
            self._unmatched("github.webhook", "bad signature", guid=guid, github_event=event)
            log.warning("webhook rejected", extra={"guid": guid, "event": event})
            return Reply(401, {"error": "bad signature"})
        if guid and guid in self.deliveries:
            first = self.deliveries[guid]
            first.setdefault("redeliveries", []).append(iso(now))
            release = self.releases.get(first.get("release") or "")
            if release:
                release.add(now, "github.redelivery", guid=guid, event=event)
            log.info("webhook redelivery", extra={"guid": guid, "event": event})
            return Reply(200, {"status": "duplicate", "delivery": guid,
                               "release": first.get("release"), "outcome": first["outcome"]})
        payload = self._payload(headers, body)
        if payload is None:
            record.update(outcome="rejected", reason="body is not JSON")
            self.deliveries[guid or f"anon-{len(self.deliveries)}"] = record
            return Reply(400, {"error": "body is not JSON"})
        action = payload.get("action")
        record["action"] = action
        outcome = self._route_github(event, payload, guid, headers)
        record.update(outcome)
        self.deliveries[guid or f"anon-{len(self.deliveries)}"] = record
        log.info("webhook", extra={"guid": guid, "event": event, "action": action,
                                   "outcome": record["outcome"],
                                   "reason": record.get("reason"),
                                   "release": record.get("release")})
        status = 202 if record["outcome"] == "release" else 200
        return Reply(status, {k: v for k, v in record.items() if k != "at"})

    @staticmethod
    def _payload(headers: Mapping[str, str], body: bytes) -> dict[str, Any] | None:
        ctype = headers.get("content-type", "")
        if ctype.startswith("application/x-www-form-urlencoded"):
            form = parse_qs(body.decode(errors="replace"))
            body = (form.get("payload") or [""])[0].encode()
        data = _json(body)
        return data if isinstance(data, dict) else None

    def _route_github(self, event: str, payload: dict[str, Any], guid: str,
                      headers: Mapping[str, str]) -> dict[str, Any]:
        repo = payload.get("repository") or {}
        full = repo.get("full_name")
        default = repo.get("default_branch")
        installation = (payload.get("installation") or {}).get("id")
        if event == "ping":
            return {"outcome": "ping", "zen": payload.get("zen"), "hook_id": payload.get("hook_id")}
        if event == "pull_request":
            pr = payload.get("pull_request") or {}
            action = payload.get("action")
            if action != "closed":
                return {"outcome": "ignored",
                        "reason": f"pull_request action {action!r} does not start a release"}
            if not pr.get("merged"):
                return {"outcome": "ignored", "reason": "pull request closed without merge"}
            base = (pr.get("base") or {}).get("ref")
            if base != default:
                return {"outcome": "ignored",
                        "reason": f"merged into {base!r}, not the default branch {default!r}"}
            sha = pr.get("merge_commit_sha")
            if not sha or not full:
                return {"outcome": "ignored", "reason": "payload has no merge_commit_sha"}
            return self._start(full, sha, "pull_request", guid, installation, default,
                               pr=payload.get("number") or pr.get("number"))
        if event == "push":
            if not self.cfg.github.release_on_push:
                return {"outcome": "ignored", "reason": "releases on push are disabled "
                        "(github.release_on_push)"}
            ref = payload.get("ref")
            if ref != f"refs/heads/{default}":
                return {"outcome": "ignored", "reason": f"push to {ref!r}, not the default "
                        f"branch {default!r}"}
            if payload.get("deleted"):
                return {"outcome": "ignored", "reason": "default branch deleted"}
            sha = payload.get("after")
            if not sha or not full:
                return {"outcome": "ignored", "reason": "push payload has no after/repository"}
            return self._start(full, sha, "push", guid, installation, default)
        return {"outcome": "ignored", "reason": f"event {event!r} is not handled"}

    def _start(self, repo: str, sha: str, source: str, guid: str, installation: int | None,
               default: str | None, pr: int | None = None) -> dict[str, Any]:
        for other in self.releases.values():
            if other.repo == repo and other.sha == sha and other.state != "failed":
                return {"outcome": "ignored",
                        "reason": f"release {other.id} already covers {repo}@{sha[:12]}",
                        "release": other.id}
        now = self.clock.now()
        self.counter += 1
        rid = f"rel-{self.counter:04d}-{sha[:7]}"
        release = Release(id=rid, repo=repo, sha=sha, source=source, created=now, pr=pr,
                          delivery=guid or None, installation=installation,
                          default_branch=default, updated=now)
        release.created_mono = self.clock.monotonic()
        for t in self.cfg.kube.targets:
            release.clusters[t.cluster_name] = ClusterState(
                account=t.account, context=t.context_name, cluster=t.cluster_name,
                namespace=t.namespace or self.cfg.kube.namespace)
        release.add(now, "github.webhook", guid=guid, source=source, pr=pr, sha=sha)
        release.add(now, "state", to="received", why=f"{source} on {default}")
        self.releases[rid] = release
        self._spawn(self._run(release), f"release-{rid}")
        return {"outcome": "release", "release": rid}

    # ------------------------------------------------------------------- the flow

    def load_template(self) -> dict[str, Any]:
        path = self.cfg.resolve(self.cfg.gate.template_path)
        text = path.read_text()
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
        if not isinstance(data, dict) or data.get("schema") != "v2":
            raise ValueError(f"template {path}: not a v2 pipeline template (schema: v2)")
        data = dict(data)
        data["id"] = self.cfg.gate.template_id
        return data

    def variables(self, release: Release, template: dict[str, Any]) -> dict[str, Any]:
        """Values for the template's declared variables (only those it declares)."""
        web = self.cfg.github.web_url.rstrip("/")
        repo_url = f"{web}/{release.repo}"
        path = self.cfg.manifest_path
        offered: dict[str, Any] = {
            "manifestRepoUrl": repo_url,
            "manifestRef": release.sha,
            "manifestPath": path,
            "manifestUrl": f"{repo_url}/raw/{release.sha}/{path}",
            "repo": release.repo,
            "callbackUrl": self.cfg.public_url.rstrip("/") + "/spinnaker/webhook-stage",
            "namespace": self.cfg.kube.namespace,
            "application": self.cfg.gate.application,
            "accounts": [t.account for t in self.cfg.kube.targets],
        }
        for i, target in enumerate(self.cfg.kube.targets):
            offered[f"account{chr(ord('A') + i)}"] = target.account
            # Where this target's Rollouts are deployed and read (per-account namespaces keep
            # two accounts on one cluster apart, e.g. in single-cluster mode).
            offered[f"namespace{chr(ord('A') + i)}"] = target.namespace or self.cfg.kube.namespace
        out: dict[str, Any] = {}
        missing = []
        for var in template.get("variables") or []:
            name = var.get("name")
            if name in offered:
                out[name] = offered[name]
            elif "defaultValue" not in var:
                missing.append(name)
        if missing:
            raise ValueError(f"template variables without a value: {', '.join(missing)}")
        return out

    def pipeline_name(self, release: Release) -> str:
        return self.cfg.gate.pipeline_name or f"deploy-{release.name}"

    async def _run(self, release: Release) -> None:
        try:
            await self._flow(release)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # every failure ends the release with its reason
            log.warning("release failed", extra={"release": release.id, "error": _error(exc)})
            await self._fail(release, _error(exc))

    async def _flow(self, release: Release) -> None:
        clock = self.clock
        inst = release.installation
        if inst is None:
            inst = await self.github.installation_id(release.owner, release.name)
            release.installation = inst
        await self._report_check(release)
        if release.pr is not None:
            pull = await self.github.pull(inst, release.owner, release.name, release.pr)
            release.github["pull"] = {"number": pull.get("number"), "merged": pull.get("merged"),
                                      "merge_commit_sha": pull.get("merge_commit_sha"),
                                      "title": pull.get("title")}
            release.add(clock.now(), "ghes.read", what="pull", merged=pull.get("merged"))
            if pull.get("merged") is False:
                raise RuntimeError(f"pull request #{release.pr} is not merged according to GHES")
        commit = await self.github.commit(inst, release.owner, release.name, release.sha)
        release.github["commit"] = {"sha": commit.get("sha"),
                                    "message": (commit.get("commit") or {}).get("message")}
        if release.default_branch:
            branch = await self.github.branch(inst, release.owner, release.name,
                                              release.default_branch)
            release.github["branch"] = {"name": branch.get("name"),
                                        "sha": (branch.get("commit") or {}).get("sha")}
        release.add(clock.now(), "ghes.read", what="commit", sha=commit.get("sha"))
        await self.jenkins.on_release(release)

        app = self.cfg.gate.application
        name = self.pipeline_name(release)
        template = self.load_template()
        variables = self.variables(release, template)
        release.pipeline = {"application": app, "name": name,
                            "template": self.cfg.gate.template_id, "variables": variables}
        lock = self._pipeline_locks.setdefault(f"{app}/{name}", asyncio.Lock())
        async with lock:
            app_result = await self.gate.ensure_application(app, self.cfg.gate.application_email)
            release.add(clock.now(), "gate.application", result=app_result)
            digest = json.dumps(template, sort_keys=True)
            if self.template_synced != digest:
                result = await self.gate.ensure_template(template)
                self.template_synced = digest
                release.add(clock.now(), "gate.template", result=result,
                            id=self.cfg.gate.template_id)
            existing = await self.gate.pipeline_config(app, name)
            body = self.gate.templated_pipeline(app, name, self.cfg.gate.template_id, variables,
                                                existing.get("id") if existing else None)
            started = clock.monotonic()
            saved = await self.gate.save_pipeline(body)
            release.pipeline["id"] = saved.get("id")
            release.add(clock.now(), "gate.saved", pipeline_id=saved.get("id"),
                        update=existing is not None,
                        visible_after_s=round(clock.monotonic() - started, 3))
            release.advance(clock.now(), "pipeline_ready", f"pipeline {app}/{name} saved")
            params = {"releaseId": release.id, "repo": release.repo, "sha": release.sha,
                      "pr": str(release.pr) if release.pr is not None else ""}
            execution_id = await self.gate.trigger(app, name, params)
        release.execution["id"] = execution_id
        self.by_execution[execution_id] = release.id
        release.add(clock.now(), "gate.triggered", execution_id=execution_id, parameters=params)
        release.advance(clock.now(), "triggered", f"execution {execution_id}")
        for received, event, raw in self.pending_echo.pop(execution_id, []):
            self._apply_echo(release, event, raw, received, replayed=True)
        self._wake.set()

    async def _fail(self, release: Release, reason: str) -> None:
        if release.finish(self.clock.now(), "failed", reason):
            log.info("release finished", extra={"release": release.id, "state": "failed",
                                                "reason": reason})
            await self._comment(release)

    def _check_body(self, release: Release) -> dict[str, Any]:
        clusters = ", ".join(f"{c.cluster}: {c.status}" for c in release.clusters.values())
        summary = f"Release {release.id}: {release.state}" + (f" ({clusters})" if clusters
                                                              else "")
        if release.state == "rolled_out":
            return {"status": "completed", "conclusion": "success",
                    "output": {"title": "Rolled out", "summary": summary}}
        if release.state == "failed":
            return {"status": "completed", "conclusion": "failure",
                    "output": {"title": "Release failed",
                               "summary": f"{summary}\n\n{release.reason}"}}
        return {"status": "in_progress",
                "output": {"title": f"Release {release.state}", "summary": summary}}

    async def _report_check(self, release: Release) -> None:
        """Mirror the release as a check run on its commit. Never raises: a GHES error is
        recorded on the release timeline and the release flow carries on."""
        if not self.cfg.github.check_run:
            return
        body = self._check_body(release)
        check = release.github.setdefault("check_run", {})
        if check.get("sent") == body or check.get("disabled"):
            return
        try:
            inst = release.installation
            if inst is None:
                inst = await self.github.installation_id(release.owner, release.name)
                release.installation = inst
            if check.get("id") is None:
                made = await self.github.create_check_run(inst, release.owner, release.name, {
                    "name": self.cfg.github.check_name, "head_sha": release.sha,
                    "external_id": release.id, **body})
                check["id"] = made.get("id")
            else:
                await self.github.update_check_run(inst, release.owner, release.name,
                                                   int(check["id"]), body)
            check["sent"] = body
            check.pop("error", None)
            release.add(self.clock.now(), "ghes.check_run", id=check["id"],
                        status=body["status"], conclusion=body.get("conclusion"))
        except Exception as exc:
            check["error"] = _error(exc)
            if getattr(exc, "status", None) in (403, 404, 422):
                check["disabled"] = True  # e.g. the App lacks checks: write; stop retrying
            release.add(self.clock.now(), "ghes.check_run_failed", error=_error(exc))

    async def _comment(self, release: Release) -> None:
        """Finish reporting: the PR comment first (as before checks existed), then the
        check run's final state, then `notify_url`."""
        try:
            await self._comment_pr(release)
        finally:
            await self._report_check(release)
            await self._notify(release)

    async def _notify(self, release: Release) -> None:
        """POST the finished release to `notify_url` (an outside system). Never raises: the
        outcome is on the release timeline."""
        url = self.cfg.notify_url
        if not url:
            return
        body = {"release": release.id, "repo": f"{release.owner}/{release.name}",
                "sha": release.sha, "state": release.state, "reason": release.reason}
        try:
            resp = await call(self.client, "notify", "POST", url, self.cfg.http, json=body)
            release.add(self.clock.now(), "notify", url=url, status=resp.status_code)
        except Exception as exc:
            release.add(self.clock.now(), "notify_failed", url=url, error=_error(exc))

    async def _comment_pr(self, release: Release) -> None:
        if release.pr is None or not self.cfg.github.comment_on_finish:
            return
        if release.state == "rolled_out":
            accounts = ", ".join(c.account for c in release.clusters.values())
            text = f"Deployed {release.sha} to {accounts}"
        else:
            text = f"Release {release.id} of {release.sha} failed: {release.reason}"
        release.comment = {"body": text}
        try:
            inst = release.installation
            if inst is None:
                inst = await self.github.installation_id(release.owner, release.name)
            made = await self.github.comment(inst, release.owner, release.name, release.pr, text)
            release.comment["id"] = made.get("id")
            release.add(self.clock.now(), "ghes.comment", id=made.get("id"), body=text)
        except Exception as exc:
            release.comment["error"] = _error(exc)
            release.add(self.clock.now(), "ghes.comment_failed", error=_error(exc))

    async def _rolled_out(self, release: Release) -> None:
        if release.finish(self.clock.now(), "rolled_out"):
            log.info("release finished", extra={"release": release.id, "state": "rolled_out"})
            await self._comment(release)

    # -------------------------------------------------------------- Spinnaker side

    def _release_for(self, release_id: str | None) -> Release | None:
        return self.releases.get(release_id or "")

    async def webhook_stage(self, headers: Mapping[str, str], body: bytes) -> Reply:
        now = self.clock.now()
        data = _json(body)
        data = data if isinstance(data, dict) else {}
        rid = (data.get("releaseId") or data.get("release")
               or headers.get("x-release-id") or headers.get("x-standin-release"))
        release = self._release_for(str(rid) if rid else None)
        if release is None:
            self._unmatched("spinnaker.webhook_stage", "unknown release id", release=rid,
                            body=data)
            return Reply(404, {"error": f"unknown release {rid!r}"})
        execution_id = data.get("executionId")
        release.webhook_stage["called"] += 1
        release.webhook_stage["last_at"] = iso(now)
        release.webhook_stage["body"] = data
        fail = self.webhook_stage_fail
        status = self.webhook_stage_status if fail else 200
        release.add(now, "spinnaker.webhook_stage", body=data, answered=status,
                    injected_failure=fail)
        if execution_id and not release.execution.get("id"):
            release.execution["id"] = str(execution_id)
            self.by_execution[str(execution_id)] = release.id
        if fail:
            await self._fail(release, f"webhook stage answered {status} (failure injected)")
            return Reply(status, {"error": "failure injected", "release": release.id})
        release.advance(now, "webhook_stage_called", "pipeline webhook stage called")
        return Reply(200, {"accepted": True, "release": release.id, "sha": release.sha,
                           "repo": release.repo})

    async def echo_event(self, body: bytes) -> Reply:
        now = self.clock.now()
        raw = _json(body)
        event = parse_echo_event(raw)
        release = self.releases.get(self.by_execution.get(event.execution_id or "", ""))
        if release is None and event.release_id:
            release = self._release_for(event.release_id)
            if release and event.execution_id and not release.execution.get("id"):
                release.execution["id"] = event.execution_id
                self.by_execution[event.execution_id] = release.id
        if release is None:
            if event.execution_id:
                self._buffer_echo(event.execution_id, (now, event, raw))
            self._unmatched("spinnaker.echo", "no release for this execution (buffered)"
                            if event.execution_id else "event has no execution id",
                            type=event.type, execution_id=event.execution_id)
            return Reply(202, {"matched": False, "type": event.type})
        await self._apply_echo_async(release, event, raw, now)
        return Reply(200, {"matched": True, "release": release.id, "type": event.type})

    def _buffer_echo(self, execution_id: str, item: tuple[float, EchoEvent, Any]) -> None:
        """Hold an event until its execution is known; bounded per execution and in all (the
        oldest go: per execution its oldest events, in all those of the execution buffered
        first)."""
        queue = self.pending_echo.setdefault(execution_id, [])
        queue.append(item)
        del queue[:-MAX_PENDING_ECHO_PER_EXECUTION]
        total = sum(len(q) for q in self.pending_echo.values())
        while total > MAX_PENDING_ECHO:
            oldest = next(iter(self.pending_echo))
            first = self.pending_echo[oldest]
            del first[0]
            total -= 1
            if not first:
                del self.pending_echo[oldest]

    async def _apply_echo_async(self, release: Release, event: EchoEvent, raw: Any,
                                received: float) -> None:
        failure = self._apply_echo(release, event, raw, received)
        if failure:
            await self._fail(release, failure)

    def _apply_echo(self, release: Release, event: EchoEvent, raw: Any, received: float,
                    replayed: bool = False) -> str | None:
        """Update the release from one event; returns a failure reason when it ended the
        pipeline unsuccessfully. Duplicates are recorded and change nothing; older statuses
        never overwrite newer ones."""
        duplicate = event.key in release.seen
        release.add(received, "spinnaker.echo", type=event.type, key=event.key,
                    execution_status=event.execution_status, stage=event.stage_name,
                    stage_type=event.stage_type, duplicate=duplicate, replayed=replayed)
        if duplicate:
            return None
        release.seen.add(event.key)
        execution = release.execution
        if event.level == "pipeline":
            status = event.execution_status or {"starting": "RUNNING",
                                                "complete": "SUCCEEDED",
                                                "failed": "TERMINAL"}.get(event.phase or "")
            if execution_rank(status) > execution_rank(execution.get("status")):
                execution["status"] = status
        elif event.level == "stage":
            key = event.stage_ref or event.stage_name or "?"
            stage = execution["stages"].setdefault(key, {"name": event.stage_name,
                                                         "type": event.stage_type,
                                                         "status": None})
            status = {"starting": "RUNNING", "complete": "SUCCEEDED",
                      "failed": "TERMINAL"}.get(event.phase or "", event.stage_status)
            if event.phase == "complete" and event.stage_status in EXECUTION_TERMINAL:
                status = event.stage_status
            if execution_rank(status) > execution_rank(stage.get("status")):
                stage["status"] = status
            if event.stage_type == "deployManifest" or (
                    event.stage_type == "webhook" and event.phase == "complete"):
                release.advance(received, "deploying", f"stage {event.stage_name!r} "
                                f"{event.phase}")
        status = execution.get("status")
        if status == "SUCCEEDED":
            release.advance(received, "deploying", "pipeline execution succeeded")
            self._wake.set()
        elif status in EXECUTION_TERMINAL:
            return self._execution_failure(release)
        return None

    @staticmethod
    def _execution_failure(release: Release) -> str:
        execution = release.execution
        failed = [f"{s.get('name')} {s.get('status')}" for s in execution["stages"].values()
                  if s.get("status") in EXECUTION_TERMINAL and s.get("status") != "SUCCEEDED"]
        detail = f" ({', '.join(failed)})" if failed else ""
        return f"pipeline execution {execution.get('id')} {execution.get('status')}{detail}"

    # ------------------------------------------------------------------- Rollouts

    def _active_for_cluster(self, cluster: str) -> Release | None:
        for release in reversed(self.releases.values()):
            if cluster in release.clusters and not release.final and \
                    release.state in ("triggered", "webhook_stage_called", "deploying"):
                return release
        return None

    async def rollout_notification(self, path_cluster: str, headers: Mapping[str, str],
                                   body: bytes) -> Reply:
        now = self.clock.now()
        data = _json(body)
        data = data if isinstance(data, dict) else {"raw": body.decode(errors="replace")[:500]}
        header_cluster = headers.get("x-mockyard-cluster")
        cluster = path_cluster or header_cluster or data.get("cluster") or ""
        mismatch = bool(header_cluster and header_cluster != cluster)
        known = {t.cluster_name for t in self.cfg.kube.targets}
        if cluster not in known:
            self._unmatched("rollouts.notification", f"unknown cluster {cluster!r}",
                            body=data, header_cluster=header_cluster)
            return Reply(404, {"error": f"unknown cluster {cluster!r}",
                               "known": sorted(known)})
        release = self._active_for_cluster(cluster)
        if release is None:
            self._unmatched("rollouts.notification", "no active release", cluster=cluster,
                            body=data)
            return Reply(202, {"matched": False, "cluster": cluster})
        state = release.clusters[cluster]
        event = str(data.get("event") or "")
        note = {"at": iso(now), "event": event, "rollout": data.get("rollout"),
                "namespace": data.get("namespace"), "step": data.get("step")}
        state.notifications.append(note)
        release.add(now, "rollouts.notification", cluster=cluster, body=data,
                    header_cluster=header_cluster, cluster_mismatch=mismatch)
        if event == "step-completed":
            state.steps_completed.append(str(data.get("step")))
        elif event == "completed":
            state.notified_completed = True
        elif event == "aborted":
            state.notified_aborted = True
            state.status = "aborted"
        release.advance(now, "deploying", f"Rollouts notification from {cluster}")
        if event == "aborted":
            await self._fail(release, f"Rollout {data.get('rollout')} aborted in {cluster}")
        self._wake.set()
        return Reply(200, {"matched": True, "release": release.id, "cluster": cluster})

    # ----------------------------------------------------------------- reconciler

    async def _reconcile_loop(self) -> None:
        while True:
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reconcile pass failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.cfg.reconcile_interval)
            self._wake.clear()

    async def reconcile_once(self) -> dict[str, Any]:
        checked = []
        for release in list(self.releases.values()):
            if release.final:
                continue
            if self.cfg.gate.poll_execution and release.execution.get("id") and \
                    release.state in ("triggered", "webhook_stage_called", "deploying"):
                await self._poll_execution(release)
            if release.final:
                continue
            if release.state == "deploying":
                checked.append(release.id)
                await self._check_targets(release)
            if not release.final:
                self._check_timeout(release)
                if release.final:
                    await self._comment(release)
        return {"checked": checked}

    async def _poll_execution(self, release: Release) -> None:
        try:
            body = await self.gate.execution(release.execution["id"])
        except Exception as exc:
            release.add(self.clock.now(), "gate.poll_failed", error=_error(exc))
            return
        if not body:
            return
        status = body.get("status")
        execution = release.execution
        for stage in body.get("stages") or []:
            key = stage.get("refId") or stage.get("name")
            mine = execution["stages"].setdefault(key, {"name": stage.get("name"),
                                                        "type": stage.get("type"),
                                                        "status": None})
            if execution_rank(stage.get("status")) > execution_rank(mine.get("status")):
                mine["status"] = stage.get("status")
        if execution_rank(status) > execution_rank(execution.get("status")):
            execution["status"] = status
            release.add(self.clock.now(), "gate.execution", status=status)
        if status == "SUCCEEDED":
            release.advance(self.clock.now(), "deploying", "execution SUCCEEDED (polled)")
        elif status in EXECUTION_TERMINAL:
            await self._fail(release, self._execution_failure(release))

    async def _check_targets(self, release: Release) -> None:
        now = self.clock.now()
        names = self.cfg.kube.rollouts
        for state in release.clusters.values():
            state.checked_at = iso(now)
            try:
                found = await self.kube.rollouts(state.context, state.namespace, names)
            except KubeContextError as exc:
                state.status, state.error = "error", _error(exc)
                release.add(now, "kube.error", cluster=state.cluster, error=state.error)
                await self._fail(release, f"{state.cluster}: {state.error}")
                return
            except KubeError as exc:
                state.status, state.error = "error", _error(exc)
                if "cannot read kubeconfig" in state.error or "not valid YAML" in state.error:
                    release.add(now, "kube.error", cluster=state.cluster, error=state.error)
                    await self._fail(release, f"{state.cluster}: {state.error}")
                    return
                continue
            except Exception as exc:
                state.status, state.error = "error", _error(exc)
                continue
            state.error = None
            state.rollouts = {r.name: r.to_dict() for r in found}
            if not found:
                state.status = "pending"
                state.error = (f"no Rollout {'named ' + ', '.join(names) if names else ''} "
                               f"in namespace {state.namespace}").replace("  ", " ")
                continue
            first = found[0]
            state.phase = first.phase if all(r.healthy for r in found) else next(
                r.phase for r in found if not r.healthy)
            state.current_step, state.stable_hash, state.canary_hash = (
                first.current_step, first.stable_hash, first.canary_hash)
            if any(r.aborted for r in found):
                state.status = "aborted"
            elif all(r.healthy for r in found):
                state.status = "healthy"
            elif any(r.phase == "Degraded" for r in found):
                state.status = "degraded"
            else:
                state.status = "progressing"
            snapshot = {name: {"phase": r["phase"], "step": r["current_step"],
                               "stable": r["stable_hash"], "canary": r["canary_hash"]}
                        for name, r in state.rollouts.items()}
            if snapshot != state.last_snapshot:
                release.add(now, "kube.rollouts", cluster=state.cluster, rollouts=snapshot,
                            status=state.status)
                state.last_snapshot = snapshot
        await self._report_check(release)
        aborted = [s.cluster for s in release.clusters.values() if s.status == "aborted"]
        if aborted:
            await self._fail(release, f"Rollout aborted in {', '.join(aborted)}")
            return
        if release.execution.get("status") == "SUCCEEDED" and release.clusters and all(
                s.status == "healthy" for s in release.clusters.values()):
            await self._rolled_out(release)

    def _check_timeout(self, release: Release) -> None:
        elapsed = self.clock.monotonic() - release.created_mono
        if elapsed < self.cfg.release_timeout:
            return
        waiting = []
        status = release.execution.get("status")
        if status != "SUCCEEDED":
            waiting.append(f"pipeline execution ({status or 'no status yet'})")
        for s in release.clusters.values():
            if s.status != "healthy":
                waiting.append(f"{s.cluster} Rollout Healthy ({s.phase or s.error or s.status})")
        release.finish(self.clock.now(), "failed",
                       f"timed out after {self.cfg.release_timeout:g}s in state {release.state}"
                       f" waiting for: {'; '.join(waiting) or 'nothing'}")
