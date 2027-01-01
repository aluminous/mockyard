"""Checks API (check suites and check runs) and commit statuses.

A check suite belongs to one (head sha, App) pair. Suites are created when commits are pushed
to a repository where an installed App has the ``checks`` permission (unless the repository's
``auto_trigger_checks`` preference for that app is off), on ``POST /check-suites``, and
implicitly by the first check run for a sha and app. A suite's status and conclusion are
derived from its runs. Check runs are created and updated only by App installations whose app
has ``checks: write``, and only the app that created a run may change it.
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mockyard_emulators.core import entity_path
from mockyard_emulators.ghes.domain import (
    CheckRunChanged,
    CheckSuiteChanged,
    Push,
    RepoRef,
    StatusCreated,
)
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.repos import RepoMeta

if TYPE_CHECKING:
    from mockyard_emulators.ghes.service import GhesService

RUN_STATUSES = ("queued", "in_progress", "completed")
CONCLUSIONS = ("action_required", "cancelled", "failure", "neutral", "success", "skipped",
               "timed_out")
CONCLUSION_PRECEDENCE = ("action_required", "failure", "timed_out", "cancelled", "neutral",
                         "success", "skipped")
"""Suite conclusion = the first of these any of its runs has (assumed)."""
FAILING = frozenset({"action_required", "failure", "timed_out", "cancelled"})
STATUS_STATES = ("error", "failure", "pending", "success")
MAX_ANNOTATIONS_PER_REQUEST = 50
MAX_ACTIONS = 3
MAX_STATUSES_PER_CONTEXT = 1000


def _error(status: int, message: str, errors: list[dict[str, Any]] | None = None) -> Exception:
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(status, message, errors)


@dataclass
class CheckSuite:
    id: int
    repo_id: int
    app_id: int
    head_sha: str
    head_branch: str | None
    before: str | None
    after: str | None
    created_at: str
    updated_at: str
    status: str = "queued"
    conclusion: str | None = None

    def snapshot(self) -> CheckSuite:
        return copy.copy(self)


@dataclass
class CheckRun:
    id: int
    repo_id: int
    suite_id: int
    app_id: int
    name: str
    head_sha: str
    created_at: str
    status: str = "queued"
    conclusion: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    details_url: str | None = None
    external_id: str = ""
    output: dict[str, Any] = field(default_factory=dict)
    annotations: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)

    def snapshot(self) -> CheckRun:
        out = copy.copy(self)
        out.output = dict(self.output)
        out.annotations = list(self.annotations)
        out.actions = list(self.actions)
        return out


@dataclass
class CommitStatus:
    id: int
    repo_id: int
    sha: str
    state: str
    context: str
    description: str | None
    target_url: str | None
    creator: str
    created_at: str
    updated_at: str


@dataclass
class _State:
    suites: dict[int, CheckSuite] = field(default_factory=dict)
    runs: dict[int, CheckRun] = field(default_factory=dict)
    statuses: dict[int, CommitStatus] = field(default_factory=dict)
    preferences: dict[int, dict[int, bool]] = field(default_factory=dict)
    suite_ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    run_ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    status_ids: itertools.count = field(default_factory=lambda: itertools.count(1))


class ChecksService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.state = _State()

    def reset(self) -> None:
        self.state = _State()

    def drop_repo(self, repo: RepoMeta) -> None:
        st = self.state
        st.suites = {k: v for k, v in st.suites.items() if v.repo_id != repo.id}
        st.runs = {k: v for k, v in st.runs.items() if v.repo_id != repo.id}
        st.statuses = {k: v for k, v in st.statuses.items() if v.repo_id != repo.id}
        st.preferences.pop(repo.id, None)

    # ------------------------------------------------------------------------ lookups

    def suite(self, repo: RepoMeta, suite_id: int) -> CheckSuite | None:
        s = self.state.suites.get(suite_id)
        return s if s is not None and s.repo_id == repo.id else None

    def run(self, repo: RepoMeta, run_id: int) -> CheckRun | None:
        r = self.state.runs.get(run_id)
        return r if r is not None and r.repo_id == repo.id else None

    def suites_for(self, repo: RepoMeta, sha: str) -> list[CheckSuite]:
        return [s for _, s in sorted(self.state.suites.items())
                if s.repo_id == repo.id and s.head_sha == sha]

    def runs_for(self, repo: RepoMeta, *, sha: str | None = None,
                 suite_id: int | None = None) -> list[CheckRun]:
        return [r for _, r in sorted(self.state.runs.items())
                if r.repo_id == repo.id and (sha is None or r.head_sha == sha)
                and (suite_id is None or r.suite_id == suite_id)]

    @staticmethod
    def latest(runs: list[CheckRun]) -> list[CheckRun]:
        """``filter=latest``: the most recent run per (app, name)."""
        best: dict[tuple[int, str], CheckRun] = {}
        for r in runs:
            key = (r.app_id, r.name)
            if key not in best or r.id > best[key].id:
                best[key] = r
        return sorted(best.values(), key=lambda r: r.id)

    def statuses_for(self, repo: RepoMeta, sha: str) -> list[CommitStatus]:
        """Newest first (the description: "reverse chronological order")."""
        return sorted((s for s in self.state.statuses.values()
                       if s.repo_id == repo.id and s.sha == sha), key=lambda s: -s.id)

    def latest_statuses(self, repo: RepoMeta, sha: str) -> list[CommitStatus]:
        seen: dict[str, CommitStatus] = {}
        for s in self.statuses_for(repo, sha):
            seen.setdefault(s.context.lower(), s)
        return sorted(seen.values(), key=lambda s: s.id)

    def combined_state(self, repo: RepoMeta, sha: str) -> str:
        """The description of ``repos/get-combined-status-for-ref``: failure if any context is
        error or failure, pending if there are none or one is pending, else success."""
        latest = self.latest_statuses(repo, sha)
        if any(s.state in ("error", "failure") for s in latest):
            return "failure"
        if not latest or any(s.state == "pending" for s in latest):
            return "pending"
        return "success"

    def auto_trigger(self, repo: RepoMeta, app_id: int) -> bool:
        return self.state.preferences.get(repo.id, {}).get(app_id, True)

    # ----------------------------------------------------------------------- reporting

    @staticmethod
    def run_entity(repo: RepoMeta, run_id: int) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "check-runs", run_id)

    @staticmethod
    def suite_entity(repo: RepoMeta, suite_id: int) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "check-suites", suite_id)

    def _app_slug(self, app_id: int) -> str:
        app = self.svc.apps.apps.get(app_id)
        return app.slug if app else str(app_id)

    def run_summary(self, r: CheckRun) -> dict[str, Any]:
        return {
            "id": r.id,
            "name": r.name,
            "app": self._app_slug(r.app_id),
            "status": r.status,
            "conclusion": r.conclusion,
            "started_at": r.started_at,
            "completed_at": r.completed_at,
            "title": r.output.get("title"),
            "details_url": r.details_url,
        }

    def _emit_run(self, repo: RepoMeta, r: CheckRun, action: str, identity: Identity,
                  request_id: str | None) -> None:
        state = {
            **self.run_summary(r),
            "head_sha": r.head_sha,
            "check_suite_id": r.suite_id,
            "external_id": r.external_id,
            "summary": r.output.get("summary"),
            "text": r.output.get("text"),
            "annotations": [dict(a) for a in r.annotations],
            "actions": [dict(a) for a in r.actions],
            "created_at": r.created_at,
        }
        self.svc.sink.emit(
            f"ghes.check_run.{action}",
            {"repo": repo.full_name, "id": r.id, "name": r.name, "head_sha": r.head_sha,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.run_entity(repo, r.id), state=state, correlation=request_id,
        )

    def _emit_suite(self, repo: RepoMeta, s: CheckSuite, action: str,
                    request_id: str | None) -> None:
        runs = self.runs_for(repo, suite_id=s.id)
        self.svc.sink.emit(
            f"ghes.check_suite.{action}",
            {"repo": repo.full_name, "id": s.id, "head_sha": s.head_sha,
             "request_id": request_id},
            entity=self.suite_entity(repo, s.id),
            state={
                "id": s.id,
                "app": self._app_slug(s.app_id),
                "head_sha": s.head_sha,
                "head_branch": s.head_branch,
                "status": s.status,
                "conclusion": s.conclusion,
                "before": s.before,
                "after": s.after,
                "check_runs": [{"id": r.id, "name": r.name, "status": r.status,
                                "conclusion": r.conclusion} for r in runs],
                "created_at": s.created_at,
                "updated_at": s.updated_at,
            },
            correlation=request_id,
        )

    def _touch_pulls(self, repo: RepoMeta, sha: str, completed: CheckRun | None = None,
                     identity: Identity | None = None) -> None:
        """Re-emit every PR whose head is ``sha`` (its ``checks`` section changed)."""
        for pr in self.svc.pulls.for_repo(repo):
            if pr.head_sha != sha:
                continue
            if completed is not None and identity is not None:
                self.svc.pulls.note(repo, pr, "check_completed", identity, {
                    "name": completed.name, "app": self._app_slug(completed.app_id),
                    "conclusion": completed.conclusion, "check_run_id": completed.id})
            else:
                self.svc.pulls.reemit(repo, pr)

    def ref_obj(self, repo: RepoMeta) -> RepoRef:
        return RepoRef(repo.id, repo.owner, repo.name)

    # -------------------------------------------------------------------------- suites

    def _branch_for(self, repo: RepoMeta, refs: dict[str, str], sha: str) -> str | None:
        """The default branch if it points at ``sha``, else the first such branch."""
        if refs.get(f"refs/heads/{repo.default_branch}") == sha:
            return repo.default_branch
        for name, value in sorted(refs.items()):
            if value == sha and name.startswith("refs/heads/"):
                return name[len("refs/heads/") :]
        return None

    async def _new_suite(self, repo: RepoMeta, app_id: int, sha: str, *, branch: str | None,
                         before: str | None, after: str | None) -> CheckSuite:
        now = self.svc.clock()
        if branch is None:
            refs = {r.name: r.sha for r in await self.svc.store.git(repo).refs("refs/heads/")}
            branch = self._branch_for(repo, refs, sha)
        s = CheckSuite(next(self.state.suite_ids), repo.id, app_id, sha, branch, before,
                       after if after is not None else sha, now, now)
        self.state.suites[s.id] = s
        return s

    def find_suite(self, repo: RepoMeta, app_id: int, sha: str) -> CheckSuite | None:
        for s in self.suites_for(repo, sha):
            if s.app_id == app_id:
                return s
        return None

    async def on_push(self, event: Push) -> None:
        """Domain-event handler: a branch push requests a suite per checks-enabled App."""
        repo = self.svc.store.get(event.repo.owner, event.repo.name)
        if repo is None or event.deleted or not event.ref.startswith("refs/heads/"):
            return
        if await self.svc.store.git(repo).object_type(event.after) != "commit":
            return
        branch = event.ref[len("refs/heads/") :]
        for app, _inst in self.svc.apps.installations_for(repo):
            if app.config.permissions.get("checks") not in ("read", "write", "admin"):
                continue
            if not self.auto_trigger(repo, app.id):
                continue
            if self.find_suite(repo, app.id, event.after) is not None:
                continue
            s = await self._new_suite(repo, app.id, event.after, branch=branch,
                                      before=event.before, after=event.after)
            self._emit_suite(repo, s, "requested", event.request_id)
            await self.svc.events.publish(CheckSuiteChanged(
                self.ref_obj(repo), event.actor, event.origin, event.request_id,
                action="requested", suite=s.snapshot()))

    async def create_suite(self, repo: RepoMeta, identity: Identity, head_sha: str,
                           request_id: str | None) -> tuple[CheckSuite, bool]:
        app_id = self._require_checks_writer(repo, identity)
        sha = await self._commit(repo, head_sha)
        existing = self.find_suite(repo, app_id, sha)
        if existing is not None:
            return existing, False
        s = await self._new_suite(repo, app_id, sha, branch=None, before=None, after=sha)
        self._emit_suite(repo, s, "created", request_id)
        return s, True

    async def rerequest_suite(self, repo: RepoMeta, s: CheckSuite, identity: Identity,
                              request_id: str | None) -> None:
        if identity.kind == "installation" and identity.app_id != s.app_id:
            raise _error(403, "Resource not accessible by integration")
        self._reset_suite(s)
        self._emit_suite(repo, s, "rerequested", request_id)
        await self.svc.events.publish(CheckSuiteChanged(
            self.ref_obj(repo), identity, "rest", request_id, action="rerequested",
            suite=s.snapshot()))

    def _reset_suite(self, s: CheckSuite) -> None:
        """Re-request: "status is reset to queued and the conclusion is cleared"."""
        s.status, s.conclusion = "queued", None
        s.updated_at = self.svc.clock()

    async def _derive(self, repo: RepoMeta, s: CheckSuite, identity: Identity,
                      request_id: str | None) -> None:
        """Suite status/conclusion from its latest runs, after a run was created or updated
        (so a re-requested suite stays ``queued`` until its app touches a run again)."""
        runs = self.latest(self.runs_for(repo, suite_id=s.id))
        if not runs:
            return
        before = (s.status, s.conclusion)
        if all(r.status == "completed" for r in runs):
            s.status = "completed"
            got = {r.conclusion for r in runs}
            s.conclusion = next((c for c in CONCLUSION_PRECEDENCE if c in got), "neutral")
        elif any(r.status == "in_progress" for r in runs):
            s.status, s.conclusion = "in_progress", None
        else:
            s.status, s.conclusion = "queued", None
        if (s.status, s.conclusion) == before:
            return
        s.updated_at = self.svc.clock()
        self._emit_suite(repo, s, "completed" if s.status == "completed" else "updated",
                         request_id)
        if s.status == "completed":
            await self.svc.events.publish(CheckSuiteChanged(
                self.ref_obj(repo), identity, "rest", request_id, action="completed",
                suite=s.snapshot()))

    def set_preferences(self, repo: RepoMeta, items: list[dict[str, Any]]) -> dict[int, bool]:
        prefs = self.state.preferences.setdefault(repo.id, {})
        for item in items:
            prefs[int(item["app_id"])] = bool(item.get("setting", True))
        return dict(prefs)

    def preferences(self, repo: RepoMeta) -> list[dict[str, Any]]:
        prefs = self.state.preferences.get(repo.id, {})
        return [{"app_id": a, "setting": v} for a, v in sorted(prefs.items())]

    # ---------------------------------------------------------------------------- runs

    def _require_checks_writer(self, repo: RepoMeta, identity: Identity) -> int:
        """Only App installations whose app has ``checks: write`` may write checks."""
        if identity.kind != "installation" or identity.app_id is None:
            raise _error(403, "You must authenticate via a GitHub App.")
        if not self.svc.can_write(repo, identity, "checks"):
            raise _error(403, "Resource not accessible by integration")
        return identity.app_id

    async def _commit(self, repo: RepoMeta, sha: Any) -> str:
        if not isinstance(sha, str) or not sha:
            raise _error(422, "Validation Failed", [
                {"resource": "CheckRun", "field": "head_sha", "code": "missing_field"}])
        found = await self.svc.store.git(repo).resolve_commit(sha)
        if found is None or not found.startswith(sha.lower()):
            raise _error(422, "No commit found for SHA: " + sha)
        return found

    def _apply(self, r: CheckRun, body: dict[str, Any], *, creating: bool) -> bool:
        """Apply create/update fields; returns True when the run became completed."""
        def field_error(name: str, code: str = "invalid", message: str | None = None) -> None:
            err: dict[str, Any] = {"resource": "CheckRun", "field": name, "code": code}
            if message:
                err["message"] = message
            raise _error(422, "Validation Failed", [err])

        was_completed = r.status == "completed"
        now = self.svc.clock()
        if "name" in body:
            if not isinstance(body["name"], str) or not body["name"]:
                field_error("name", "missing_field")
            r.name = body["name"]
        for key in ("details_url", "external_id"):
            if key in body and body[key] is not None:
                if not isinstance(body[key], str):
                    field_error(key)
                setattr(r, key, body[key])
        status = body.get("status")
        conclusion = body.get("conclusion")
        if status is not None and status not in RUN_STATUSES:
            if status in ("waiting", "requested", "pending"):
                field_error("status", message="Only GitHub Actions can set a status of "
                                              "waiting, pending, or requested.")
            field_error("status")
        if conclusion is not None:
            if conclusion not in CONCLUSIONS:
                field_error("conclusion")
            status = "completed"  # "Providing conclusion will automatically set the status"
        if (status == "completed" or body.get("completed_at")) and conclusion is None \
                and r.conclusion is None:
            field_error("conclusion", "missing_field",
                        "conclusion is required when status is completed")
        if was_completed and status in ("queued", "in_progress"):
            r.conclusion, r.completed_at = None, None
        if status is not None:
            r.status = status
        if conclusion is not None:
            r.conclusion = conclusion
        if body.get("started_at"):
            r.started_at = body["started_at"]
        elif r.started_at is None and (creating or r.status != "queued"):
            r.started_at = now
        if r.status == "completed":
            r.completed_at = body.get("completed_at") or r.completed_at or now
        output = body.get("output")
        if output is not None:
            if not isinstance(output, dict):
                field_error("output")
            if creating and ("title" not in output or "summary" not in output):
                field_error("output", "missing_field", "output requires title and summary")
            if not creating and "summary" not in output:
                field_error("output", "missing_field", "output requires summary")
            for key in ("title", "summary", "text"):
                if key in output:
                    value = output[key]
                    if value is not None and (not isinstance(value, str) or len(value) > 65535):
                        field_error(f"output.{key}")
                    r.output[key] = value
            if "images" in output:
                r.output["images"] = list(output["images"] or [])
            annotations = output.get("annotations") or []
            if not isinstance(annotations, list) or len(annotations) > MAX_ANNOTATIONS_PER_REQUEST:
                field_error("output.annotations", message="A maximum of 50 annotations per "
                                                          "request is allowed.")
            for a in annotations:
                need = ("path", "start_line", "end_line", "annotation_level", "message")
                if not isinstance(a, dict) or any(k not in a for k in need) or \
                        a["annotation_level"] not in ("notice", "warning", "failure"):
                    field_error("output.annotations")
                r.annotations.append({k: a.get(k) for k in (
                    "path", "start_line", "end_line", "start_column", "end_column",
                    "annotation_level", "title", "message", "raw_details")})
        if "actions" in body:
            actions = body["actions"] or []
            if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
                field_error("actions", message="A maximum of three actions are accepted.")
            for a in actions:
                if not isinstance(a, dict) or any(
                    not isinstance(a.get(k), str) or len(a[k]) > limit
                    for k, limit in (("label", 20), ("description", 40), ("identifier", 20))
                ):
                    field_error("actions")
            r.actions = [{"label": a["label"], "description": a["description"],
                          "identifier": a["identifier"]} for a in actions]
        return r.status == "completed" and not was_completed

    async def create_run(self, repo: RepoMeta, identity: Identity, body: dict[str, Any],
                         request_id: str | None) -> CheckRun:
        app_id = self._require_checks_writer(repo, identity)
        if not isinstance(body.get("name"), str) or not body["name"]:
            raise _error(422, "Invalid request.\n\n\"name\" wasn't supplied.")
        sha = await self._commit(repo, body.get("head_sha"))
        suite = self.find_suite(repo, app_id, sha)
        if suite is None:
            suite = await self._new_suite(repo, app_id, sha, branch=None, before=None,
                                          after=sha)
            self._emit_suite(repo, suite, "created", request_id)
        app = self.svc.apps.apps[app_id]
        r = CheckRun(next(self.state.run_ids), repo.id, suite.id, app_id, body["name"], sha,
                     self.svc.clock(),
                     details_url=f"{self.svc.webhooks.renderer().u.web}/apps/{app.slug}")
        completed = self._apply(r, body, creating=True)
        self.state.runs[r.id] = r
        self._emit_run(repo, r, "created", identity, request_id)
        await self._publish_run(repo, r, "created", identity, request_id)
        if completed:
            await self._publish_run(repo, r, "completed", identity, request_id)
        self._touch_pulls(repo, sha, r if completed else None, identity)
        await self._derive(repo, suite, identity, request_id)
        return r

    async def update_run(self, repo: RepoMeta, r: CheckRun, identity: Identity,
                         body: dict[str, Any], request_id: str | None) -> CheckRun:
        app_id = self._require_checks_writer(repo, identity)
        if app_id != r.app_id:
            raise _error(403, f"Invalid app_id `{app_id}` - check run can only be modified "
                              "by the GitHub App that created it.")
        completed = self._apply(r, body, creating=False)
        self._emit_run(repo, r, "completed" if completed else "updated", identity, request_id)
        if completed:
            await self._publish_run(repo, r, "completed", identity, request_id)
        self._touch_pulls(repo, r.head_sha, r if completed else None, identity)
        suite = self.state.suites[r.suite_id]
        await self._derive(repo, suite, identity, request_id)
        return r

    async def rerequest_run(self, repo: RepoMeta, r: CheckRun, identity: Identity,
                            request_id: str | None) -> None:
        if identity.kind == "installation" and identity.app_id != r.app_id:
            raise _error(403, "Resource not accessible by integration")
        if r.status != "completed":
            raise _error(422, "This check run is not rerequestable")
        suite = self.state.suites[r.suite_id]
        self._reset_suite(suite)
        self._emit_suite(repo, suite, "rerequested", request_id)
        self._emit_run(repo, r, "rerequested", identity, request_id)
        await self._publish_run(repo, r, "rerequested", identity, request_id)

    async def request_action(self, repo: RepoMeta, r: CheckRun, identifier: str,
                             identity: Identity, request_id: str | None) -> None:
        """What GitHub's UI does when a user clicks a check run action button."""
        if identifier not in {a["identifier"] for a in r.actions}:
            raise _error(422, f"Check run {r.id} has no action {identifier!r}")
        self._emit_run(repo, r, "requested_action", identity, request_id)
        await self._publish_run(repo, r, "requested_action", identity, request_id,
                                requested_action=identifier)

    async def _publish_run(self, repo: RepoMeta, r: CheckRun, action: str, identity: Identity,
                           request_id: str | None, requested_action: str | None = None) -> None:
        await self.svc.events.publish(CheckRunChanged(
            self.ref_obj(repo), identity, "rest", request_id, action=action, run=r.snapshot(),
            suite=self.state.suites[r.suite_id].snapshot(), requested_action=requested_action))

    # ------------------------------------------------------------------------ statuses

    async def create_status(self, repo: RepoMeta, identity: Identity, sha: str,
                            body: dict[str, Any], request_id: str | None) -> CommitStatus:
        state = body.get("state")
        if state not in STATUS_STATES:
            raise _error(422, "Validation Failed", [
                {"resource": "Status", "field": "state", "code": "custom",
                 "message": "state is not included in the list"}])
        found = await self.svc.store.git(repo).resolve_commit(sha)
        if found is None or not found.startswith(sha.lower()):
            raise _error(422, "No commit found for SHA: " + sha)
        context = body.get("context") or "default"
        same = [s for s in self.statuses_for(repo, found) if s.context.lower() == context.lower()]
        if len(same) >= MAX_STATUSES_PER_CONTEXT:
            raise _error(422, "Validation Failed", [{
                "resource": "Status", "code": "custom",
                "message": "This SHA and context has reached the maximum number of statuses."}])
        now = self.svc.clock()
        s = CommitStatus(next(self.state.status_ids), repo.id, found, state, context,
                         body.get("description"), body.get("target_url"),
                         identity.login or "ghost", now, now)
        self.state.statuses[s.id] = s
        self.svc.sink.emit(
            "ghes.status.created",
            {"repo": repo.full_name, "sha": found, "context": context, "state": state,
             "actor": identity.to_event(), "request_id": request_id},
            entity=entity_path("ghes", "repos", repo.owner, repo.name, "statuses", found),
            state={
                "sha": found,
                "state": self.combined_state(repo, found),
                "contexts": [{"context": x.context, "state": x.state,
                              "description": x.description, "target_url": x.target_url,
                              "creator": x.creator, "updated_at": x.updated_at}
                             for x in self.latest_statuses(repo, found)],
            },
            correlation=request_id,
        )
        self._touch_pulls(repo, found)
        await self.svc.events.publish(StatusCreated(
            self.ref_obj(repo), identity, "rest", request_id, status=copy.copy(s)))
        return s

    # --------------------------------------------------------------- PR integration

    def pull_checks(self, repo: RepoMeta, sha: str) -> dict[str, Any]:
        """The ``checks`` section of a PR state file for its head sha."""
        return {
            "head_sha": sha,
            "check_runs": [self.run_summary(r) for r in self.latest(self.runs_for(repo,
                                                                                   sha=sha))],
            "statuses": [{"context": s.context, "state": s.state,
                          "description": s.description}
                         for s in self.latest_statuses(repo, sha)],
            "combined_status": self.combined_state(repo, sha)
            if self.latest_statuses(repo, sha) else None,
        }

    def failing(self, repo: RepoMeta, sha: str) -> bool:
        """Any failing latest check run or commit status (for ``mergeable_state: unstable``)."""
        runs = self.latest(self.runs_for(repo, sha=sha))
        if any(r.conclusion in FAILING for r in runs):
            return True
        return any(s.state in ("error", "failure") for s in self.latest_statuses(repo, sha))
