"""Classic branch protection: settings per (repository, exact branch name), and enforcement.

Scope: what ``PUT /repos/{o}/{r}/branches/{branch}/protection`` sets (one exact branch; the
wildcard rules of real GitHub exist only through GraphQL and the UI and are not emulated).
Settings come from the REST API, ``GhesAdmin.protect_branch`` (``POST /__ghes/...``) or the
repository's ``protection:`` mapping in ``ghes.yaml`` (seeded on every reset).

Enforced (unless the actor bypasses, see :meth:`ProtectionService.bypasses`):

* merging a pull request (``PUT /pulls/{n}/merge``): restrictions, linear history versus the
  merge method, required approving reviews and requested changes, required status checks
  (commit statuses and check runs; ``app_id`` binding), ``strict`` (head behind base);
* direct ref updates into a protected branch: git pushes (the ``update`` hook, see
  :mod:`mockyard_emulators.ghes.protection_hook`), the git refs API and the contents API: lock,
  restrictions, deletion, force push, "changes through a pull request", required status checks
  of the new commit, linear history. Merges the emulator performs for the merge endpoint are
  not pushes.
* ``mergeable_state`` ``blocked`` / ``behind`` on the pull request.

Stored and returned, not enforced: ``required_conversation_resolution`` (there are no review
threads), ``require_code_owner_reviews``, ``require_last_push_approval``, ``required_signatures``,
``block_creations``, ``allow_fork_syncing``, ``dismissal_restrictions``, team entries.

Every refusal text is in :data:`MESSAGES` with its basis (docs/FIDELITY.md, "Branch protection").
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from mockyard_emulators.ghes.gitexec import ZERO_SHA
from mockyard_emulators.ghes.protection_hook import PREFIX, decide

if TYPE_CHECKING:
    from mockyard_emulators.ghes.checks import CheckRun, CommitStatus
    from mockyard_emulators.ghes.config import GhesConfig
    from mockyard_emulators.ghes.identity import Identity
    from mockyard_emulators.ghes.pulls import PullRequest
    from mockyard_emulators.ghes.repos import RepoMeta
    from mockyard_emulators.ghes.service import GhesService

# ------------------------------------------------------------------------------ texts

DOCS = "https://docs.github.com/enterprise-server@3.16/articles/about-protected-branches"

MESSAGES: dict[str, tuple[str, str]] = {
    # key: (text, basis). Every text the emulator words for branch protection, in one place.
    "check_expected": ('Required status check "{context}" is expected.',
                       "public reports: GitHub Community thread 171586 (merge 405), Trunk "
                       "'GitHub API failures' reference"),
    "checks_expected": ("{missing} of {total} required status checks are expected.", "assumed"),
    "check_failing": ('Required status check "{context}" is failing.',
                      "GHES 3.16 docs 'Troubleshooting required status checks' (push output; "
                      "the final period is assumed)"),
    "check_pending": ('Required status check "{context}" is in progress.', "assumed"),
    "check_wrong_app": ('Required status check "{context}" was not set by the expected GitHub '
                        "App.", "GHES 3.16 docs 'Troubleshooting required status checks'"),
    "reviews_one": ("At least 1 approving review is required by reviewers with write access.",
                    "public reports: Trunk 'GitHub API failures' reference ('At least N "
                    "approving review(s) is required...'); the rest of the sentence assumed"),
    "reviews_many": ("At least {count} approving reviews are required by reviewers with write "
                     "access.", "assumed (plural of reviews_one)"),
    "changes_requested": ("Changes have been requested.",
                          "GHES 3.16 docs 'About protected branches' (push output); used for "
                          "the merge refusal too (assumed)"),
    "behind": ("Head branch is not up to date with the base branch.", "assumed"),
    "linear_merge": ("Merge commits are not allowed on this protected branch.", "assumed"),
    "linear_push": ("This branch must not contain merge commits.", "assumed"),
    "pr_required": ("Changes must be made through a pull request.", "assumed"),
    "force": ("Cannot force-push to this protected branch", "assumed"),
    "delete": ("Cannot delete this protected branch", "assumed"),
    "lock": ("Cannot change this locked branch", "assumed"),
    "restricted": ("You're not authorized to push to this branch. Visit " + DOCS
                   + " for more information.", "assumed"),
    "push_prefix": (PREFIX, "GHES 3.16 docs 'Troubleshooting required status checks' and "
                            "'About protected branches' (push output)"),
    "rest_prefix": ("Protected branch update failed for {ref}. {reason}", "assumed"),
    "not_protected": ("Branch not protected", "assumed"),
    "checks_off": ("Required status checks not enabled", "assumed"),
    "reviews_off": ("Required pull request reviews not enabled", "assumed"),
    "restrictions_off": ("Push restrictions not enabled", "assumed"),
    "signatures_off": ("Required signatures not enabled", "assumed"),
    "no_teams": ("Teams are not emulated by the Mockyard GHES emulator: {teams}",
                 "emulator limit (no teams exist)"),
    "unknown_actor": ("{kind} not found: {names}", "assumed"),
    "admin_required": ("Must have admin rights to Repository.", "assumed"),
    "user_restrictions": ("Only organization repositories can have users and team "
                          "restrictions", "assumed"),
    "own_approve": ("Can not approve your own pull request", "assumed"),
    "own_request_changes": ("Can not request changes on your own pull request", "assumed"),
}


def text(key: str, **kw: Any) -> str:
    return MESSAGES[key][0].format(**kw)


# --------------------------------------------------------------------------- settings


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequiredCheck(_Model):
    context: str
    app_id: int | None = None
    """The App that must provide the check; ``None`` or ``-1``: any source (assumed: GitHub's
    "the App that recently provided it" auto-selection is not emulated)."""


class StatusChecks(_Model):
    strict: bool = False
    contexts: list[str] = Field(default_factory=list)
    checks: list[RequiredCheck] = Field(default_factory=list)

    def required(self) -> list[tuple[str, int | None]]:
        """``checks`` when given, else ``contexts`` (any source); duplicates dropped."""
        items = ([(c.context, None if c.app_id in (None, -1) else c.app_id) for c in self.checks]
                 if self.checks else [(c, None) for c in self.contexts])
        out: list[tuple[str, int | None]] = []
        for item in items:
            if item not in out:
                out.append(item)
        return out


class Actors(_Model):
    users: list[str] = Field(default_factory=list)
    teams: list[str] = Field(default_factory=list)
    apps: list[str] = Field(default_factory=list)


class Reviews(_Model):
    required_approving_review_count: int = Field(default=1, ge=0, le=6)
    dismiss_stale_reviews: bool = False
    require_code_owner_reviews: bool = False
    require_last_push_approval: bool = False
    dismissal_restrictions: Actors | None = None
    bypass_pull_request_allowances: Actors | None = None


class BranchProtection(_Model):
    """One branch's settings, in the shape of the ``PUT .../protection`` body."""

    required_status_checks: StatusChecks | None = None
    enforce_admins: bool | None = False
    required_pull_request_reviews: Reviews | None = None
    restrictions: Actors | None = None
    required_linear_history: bool = False
    allow_force_pushes: bool | None = False
    allow_deletions: bool = False
    block_creations: bool = False
    required_conversation_resolution: bool = False
    lock_branch: bool = False
    allow_fork_syncing: bool = False
    required_signatures: bool = False


def branch_summary(p: BranchProtection | None) -> dict[str, Any]:
    """The ``protection`` object of ``GET /branches/{branch}``: ``enforcement_level`` is
    ``off``, ``non_admins`` or ``everyone`` (the description's examples and its lock-branch
    wording of the same levels)."""
    if p is None or p.required_status_checks is None:
        return {"enabled": p is not None,
                "required_status_checks": {"enforcement_level": "off", "contexts": [],
                                           "checks": []}}
    req = p.required_status_checks.required()
    return {"enabled": True, "required_status_checks": {
        "enforcement_level": "everyone" if p.enforce_admins else "non_admins",
        "contexts": [c for c, _ in req],
        "checks": [{"context": c, "app_id": a} for c, a in req]}}


# --------------------------------------------------------------------------- service


@dataclass
class _Repo:
    branches: dict[str, BranchProtection]
    admins: set[str]


OK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
"""GHES 3.16 docs 'About protected branches': successful, skipped or neutral."""


class ProtectionService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.repos: dict[int, _Repo] = {}
        self._behind: dict[tuple[int, str, str], bool] = {}

    # -------------------------------------------------------------------- lifecycle

    def reset(self, config: GhesConfig) -> None:
        """Back to the configured settings (called by the reset after repositories exist)."""
        self.repos = {}
        self._behind = {}
        orgs = {o.login.lower(): o for o in config.organizations}
        for rc in config.repositories:
            repo = self.svc.store.get(rc.owner, rc.name)
            if repo is None:
                continue
            org = orgs.get(rc.owner.lower())
            admins = {a.lower() for a in [*rc.admins, *(org.admins if org else [])]}
            self.repos[repo.id] = _Repo(
                {b: p.model_copy(deep=True) for b, p in rc.protection.items()}, admins)

    def drop_repo(self, repo: RepoMeta) -> None:
        self.repos.pop(repo.id, None)

    # ---------------------------------------------------------------------- lookups

    def get(self, repo: RepoMeta, branch: str) -> BranchProtection | None:
        r = self.repos.get(repo.id)
        return r.branches.get(branch) if r else None

    def for_ref(self, repo: RepoMeta, ref: str) -> BranchProtection | None:
        if not ref.startswith("refs/heads/"):
            return None
        return self.get(repo, ref[len("refs/heads/"):])

    def branches(self, repo: RepoMeta) -> dict[str, BranchProtection]:
        r = self.repos.get(repo.id)
        return dict(r.branches) if r else {}

    def summary(self, repo: RepoMeta) -> dict[str, Any]:
        """For the repository entity: branch -> settings (only set fields)."""
        return {b: p.model_dump(exclude_defaults=True) or {"protected": True}
                for b, p in sorted(self.branches(repo).items())}

    async def put(self, repo: RepoMeta, branch: str, p: BranchProtection | None,
                  identity: Identity, request_id: str | None) -> None:
        """Set (``p``) or remove (``None``) a branch's protection; re-emits the repository."""
        r = self.repos.setdefault(repo.id, _Repo({}, set()))
        if p is None:
            r.branches.pop(branch, None)
        else:
            r.branches[branch] = p
        await self.svc.emit_repo(
            "ghes.branch_protection." + ("deleted" if p is None else "updated"), repo,
            {"repo": repo.full_name, "branch": branch, "actor": identity.to_event(),
             "request_id": request_id}, correlation=request_id)

    # ----------------------------------------------------------------------- actors

    def is_admin(self, repo: RepoMeta, identity: Identity) -> bool:
        """Repository admin (assumed mapping): the owner of a user-owned repository, the
        organization's ``admins`` (owners), the repository's ``admins``; an installation whose
        token holds ``administration: write`` on the repository. Site admins are not
        repository admins by that alone."""
        if identity.kind == "installation":
            return self.svc.apps.identity_covers(identity, repo) and identity.permission(
                "administration") in ("write", "admin")
        if identity.kind != "user" or not identity.login:
            return False
        login = identity.login.lower()
        if login == repo.owner.lower():
            return True
        r = self.repos.get(repo.id)
        return r is not None and login in r.admins

    def bypasses(self, repo: RepoMeta, p: BranchProtection, identity: Identity) -> bool:
        """Admins are exempt unless ``enforce_admins`` (GHES docs, 'About protected
        branches': the rules "don't apply to people with admin permissions" by default)."""
        return not p.enforce_admins and self.is_admin(repo, identity)

    def _app_slug(self, identity: Identity) -> str | None:
        if identity.kind != "installation" or identity.app_id is None:
            return None
        app = self.svc.apps.apps.get(identity.app_id)
        return app.slug if app else None

    def _listed(self, actors: Actors | None, identity: Identity) -> bool:
        if actors is None:
            return False
        slug = self._app_slug(identity)
        if slug is not None:
            return slug in actors.apps
        return (identity.login or "").lower() in {u.lower() for u in actors.users}

    def _restricted(self, p: BranchProtection, identity: Identity) -> bool:
        return p.restrictions is not None and not self._listed(p.restrictions, identity)

    def _pr_bypass(self, p: BranchProtection, identity: Identity) -> bool:
        reviews = p.required_pull_request_reviews
        return reviews is not None and self._listed(reviews.bypass_pull_request_allowances,
                                                    identity)

    # ------------------------------------------------------------------ status checks

    def _status_app(self, st: CommitStatus) -> int | None:
        for app in self.svc.apps.apps.values():
            if app.bot_login.lower() == st.creator.lower():
                return app.id
        return None

    def check_results(self, repo: RepoMeta, sha: str,
                      p: BranchProtection) -> list[tuple[str, str]]:
        """Per required check: ``success``, ``pending``, ``failing``, ``missing`` or
        ``wrong_app``. A context is satisfied by the latest check run(s) of that name and the
        latest commit status of that context (case-insensitive); when both exist both must
        pass (GHES docs, 'Troubleshooting required status checks')."""
        if p.required_status_checks is None:
            return []
        checks = self.svc.checks
        runs = checks.latest(checks.runs_for(repo, sha=sha))
        statuses = checks.latest_statuses(repo, sha)
        out = []
        for context, app_id in p.required_status_checks.required():
            rs: list[CheckRun] = [r for r in runs if r.name == context]
            ss: list[CommitStatus] = [s for s in statuses if s.context.lower() == context.lower()]
            if app_id is not None:
                bound_r = [r for r in rs if r.app_id == app_id]
                bound_s = [s for s in ss if self._status_app(s) == app_id]
                if not bound_r and not bound_s:
                    out.append((context, "wrong_app" if rs or ss else "missing"))
                    continue
                rs, ss = bound_r, bound_s
            if not rs and not ss:
                out.append((context, "missing"))
                continue
            states = [("pending" if r.status != "completed" else
                       "success" if r.conclusion in OK_CONCLUSIONS else "failing") for r in rs]
            states += [{"success": "success", "pending": "pending"}.get(s.state, "failing")
                       for s in ss]
            out.append((context, "failing" if "failing" in states else
                        "pending" if "pending" in states else "success"))
        return out

    @staticmethod
    def checks_text(results: list[tuple[str, str]]) -> str | None:
        unmet = [(c, r) for c, r in results if r != "success"]
        if not unmet:
            return None
        if len(unmet) > 1 and all(r == "missing" for _, r in unmet):
            return text("checks_expected", missing=len(unmet), total=len(results))
        context, result = unmet[0]
        key = {"missing": "check_expected", "pending": "check_pending",
               "failing": "check_failing", "wrong_app": "check_wrong_app"}[result]
        return text(key, context=context)

    def required_failing(self, repo: RepoMeta, sha: str, p: BranchProtection) -> bool:
        return any(r != "success" for _, r in self.check_results(repo, sha, p))

    # ------------------------------------------------------------------------ reviews

    def reviews_text(self, repo: RepoMeta, pr: PullRequest, p: BranchProtection) -> str | None:
        """Requested changes, or too few approvals (latest decisive review per user with
        write access; App reviews do not count: assumed)."""
        rules = p.required_pull_request_reviews
        if rules is None:
            return None
        approved, changes = self.svc.reviews.decisions(repo, pr)
        if changes:
            return text("changes_requested")
        need = rules.required_approving_review_count
        if len(approved) >= need:
            return None
        return text("reviews_one") if need == 1 else text("reviews_many", count=need)

    # ------------------------------------------------------------------------- merges

    async def merge_refusal(self, repo: RepoMeta, pr: PullRequest, identity: Identity,
                            method: str) -> str | None:
        """Why ``identity`` may not merge ``pr`` with ``method`` now (405), or ``None``."""
        p = self.get(repo, pr.base_ref)
        if p is None or self.bypasses(repo, p, identity):
            return None
        if p.lock_branch:
            return text("lock")
        if self._restricted(p, identity):
            return text("restricted")
        if p.required_linear_history and method == "merge":
            return text("linear_merge")
        if not self._pr_bypass(p, identity):
            reason = self.reviews_text(repo, pr, p)
            if reason:
                return reason
        reason = self.checks_text(self.check_results(repo, pr.head_sha, p))
        if reason:
            return reason
        if await self._is_behind(repo, pr, p):
            return text("behind")
        return None

    async def _is_behind(self, repo: RepoMeta, pr: PullRequest, p: BranchProtection) -> bool:
        if p.required_status_checks is None or not p.required_status_checks.strict:
            return False
        key = (repo.id, pr.head_sha, pr.base_sha)
        if key not in self._behind:
            git = self.svc.store.git(repo)
            self._behind[key] = not await git.is_ancestor(pr.base_sha, pr.head_sha)
        return self._behind[key]

    async def note_refresh(self, repo: RepoMeta, pr: PullRequest) -> None:
        """Called when the API reads a PR: compute what :meth:`merge_state` needs."""
        p = self.get(repo, pr.base_ref)
        if p is not None and pr.state == "open":
            await self._is_behind(repo, pr, p)

    def merge_state(self, repo: RepoMeta, pr: PullRequest) -> str | None:
        """``blocked`` (reviews, required checks, lock) or ``behind`` (strict, out of date),
        for anyone: the state does not depend on who reads it (assumed)."""
        p = self.get(repo, pr.base_ref)
        if p is None:
            return None
        if p.lock_branch or self.reviews_text(repo, pr, p) or self.required_failing(
                repo, pr.head_sha, p):
            return "blocked"
        if self._behind.get((repo.id, pr.head_sha, pr.base_sha)):
            return "behind"
        return None

    # ------------------------------------------------------------------- ref updates

    def _rule(self, repo: RepoMeta, p: BranchProtection, identity: Identity) -> dict[str, Any]:
        """The hook's rule for one branch and one pusher (see protection_hook)."""
        rule: dict[str, Any] = {
            "lock": text("lock") if p.lock_branch else None,
            "restrict": text("restricted") if self._restricted(p, identity) else None,
            "pr": (text("pr_required") if p.required_pull_request_reviews is not None
                   and not self._pr_bypass(p, identity) else None),
            "allow_deletions": p.allow_deletions and not p.lock_branch,
            "allow_force_pushes": bool(p.allow_force_pushes),
            "linear_history": p.required_linear_history,
            "delete": text("delete"), "force": text("force"), "linear": text("linear_push"),
            "checks": None,
        }
        if p.required_status_checks is not None and p.required_status_checks.required():
            checks = self.svc.checks
            shas = {r.head_sha for r in checks.runs_for(repo)}
            shas |= {s.sha for s in checks.state.statuses.values() if s.repo_id == repo.id}
            rule["checks"] = {
                "missing": self.checks_text([(c, "missing") for c, _ in
                                             p.required_status_checks.required()]),
                "shas": {sha: self.checks_text(self.check_results(repo, sha, p))
                         for sha in sorted(shas)},
            }
        return rule

    def push_rules(self, repo: RepoMeta, identity: Identity) -> dict[str, Any] | None:
        """For a git push by ``identity``: ref -> rule for every protected branch it does not
        bypass; ``None`` when there is nothing to check (no hook work at all)."""
        rules = {f"refs/heads/{b}": self._rule(repo, p, identity)
                 for b, p in self.branches(repo).items() if not self.bypasses(repo, p, identity)}
        return rules or None

    @staticmethod
    def dump_rules(rules: dict[str, Any]) -> str:
        return json.dumps(rules, sort_keys=True)

    async def check_update(self, repo: RepoMeta, ref: str, old: str | None, new: str | None,
                           identity: Identity, *, status: int = 422) -> None:
        """REST ref writes (git refs API: 422; contents API: 409; both assumed): raise
        ``ServiceError`` when the update is not allowed. Caller holds the repository lock."""
        p = self.for_ref(repo, ref)
        if p is None or self.bypasses(repo, p, identity):
            return
        git = self.svc.store.git(repo)
        before, after = old or ZERO_SHA, new or ZERO_SHA

        def forced() -> bool:
            return bool(state["forced"])

        def merges() -> bool:
            return bool(state["merges"])

        state: dict[str, bool] = {"forced": False, "merges": False}
        if before != ZERO_SHA and after != ZERO_SHA:
            state["forced"] = not await git.is_ancestor(before, after)
        if after != ZERO_SHA and p.required_linear_history:
            span = [after, "--not", "--all"] if before == ZERO_SHA else [f"{before}..{after}"]
            state["merges"] = bool(await git.rev_list("--merges", "--max-count=1", *span))
        reason = decide(self._rule(repo, p, identity), before, after, forced=forced,
                        merges=merges)
        if reason is not None:
            from mockyard_emulators.ghes.service import ServiceError

            raise ServiceError(status, text("rest_prefix", ref=ref, reason=reason))
