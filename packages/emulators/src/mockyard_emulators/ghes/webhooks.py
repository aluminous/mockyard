"""App webhooks: payloads from domain events, asynchronous ordered delivery, delivery log.

Each domain event becomes one delivery per App whose installation covers the repository and
which subscribes to the event. Deliveries are queued per app and sent by one worker task per
app, in order, never on the request path: the API and ``git push`` only wait for the payload
to be built and queued. One attempt per delivery (no automatic retry), with a timeout
(``webhook_timeout``, default 10 s). Every attempt is recorded as an immutable entity
``ghes/deliveries/<n>-<event>`` and a ``ghes.webhook.delivery`` journal event whose
correlation is the delivery GUID. Redelivery repeats the stored request (same GUID, same body)
as a new attempt marked ``redelivery``.

Organization and repository webhooks (:mod:`mockyard_emulators.ghes.repohooks`) use the same
queues and attempts; their jobs carry ``hook_id`` instead of an app (``app_id`` is ``None``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx

from mockyard_emulators.core import entity_path
from mockyard_emulators.ghes.apps import AppState
from mockyard_emulators.ghes.config import AppInstallation
from mockyard_emulators.ghes.domain import (
    CheckRunChanged,
    CheckSuiteChanged,
    DomainEvent,
    IssueCommentChanged,
    PullRequestChanged,
    Push,
    RefCreated,
    RefDeleted,
    StatusCreated,
)
from mockyard_emulators.ghes.gitexec import ZERO_SHA
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id

if TYPE_CHECKING:
    from mockyard_emulators.ghes.repohooks import Hook
    from mockyard_emulators.ghes.rest.render import Renderer
    from mockyard_emulators.ghes.service import GhesService

log = logging.getLogger(__name__)

HOOKSHOT = "GitHub-Hookshot/mockyard"
ZEN = "Keep it logically awesome."


def iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Job:
    app_id: int | None
    guid: str
    event: str
    action: str | None
    installation_id: int | None
    repository_id: int | None
    payload: dict[str, Any]
    redelivery: bool = False
    pull: tuple[int, int] | None = None
    """(repository id, PR number) when the event concerns a pull request."""
    hook_id: int | None = None
    """An organization or repository webhook (then ``app_id`` is ``None``)."""


@dataclass
class Delivery:
    id: int
    guid: str
    app_id: int | None
    hook_id: int
    event: str
    action: str | None
    installation_id: int | None
    repository_id: int | None
    url: str
    redelivery: bool
    delivered_at: str
    duration: float
    status: str
    status_code: int
    request_headers: dict[str, str]
    payload: dict[str, Any]
    body: bytes
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: str = ""
    error: str | None = None
    pull: tuple[int, int] | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    def item(self) -> dict[str, Any]:
        """``hook-delivery-item``."""
        return {
            "id": self.id,
            "guid": self.guid,
            "delivered_at": self.delivered_at,
            "redelivery": self.redelivery,
            "duration": self.duration,
            "status": self.status,
            "status_code": self.status_code,
            "event": self.event,
            "action": self.action,
            "installation_id": self.installation_id,
            "repository_id": self.repository_id,
            "throttled_at": None,
        }

    def full(self) -> dict[str, Any]:
        """``hook-delivery``."""
        return {
            **self.item(),
            "url": self.url,
            "request": {"headers": dict(self.request_headers), "payload": self.payload},
            "response": {"headers": dict(self.response_headers), "payload": self.response_body},
        }


def sign(secret: str, body: bytes) -> tuple[str, str]:
    key = secret.encode()
    return (
        "sha1=" + hmac.new(key, body, hashlib.sha1).hexdigest(),
        "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest(),
    )


def encode_body(payload: dict[str, Any], content_type: str) -> tuple[bytes, str]:
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if content_type == "form":
        return urlencode({"payload": text}).encode(), "application/x-www-form-urlencoded"
    return text.encode(), "application/json"


class WebhookDispatcher:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.deliveries: dict[int, Delivery] = {}
        self._next_id = 1
        self._queues: dict[int | str, asyncio.Queue[Job]] = {}
        self._workers: dict[int | str, asyncio.Task[None]] = {}
        self._pending = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._client: httpx.AsyncClient | None = None
        self._transport: httpx.AsyncBaseTransport | None = None

    # ----------------------------------------------------------------------- lifecycle

    async def reset(self) -> None:
        for task in self._workers.values():
            task.cancel()
        for task in self._workers.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._workers.clear()
        self._queues.clear()
        self._pending = 0
        self._idle.set()
        self.deliveries.clear()
        self._next_id = 1
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def drain(self, timeout: float = 30.0) -> bool:
        """Wait until every queued delivery has been attempted."""
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def stats(self) -> dict[str, Any]:
        return {"queued": self._pending, "deliveries": len(self.deliveries)}

    # ---------------------------------------------------------------------- dispatch

    def renderer(self) -> Renderer:
        from mockyard_emulators.ghes.rest.render import Renderer, Urls

        cfg = self.svc.config
        web = (cfg.external_url or f"http://{cfg.enterprise.hostname}").rstrip("/")
        return Renderer(self.svc, Urls(web, web.split("://", 1)[-1].split("/", 1)[0],
                                       isolated=cfg.enterprise.subdomain_isolation))

    async def handle(self, event: DomainEvent) -> None:
        """Domain-event handler (subscribed before every other handler)."""
        built = await self._payload(event)
        if built is None:
            return
        name, action, payload = built
        repo = self.svc.store.get(event.repo.owner, event.repo.name)
        if repo is None:
            return
        owner_app = None
        if isinstance(event, CheckRunChanged):
            owner_app = event.run.app_id
        elif isinstance(event, CheckSuiteChanged):
            owner_app = event.suite.app_id
        for app, inst in self.svc.apps.installations_for(repo):
            if name not in app.config.events:
                continue
            if owner_app is not None and app.id != owner_app:
                continue  # check_run / check_suite go to the app that owns the run or suite
            body = dict(payload)
            body["installation"] = {
                "id": inst.id,
                "node_id": legacy_node_id("IntegrationInstallation", inst.id),
            }
            job = self.enqueue(app, name, action, body, inst.id, repo.id)
            if job is not None and isinstance(event, PullRequestChanged | IssueCommentChanged):
                job.pull = (repo.id, event.number)
        for hook in self.svc.repo_hooks.for_repo(repo):  # organization and repository webhooks
            if hook.wants(name, action):
                job = self.enqueue_hook(hook, name, action, dict(payload), repo.id)
                if isinstance(event, PullRequestChanged | IssueCommentChanged):
                    job.pull = (repo.id, event.number)

    def enqueue(
        self,
        app: AppState,
        event: str,
        action: str | None,
        payload: dict[str, Any],
        installation_id: int | None,
        repository_id: int | None,
        *,
        guid: str | None = None,
        redelivery: bool = False,
    ) -> Job | None:
        if not app.hook_url or not app.config.webhook.active:
            return None
        job = Job(app.id, guid or str(uuid.uuid4()), event, action, installation_id,
                  repository_id, payload, redelivery)
        self._queue(app.id, job)
        return job

    def enqueue_hook(self, hook: Hook, event: str, action: str | None, payload: dict[str, Any],
                     repository_id: int | None, *, guid: str | None = None,
                     redelivery: bool = False) -> Job:
        """Queue a delivery for an organization or repository webhook (one queue per hook)."""
        job = Job(None, guid or str(uuid.uuid4()), event, action, None, repository_id, payload,
                  redelivery, hook_id=hook.id)
        self._queue(f"hook-{hook.id}", job)
        return job

    def _queue(self, key: int | str, job: Job) -> None:
        queue = self._queues.get(key)
        if queue is None:
            queue = self._queues[key] = asyncio.Queue()
        self._pending += 1
        self._idle.clear()
        queue.put_nowait(job)
        if key not in self._workers or self._workers[key].done():
            self._workers[key] = asyncio.create_task(self._worker(key), name=f"webhooks-{key}")

    async def _worker(self, app_id: int | str) -> None:
        queue = self._queues[app_id]
        while True:
            job = await queue.get()
            try:
                await self._attempt(job)
            except Exception:  # never let one delivery stop the queue
                log.exception("webhook delivery failed unexpectedly")
            finally:
                self._pending -= 1
                if self._pending <= 0:
                    self._pending = 0
                    self._idle.set()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, follow_redirects=False)
        return self._client

    async def _attempt(self, job: Job) -> Delivery | None:
        cfg = self.svc.config
        hook = None
        if job.hook_id is not None:  # organization or repository webhook
            hook = self.svc.repo_hooks.hooks.get(job.hook_id)
            if hook is None:
                return None  # deleted while queued
            url, secret, content_type = hook.url, hook.secret, hook.content_type
            hook_id, target_id, target_type = hook.id, hook.target_id, hook.scope
        else:
            app = self.svc.apps.apps[job.app_id]  # type: ignore[index]
            url, secret, content_type = app.hook_url or "", app.hook_secret, app.hook_content_type
            hook_id, target_id, target_type = app.hook_id, app.id, "integration"
        body, ctype = encode_body(job.payload, content_type)
        headers = {
            "Accept": "*/*",
            "User-Agent": HOOKSHOT,
            "X-GitHub-Event": job.event,
            "X-GitHub-Delivery": job.guid,
            "X-GitHub-Hook-ID": str(hook_id),
            "X-GitHub-Hook-Installation-Target-ID": str(target_id),
            "X-GitHub-Hook-Installation-Target-Type": target_type,
            "X-GitHub-Enterprise-Host": cfg.enterprise.hostname,
            "X-GitHub-Enterprise-Version": cfg.version,
            "Content-Type": ctype,
        }
        if secret:
            sha1, sha256 = sign(secret, body)
            headers["X-Hub-Signature"] = sha1
            headers["X-Hub-Signature-256"] = sha256
        started = time.monotonic()
        delivered_at = iso_now()
        status, code, resp_headers, resp_body, error = "", 0, {}, "", None
        try:
            resp = await self._http().post(url, content=body, headers=headers,
                                           timeout=cfg.webhook_timeout)
            code = resp.status_code
            resp_headers = {k: v for k, v in resp.headers.items()}
            resp_body = resp.text[:64 * 1024]
            status = "OK" if 200 <= code < 300 else f"Invalid HTTP Response: {code}"
        except httpx.TimeoutException:
            status, error = "timed out", "timed out"
        except httpx.HTTPError as exc:
            status, error = "failed to connect to host", f"{type(exc).__name__}: {exc}"
        duration = round(time.monotonic() - started, 3)
        delivery = Delivery(
            id=self._next_id,
            guid=job.guid,
            app_id=job.app_id,
            hook_id=hook_id,
            event=job.event,
            action=job.action,
            installation_id=job.installation_id,
            repository_id=job.repository_id,
            url=url,
            redelivery=job.redelivery,
            delivered_at=delivered_at,
            duration=duration,
            status=status,
            status_code=code,
            request_headers=headers,
            payload=job.payload,
            body=body,
            response_headers=resp_headers,
            response_body=resp_body,
            error=error,
            pull=job.pull,
        )
        self._next_id += 1
        self.deliveries[delivery.id] = delivery
        path = entity_path("ghes", "deliveries", f"{delivery.id}-{job.event}")
        self.svc.sink.emit(
            "ghes.webhook.delivery",
            {"id": delivery.id, "event": job.event, "action": job.action, "app_id": job.app_id,
             "hook_id": hook_id, "target_type": target_type, "status": status,
             "status_code": code, "redelivery": job.redelivery, "duration": duration},
            entity=path,
            state={**delivery.full(), "app_id": job.app_id, "hook_id": hook_id,
                   "target_type": target_type, "error": error},
            correlation=job.guid,
        )
        if hook is not None:
            self.svc.repo_hooks.note_response(hook, code, status)
        if job.pull is not None:
            self.svc.pulls.add_delivery(*job.pull, path)
        return delivery

    # ---------------------------------------------------------------- on demand

    def redeliver(self, delivery_id: int) -> Job | None:
        old = self.deliveries.get(delivery_id)
        if old is None:
            return None
        if old.app_id is None:  # organization or repository webhook
            hook = self.svc.repo_hooks.hooks.get(old.hook_id)
            if hook is None or not hook.active:
                return None
            job = self.enqueue_hook(hook, old.event, old.action, old.payload, old.repository_id,
                                    guid=old.guid, redelivery=True)
            job.pull = old.pull
            return job
        app = self.svc.apps.apps[old.app_id]
        job = self.enqueue(app, old.event, old.action, old.payload, old.installation_id,
                           old.repository_id, guid=old.guid, redelivery=True)
        if job is not None:
            job.pull = old.pull
        return job

    def ping(self, app: AppState) -> Job | None:
        r = self.renderer()
        hook = {
            "type": "App",
            "id": app.hook_id,
            "name": "web",
            "active": app.config.webhook.active,
            "events": list(app.config.events),
            "config": self.hook_config(app),
            "updated_at": app.config.created_at,
            "created_at": app.config.created_at,
            "app_id": app.id,
            "deliveries_url": f"{r.u.api}/app/hook/deliveries",
        }
        payload = {"zen": ZEN, "hook_id": app.hook_id, "hook": hook}
        return self.enqueue(app, "ping", None, payload, None, None)

    def ping_hook(self, hook: Hook, sender: Identity) -> Job | None:
        """The ``ping`` of an organization or repository webhook."""
        if not hook.active or not hook.url:
            return None
        r = self.renderer()
        payload: dict[str, Any] = {"zen": ZEN, "hook_id": hook.id,
                                   "hook": self.svc.repo_hooks.render(r, hook)}
        repo_id = hook.repo_id
        repo = next((x for x in self.svc.store.all() if x.id == repo_id), None)
        if repo is not None:
            payload.update(self._common(r, repo, sender))
        else:
            org = self.svc.account(hook.owner)
            if org is not None:
                payload["organization"] = r.org_simple(org)
            payload["sender"] = self._sender(r, sender)
        return self.enqueue_hook(hook, "ping", None, payload, repo_id)

    def installation_event(self, app: AppState, inst: AppInstallation, action: str,
                           sender: Identity) -> Job | None:
        r = self.renderer()
        payload: dict[str, Any] = {
            "action": action,
            "installation": r.installation(app, inst),
            "sender": self._sender(r, sender),
            "enterprise": r.enterprise(),
        }
        repos = self.svc.apps.installation_repos(inst)
        payload["repositories"] = [
            {"id": x.id, "node_id": x.node_id, "name": x.name, "full_name": x.full_name,
             "private": x.private} for x in repos
        ]
        payload["requester"] = None
        return self.enqueue(app, "installation", action, payload, inst.id, None)

    @staticmethod
    def hook_config(app: AppState) -> dict[str, Any]:
        out: dict[str, Any] = {
            "content_type": app.hook_content_type,
            "insecure_ssl": app.hook_insecure_ssl,
            "url": app.hook_url or "",
        }
        if app.hook_secret:
            out["secret"] = "********"
        return out

    # ------------------------------------------------------------------- payloads

    def _sender(self, r: Renderer, identity: Identity) -> dict[str, Any]:
        return r.user_or_ghost(identity.login or "ghost")

    def _common(self, r: Renderer, repo: RepoMeta, identity: Identity,
                push_style: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out["repository"] = self.repository(r, repo, push_style)
        owner = self.svc.account(repo.owner)
        if owner is not None and owner.type == "Organization":
            out["organization"] = r.org_simple(owner)
        out["enterprise"] = r.enterprise()
        out["sender"] = self._sender(r, identity)
        return out

    def repository(self, r: Renderer, repo: RepoMeta, push_style: bool) -> dict[str, Any]:
        out = r.full_repository(repo, Identity("anonymous"))
        out.pop("permissions", None)
        out.pop("organization", None)
        out["custom_properties"] = {}
        if push_style:
            # Push payloads carry unix timestamps, the owner login as ``organization``, and
            # ``stargazers``/``master_branch`` (schema of webhook-push.repository).
            def ts(v: str) -> int:
                return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp())

            out["created_at"] = ts(repo.created_at)
            out["pushed_at"] = ts(repo.pushed_at)
            out["stargazers"] = 0
            out["master_branch"] = repo.default_branch
            owner = self.svc.account(repo.owner)
            if owner is not None and owner.type == "Organization":
                out["organization"] = owner.login
        return out

    async def _payload(
        self, event: DomainEvent
    ) -> tuple[str, str | None, dict[str, Any]] | None:
        repo = self.svc.store.get(event.repo.owner, event.repo.name)
        if repo is None:
            return None
        r = self.renderer()
        build = getattr(event, "webhook_payload", None)
        if build is not None:  # events defined outside this module (releases)
            return build(self, r, repo)  # type: ignore[no-any-return]
        builder = getattr(event, "webhook", None)  # events that build their own payload
        if builder is not None:
            return await builder(self, r, repo)
        if isinstance(event, CheckRunChanged):
            payload = {"action": event.action,
                       "check_run": self._check_run(r, repo, event.run, event.suite)}
            if event.action == "requested_action":
                payload["requested_action"] = {"identifier": event.requested_action}
            payload.update(self._common(r, repo, event.actor))
            return "check_run", event.action, payload
        if isinstance(event, CheckSuiteChanged):
            head = await self.svc.store.git(repo).read_commit(event.suite.head_sha)
            runs = self.svc.checks.latest(self.svc.checks.runs_for(repo,
                                                                   suite_id=event.suite.id))
            suite = r.check_suite(repo, event.suite, head, len(runs), Identity("anonymous"))
            suite.pop("repository", None)
            payload = {"action": event.action, "check_suite": suite}
            payload.update(self._common(r, repo, event.actor))
            return "check_suite", event.action, payload
        if isinstance(event, StatusCreated):
            return "status", None, await self._status(r, repo, event)
        if isinstance(event, Push):
            return "push", None, self._push(r, repo, event)
        if isinstance(event, RefCreated | RefDeleted):
            name = "create" if isinstance(event, RefCreated) else "delete"
            ref_type = "tag" if event.ref.startswith("refs/tags/") else "branch"
            short = event.ref.split("/", 2)[-1]
            payload: dict[str, Any] = {"ref": short, "ref_type": ref_type}
            if name == "create":
                payload["master_branch"] = repo.default_branch
                payload["description"] = repo.description
            payload["pusher_type"] = "user"
            payload.update(self._common(r, repo, event.actor))
            return name, None, payload
        if isinstance(event, PullRequestChanged):
            pr = event.pull
            payload = {"action": event.action, "number": pr.number}
            if event.action == "edited":
                payload["changes"] = event.changes
            if event.action == "synchronize":
                payload["before"] = event.before
                payload["after"] = event.after
            pr_json = r.pull_request(repo, pr, Identity("anonymous"))
            pr_json.update(
                {
                    "allow_auto_merge": False,
                    "allow_update_branch": False,
                    "delete_branch_on_merge": False,
                    "merge_commit_message": "PR_TITLE",
                    "merge_commit_title": "MERGE_MESSAGE",
                    "squash_merge_commit_message": "COMMIT_MESSAGES",
                    "squash_merge_commit_title": "COMMIT_OR_PR_TITLE",
                    "use_squash_pr_title_as_default": False,
                }
            )
            for side in ("head", "base"):
                pr_json[side]["repo"] = self.repository(r, repo, False)
            payload["pull_request"] = pr_json
            extra = getattr(event, "webhook_extra", None)
            if extra is not None:  # labeled / unlabeled: ``label``
                payload.update(extra(r, repo))
            payload.update(self._common(r, repo, event.actor))
            return "pull_request", event.action, payload
        if isinstance(event, IssueCommentChanged):
            payload = {"action": event.action}
            if event.action == "edited":
                payload["changes"] = event.changes
            payload["issue"] = r.issue_for_pull(repo, event.pull)
            payload["comment"] = r.issue_comment(repo, event.comment)
            payload.update(self._common(r, repo, event.actor))
            return "issue_comment", event.action, payload
        return None

    def _push(self, r: Renderer, repo: RepoMeta, e: Push) -> dict[str, Any]:
        web = r.u.repo_web(repo)

        def commit(c: Any) -> dict[str, Any]:
            def person(p: Any) -> dict[str, Any]:
                out = {"name": p.name, "email": p.email}
                acct = self.svc.user_by_email(p.email)
                if acct is not None:
                    out["username"] = acct.login
                return out

            return {
                "id": c.sha,
                "tree_id": c.tree,
                "distinct": True,
                "message": c.message.rstrip("\n"),
                "timestamp": c.author.date,
                "url": f"{web}/commit/{c.sha}",
                "author": person(c.author),
                "committer": person(c.committer),
                "added": list(c.added),
                "removed": list(c.removed),
                "modified": list(c.modified),
            }

        if e.created:
            compare = f"{web}/compare/{e.ref.split('/', 2)[-1]}"
        elif e.deleted:
            compare = f"{web}/compare/{e.before[:12]}...{ZERO_SHA[:12]}"
        else:
            compare = f"{web}/compare/{e.before[:12]}...{e.after[:12]}"
        pusher_acct = self.svc.account(e.actor.login or "")
        pusher: dict[str, Any] = {"name": e.actor.login or "ghost"}
        if pusher_acct is not None:
            pusher["email"] = self.svc.email_of(pusher_acct)
        payload: dict[str, Any] = {
            "ref": e.ref,
            "before": e.before,
            "after": e.after,
            "created": e.created,
            "deleted": e.deleted,
            "forced": e.forced,
            "base_ref": None,
            "compare": compare,
            "commits": [commit(c) for c in e.commits],
            "head_commit": commit(e.head_commit) if e.head_commit is not None else None,
            "pusher": pusher,
        }
        payload.update(self._common(r, repo, e.actor, push_style=True))
        return payload

    def _check_run(self, r: Renderer, repo: RepoMeta, run: Any, suite: Any) -> dict[str, Any]:
        out = r.check_run(repo, run)
        out["check_suite"] = {
            "id": suite.id,
            "node_id": legacy_node_id("CheckSuite", suite.id),
            "head_branch": suite.head_branch,
            "head_sha": suite.head_sha,
            "status": suite.status,
            "conclusion": suite.conclusion,
            "url": f"{r.u.repo_api(repo)}/check-suites/{suite.id}",
            "before": suite.before,
            "after": suite.after,
            "pull_requests": r.pull_requests_minimal(repo, suite.head_sha),
            "app": out["app"],
            "created_at": suite.created_at,
            "updated_at": suite.updated_at,
        }
        return out

    async def _status(self, r: Renderer, repo: RepoMeta, event: StatusCreated) -> dict[str, Any]:
        st = event.status
        git = self.svc.store.git(repo)
        commit = r.commit(repo, await git.read_commit(st.sha))
        branches = [
            {"name": ref.name[len("refs/heads/"):],
             "commit": {"sha": ref.sha, "url": f"{r.u.repo_api(repo)}/commits/{ref.sha}"},
             "protected": self.svc.protection.for_ref(repo, ref.name) is not None}
            for ref in await git.refs("refs/heads/") if ref.sha == st.sha
        ]
        creator = self.svc.account(st.creator)
        payload: dict[str, Any] = {
            "id": st.id,
            "sha": st.sha,
            "name": repo.full_name,
            "target_url": st.target_url,
            "avatar_url": r.u.avatar("u", creator.id) if creator else None,
            "context": st.context,
            "description": st.description,
            "state": st.state,
            "commit": commit,
            "branches": branches,
            "created_at": st.created_at,
            "updated_at": st.updated_at,
        }
        payload.update(self._common(r, repo, event.actor))
        return payload
