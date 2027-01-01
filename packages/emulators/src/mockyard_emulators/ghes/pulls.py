"""Pull requests and issue comments: model, mergeability, merge, head/base tracking.

Numbers are per repository and shared with issues (the emulator has no plain issues, so in
practice every number is a pull request). Mergeability is computed with
``git merge-tree --write-tree`` (git >= 2.38) for the current head and base SHAs and cached
per pair; ``pulls.mergeable_null_first`` makes the first GET after a change answer
``mergeable: null`` (``mergeable_state: unknown``) as GitHub does while its background job runs.

Pull-request refs live in the base repository: ``refs/pull/<n>/head`` follows ``head.sha``
(written under the repository lock when the PR opens, reopens or its head is pushed, kept after
close, merge and branch deletion); ``refs/pull/<n>/merge`` is the test merge commit of an open
PR, computed lazily (API reads of the PR, and every upload-pack request) for the current pair of
SHAs, and deleted while the PR conflicts. Both are hidden from ``receive-pack`` (read-only).
"""

from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mockyard_emulators.core import entity_path
from mockyard_emulators.ghes.domain import IssueCommentChanged, PullRequestChanged, Push, RepoRef
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.plumbing import FileDiff, GitRepo, Person
from mockyard_emulators.ghes.repos import RepoMeta

if TYPE_CHECKING:
    from mockyard_emulators.ghes.service import GhesService

MAX_PULL_COMMITS = 250


@dataclass
class PullRequest:
    id: int
    issue_id: int
    number: int
    repo_id: int
    title: str
    body: str | None
    user: str
    head_ref: str
    head_sha: str
    base_ref: str
    base_sha: str
    created_at: str
    updated_at: str
    draft: bool = False
    maintainer_can_modify: bool = False
    state: str = "open"
    closed_at: str | None = None
    merged_at: str | None = None
    merged_by: str | None = None
    merge_commit_sha: str | None = None
    comments: int = 0
    mergeable: bool | None = None
    mergeable_key: tuple[str, str] | None = None
    reported_key: tuple[str, str] | None = None
    stats: tuple[int, int, int, int] = (0, 0, 0, 0)
    """commits, additions, deletions, changed_files (for ``stats_key``)."""
    stats_key: tuple[str, str] | None = None
    merging: bool = False
    head_ref_sha: str | None = None
    """What ``refs/pull/<n>/head`` holds (written by this service only)."""
    test_merge_key: tuple[str, str] | None = None
    """(head, base) the test merge (``refs/pull/<n>/merge``) was computed for."""
    test_merge_clean: bool | None = None
    timeline: list[dict[str, Any]] = field(default_factory=list)
    deliveries: list[str] = field(default_factory=list)

    @property
    def merged(self) -> bool:
        return self.merged_at is not None

    def snapshot(self) -> PullRequest:
        return copy.copy(self)


@dataclass
class IssueComment:
    id: int
    repo_id: int
    number: int
    body: str
    user: str
    created_at: str
    updated_at: str
    app_id: int | None = None

    def snapshot(self) -> IssueComment:
        return copy.copy(self)


@dataclass
class _State:
    numbers: dict[int, int] = field(default_factory=dict)
    pulls: dict[tuple[int, int], PullRequest] = field(default_factory=dict)
    comments: dict[int, IssueComment] = field(default_factory=dict)
    pull_ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    issue_ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    comment_ids: itertools.count = field(default_factory=lambda: itertools.count(1))


def _error(status: int, message: str, errors: list[dict[str, Any]] | None = None) -> Exception:
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(status, message, errors)


class PullService:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self.state = _State()

    def reset(self) -> None:
        self.state = _State()

    # ------------------------------------------------------------------------ lookups

    def get(self, repo: RepoMeta, number: int) -> PullRequest | None:
        return self.state.pulls.get((repo.id, number))

    def for_repo(self, repo: RepoMeta) -> list[PullRequest]:
        return [p for (rid, _), p in sorted(self.state.pulls.items()) if rid == repo.id]

    def comment(self, repo: RepoMeta, comment_id: int) -> IssueComment | None:
        c = self.state.comments.get(comment_id)
        return c if c is not None and c.repo_id == repo.id else None

    def comments_for(self, repo: RepoMeta, number: int | None = None) -> list[IssueComment]:
        return [
            c
            for _, c in sorted(self.state.comments.items())
            if c.repo_id == repo.id and (number is None or c.number == number)
        ]

    def drop_repo(self, repo: RepoMeta) -> None:
        st = self.state
        st.pulls = {k: v for k, v in st.pulls.items() if k[0] != repo.id}
        st.comments = {k: v for k, v in st.comments.items() if v.repo_id != repo.id}
        st.numbers.pop(repo.id, None)

    # --------------------------------------------------------------------- reporting

    @staticmethod
    def entity(repo: RepoMeta, number: int) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "pulls", number)

    @staticmethod
    def comment_entity(repo: RepoMeta, comment_id: int) -> str:
        return entity_path("ghes", "repos", repo.owner, repo.name, "comments", comment_id)

    def _emit(self, repo: RepoMeta, pr: PullRequest, action: str, identity: Identity,
              request_id: str | None, extra: dict[str, Any] | None = None,
              timeline: dict[str, Any] | None = None) -> None:
        """Record ``action`` on the PR's timeline and emit the whole PR entity."""
        entry: dict[str, Any] = {"event": action, "actor": identity.login or "ghost",
                                 "at": self.svc.clock()}
        entry.update(timeline or {})
        pr.timeline.append(entry)
        self.svc.sink.emit(
            f"ghes.pull_request.{action}",
            {"repo": repo.full_name, "number": pr.number, "actor": identity.to_event(),
             "request_id": request_id, **(extra or {})},
            entity=self.entity(repo, pr.number),
            state=self.entity_state(repo, pr),
            correlation=request_id,
        )

    def entity_state(self, repo: RepoMeta, pr: PullRequest) -> dict[str, Any]:
        """The projected ``pulls/<n>.yaml``: what people read first at the top, then the
        conversation, the timeline and the webhook deliveries raised for this PR."""
        mergeable, mstate = self.mergeable_state(repo, pr)
        return {
            "number": pr.number,
            "title": pr.title,
            "state": pr.state,
            "merged": pr.merged,
            "draft": pr.draft,
            "user": pr.user,
            "head": {"ref": pr.head_ref, "sha": pr.head_sha},
            "base": {"ref": pr.base_ref, "sha": pr.base_sha},
            "mergeable": mergeable,
            "mergeable_state": mstate,
            "merged_by": pr.merged_by,
            "merge_commit_sha": pr.merge_commit_sha,
            "comments_count": pr.comments,
            "created_at": pr.created_at,
            "updated_at": pr.updated_at,
            "closed_at": pr.closed_at,
            "merged_at": pr.merged_at,
            "id": pr.id,
            "labels": self.svc.labels.names(repo, pr.number),
            "body": pr.body,
            "checks": self.svc.checks.pull_checks(repo, pr.head_sha),
            **({"reviews": reviews} if (reviews := self.svc.reviews.summary(repo, pr)) else {}),
            "comments": [
                {"id": c.id, "user": c.user, "created_at": c.created_at,
                 "updated_at": c.updated_at, "body": c.body}
                for c in self.comments_for(repo, pr.number)
            ],
            "timeline": [dict(e) for e in pr.timeline],
            "deliveries": list(pr.deliveries),
        }

    def mergeable_state(self, repo: RepoMeta, pr: PullRequest) -> tuple[bool | None, str]:
        """``clean``/``dirty``/``unknown``; ``blocked``/``behind`` from branch protection
        (mockyard_emulators.ghes.protection); ``unstable`` when mergeable but a latest check run or
        commit status of the head is failing (assumed)."""
        if pr.state != "open" or pr.mergeable is None:
            return None, "unknown"
        if not pr.mergeable:
            return False, "dirty"
        protected = self.svc.protection.merge_state(repo, pr)
        if protected is not None:
            return True, protected
        if self.svc.checks.failing(repo, pr.head_sha):
            return True, "unstable"
        return True, "clean"

    def note(self, repo: RepoMeta, pr: PullRequest, event: str, identity: Identity,
             details: dict[str, Any]) -> None:
        """Add a timeline entry (``check_completed`` ...) and re-emit the PR."""
        self._emit(repo, pr, event, identity, None, details, timeline=details)

    def reemit(self, repo: RepoMeta, pr: PullRequest) -> None:
        self.svc.sink.emit(
            "ghes.pull_request.checks",
            {"repo": repo.full_name, "number": pr.number},
            entity=self.entity(repo, pr.number),
            state=self.entity_state(repo, pr),
        )

    def add_delivery(self, repo_id: int, number: int, path: str) -> None:
        """Called by the webhook dispatcher after each attempt for an event of this PR."""
        pr = self.state.pulls.get((repo_id, number))
        repo = next((r for r in self.svc.store.all() if r.id == repo_id), None)
        if pr is None or repo is None:
            return
        pr.deliveries.append(path)
        self.svc.sink.emit(
            "ghes.pull_request.delivery",
            {"repo": repo.full_name, "number": number, "delivery": path},
            entity=self.entity(repo, number),
            state=self.entity_state(repo, pr),
        )

    async def _publish(self, repo: RepoMeta, pr: PullRequest, action: str, identity: Identity,
                       origin: str, request_id: str | None, **kw: Any) -> None:
        await self.svc.events.publish(
            PullRequestChanged(
                RepoRef(repo.id, repo.owner, repo.name), identity, origin,  # type: ignore[arg-type]
                request_id, action=action, number=pr.number, pull=pr.snapshot(), **kw,
            )
        )

    # ------------------------------------------------------------------------- git

    async def refresh(self, repo: RepoMeta, pr: PullRequest, *, mergeable: bool = True) -> None:
        """Update the base sha of an open PR and its stats; with ``mergeable`` (API reads)
        also its mergeability. Changes themselves do not compute it, so webhook payloads
        report ``mergeable: null`` like GitHub's (computed in the background there)."""
        git = self.svc.store.git(repo)
        if pr.state == "open":
            base = await git.ref_sha(f"refs/heads/{pr.base_ref}")
            if base is not None:
                pr.base_sha = base
        key = (pr.head_sha, pr.base_sha)
        if pr.stats_key != key:
            pr.stats = await self._stats(git, pr)
            pr.stats_key = key
        if pr.state == "open" and pr.mergeable_key != key:
            pr.mergeable = None
            if not mergeable:
                return
            clean = await self._locked_test_merge(repo, pr)
            if self.svc.config.pulls.mergeable_null_first and pr.reported_key != key:
                pr.reported_key = key
                return
            if clean is None:
                return
            pr.mergeable = clean
            pr.mergeable_key = key
        if mergeable:  # what mergeable_state needs from branch protection (strict: behind)
            await self.svc.protection.note_refresh(repo, pr)

    # ------------------------------------------------------------------- pull refs

    @staticmethod
    def pull_ref(pr: PullRequest, kind: str) -> str:
        return f"refs/pull/{pr.number}/{kind}"

    def _current(self, repo: RepoMeta, pr: PullRequest, generation: int) -> bool:
        """``pr`` still belongs to the live state (no reset since ``generation``)."""
        return generation == self.svc.generation and self.get(repo, pr.number) is pr

    async def _write_head_ref(self, repo: RepoMeta, pr: PullRequest) -> None:
        """Point ``refs/pull/<n>/head`` at ``head.sha``. Caller holds the repository lock."""
        if pr.head_ref_sha == pr.head_sha:
            return
        await self.svc.store.git(repo).git.run(
            "update-ref", "--no-deref", "-m", "mockyard", self.pull_ref(pr, "head"), pr.head_sha)
        pr.head_ref_sha = pr.head_sha

    async def _locked_head_ref(self, repo: RepoMeta, pr: PullRequest) -> None:
        async with self.svc.admit() as gen, self.svc.store.lock(repo):
            if self._current(repo, pr, gen):
                await self._write_head_ref(repo, pr)

    async def _test_merge(self, repo: RepoMeta, pr: PullRequest) -> bool:
        """Bring ``refs/pull/<n>/merge`` and ``merge_commit_sha`` to the test merge of the
        current (head, base); once per pair. Caller holds the repository lock."""
        key = (pr.head_sha, pr.base_sha)
        if pr.test_merge_key == key and pr.test_merge_clean is not None:
            return pr.test_merge_clean
        git = self.svc.store.git(repo)
        ref = self.pull_ref(pr, "merge")
        clean, tree = await self.merge_tree(git, pr.base_sha, pr.head_sha)
        if clean and tree:
            acct = self.svc.account(pr.user)
            now = self.svc.clock()
            author = (Person(acct.name or acct.login, self.svc.email_of(acct), now) if acct
                      else Person("ghost", "ghost@mockyard.invalid", now))
            committer = Person("GitHub Enterprise",
                               f"noreply@{self.svc.config.enterprise.hostname}", now)
            sha = await git.commit_tree(tree, [pr.base_sha, pr.head_sha],
                                        f"Merge {pr.head_sha} into {pr.base_sha}\n", author,
                                        committer)
            await git.git.run("update-ref", "--no-deref", "-m", "mockyard", ref, sha)
            pr.merge_commit_sha = sha
        else:
            if await git.ref_sha(ref) is not None:
                await git.git.run("update-ref", "--no-deref", "-d", ref)
            pr.merge_commit_sha = None
        pr.test_merge_key, pr.test_merge_clean = key, clean
        return clean

    async def _locked_test_merge(self, repo: RepoMeta, pr: PullRequest) -> bool | None:
        async with self.svc.admit() as gen, self.svc.store.lock(repo):
            if not self._current(repo, pr, gen) or pr.state != "open":
                return None
            return await self._test_merge(repo, pr)

    async def sync_refs(self, repo: RepoMeta, generation: int) -> None:
        """Before an upload-pack request (admitted in ``generation``): every PR's head ref
        and every open PR's test merge as of now, so a fetch sees current pull refs."""
        if not any(rid == repo.id for rid, _ in self.state.pulls):
            return
        async with self.svc.store.lock(repo):
            git = self.svc.store.git(repo)
            tips = {r.name: r.sha for r in await git.refs("refs/heads/")}
            for pr in self.for_repo(repo):
                if not self._current(repo, pr, generation):
                    return
                await self._write_head_ref(repo, pr)
                if pr.state == "open":
                    pr.base_sha = tips.get(f"refs/heads/{pr.base_ref}", pr.base_sha)
                    await self._test_merge(repo, pr)

    @staticmethod
    async def merge_tree(git: GitRepo, base: str, head: str) -> tuple[bool, str | None]:
        code, out, err = await git.git.run_full("merge-tree", "--write-tree", base, head)
        if code == 0:
            return True, out.decode().split("\n", 1)[0].strip()
        if code == 1 or await git.merge_base(base, head) is None:
            return False, None  # conflicts, or unrelated histories (which git refuses to merge)
        from mockyard_emulators.ghes.gitexec import GitError

        raise GitError(["merge-tree"], code, err.decode("utf-8", "replace"))

    async def _stats(self, git: GitRepo, pr: PullRequest) -> tuple[int, int, int, int]:
        base = await git.merge_base(pr.base_sha, pr.head_sha)
        commits = await git.count(f"{pr.base_sha}..{pr.head_sha}")
        files = await git.diff(base, pr.head_sha) if base else []
        return (commits, sum(f.additions for f in files), sum(f.deletions for f in files),
                len(files))

    async def commits(self, repo: RepoMeta, pr: PullRequest) -> list[str]:
        git = self.svc.store.git(repo)
        shas = await git.rev_list(f"--max-count={MAX_PULL_COMMITS}",
                                  f"{pr.base_sha}..{pr.head_sha}")
        return list(reversed(shas))

    async def files(self, repo: RepoMeta, pr: PullRequest) -> list[FileDiff]:
        git = self.svc.store.git(repo)
        base = await git.merge_base(pr.base_sha, pr.head_sha)
        return (await git.diff(base, pr.head_sha))[:3000] if base else []

    # ---------------------------------------------------------------------- create

    async def create(
        self,
        repo: RepoMeta,
        identity: Identity,
        *,
        title: str,
        body: str | None,
        head: str,
        base: str,
        draft: bool,
        maintainer_can_modify: bool,
        request_id: str | None,
    ) -> PullRequest:
        git = self.svc.store.git(repo)
        head_ref = head
        if ":" in head:
            owner, _, head_ref = head.partition(":")
            if owner.lower() != repo.owner.lower():
                raise _error(422, "Validation Failed", [
                    {"resource": "PullRequest", "field": "head", "code": "invalid"}])
        base_sha = await git.ref_sha(f"refs/heads/{base}")
        head_sha = await git.ref_sha(f"refs/heads/{head_ref}")
        errors = []
        if base_sha is None:
            errors.append({"resource": "PullRequest", "field": "base", "code": "invalid"})
        if head_sha is None:
            errors.append({"resource": "PullRequest", "field": "head", "code": "invalid"})
        if errors:
            raise _error(422, "Validation Failed", errors)
        assert base_sha and head_sha
        for p in self.for_repo(repo):
            if p.state == "open" and p.head_ref == head_ref and p.base_ref == base:
                raise _error(422, "Validation Failed", [{
                    "resource": "PullRequest", "code": "custom",
                    "message": f"A pull request already exists for {repo.owner}:{head_ref}.",
                }])
        if await git.merge_base(base_sha, head_sha) is None:
            raise _error(422, "Validation Failed", [{
                "resource": "PullRequest", "code": "custom",
                "message": f"The {head_ref} branch has no history in common with {base}.",
            }])
        if await git.count(f"{base_sha}..{head_sha}") == 0:
            raise _error(422, "Validation Failed", [{
                "resource": "PullRequest", "code": "custom",
                "message": f"No commits between {base} and {head_ref}",
            }])
        st = self.state
        number = st.numbers.get(repo.id, 0) + 1
        st.numbers[repo.id] = number
        now = self.svc.clock()
        pr = PullRequest(
            id=next(st.pull_ids), issue_id=next(st.issue_ids), number=number, repo_id=repo.id,
            title=title, body=body, user=identity.login or "ghost", head_ref=head_ref,
            head_sha=head_sha, base_ref=base, base_sha=base_sha, created_at=now, updated_at=now,
            draft=draft, maintainer_can_modify=maintainer_can_modify,
        )
        st.pulls[(repo.id, number)] = pr
        await self._locked_head_ref(repo, pr)
        await self.refresh(repo, pr, mergeable=False)
        self._emit(repo, pr, "opened", identity, request_id,
                   timeline={"head": pr.head_sha, "base": pr.base_sha})
        await self._publish(repo, pr, "opened", identity, "rest", request_id)
        return pr

    # ---------------------------------------------------------------------- update

    async def update(
        self,
        repo: RepoMeta,
        pr: PullRequest,
        identity: Identity,
        body: dict[str, Any],
        request_id: str | None,
    ) -> PullRequest:
        changes: dict[str, Any] = {}
        if "title" in body and isinstance(body["title"], str) and body["title"] != pr.title:
            changes["title"] = {"from": pr.title}
        if "body" in body and body["body"] != pr.body:
            changes["body"] = {"from": pr.body or ""}
        new_base = body.get("base")
        if isinstance(new_base, str) and new_base != pr.base_ref:
            if pr.state != "open":
                raise _error(422, "Validation Failed", [{
                    "resource": "PullRequest", "field": "base", "code": "invalid",
                    "message": "Cannot change the base branch of a closed pull request."}])
            sha = await self.svc.store.git(repo).ref_sha(f"refs/heads/{new_base}")
            if sha is None:
                raise _error(422, "Validation Failed", [
                    {"resource": "PullRequest", "field": "base", "code": "invalid"}])
            changes["base"] = {"ref": {"from": pr.base_ref}, "sha": {"from": pr.base_sha}}
        state = body.get("state")
        if state is not None and state not in ("open", "closed"):
            raise _error(422, "Validation Failed", [
                {"resource": "PullRequest", "field": "state", "code": "invalid"}])
        if state == "open" and pr.state == "closed" and pr.merged:
            raise _error(422, "Validation Failed", [{
                "resource": "PullRequest", "code": "custom",
                "message": "state cannot be changed. The pull request cannot be reopened."}])
        if "maintainer_can_modify" in body:
            pr.maintainer_can_modify = bool(body["maintainer_can_modify"])
        now = self.svc.clock()
        if changes:
            if "title" in changes:
                pr.title = body["title"]
            if "body" in changes:
                pr.body = body["body"]
            if "base" in changes:
                pr.base_ref = new_base  # type: ignore[assignment]
                pr.mergeable_key = None
            pr.updated_at = now
            await self.refresh(repo, pr, mergeable=False)
            self._emit(repo, pr, "edited", identity, request_id, {"changes": changes},
                       timeline={"fields": sorted(changes)})
            await self._publish(repo, pr, "edited", identity, "rest", request_id,
                                changes=changes)
        if state == "closed" and pr.state == "open":
            await self.refresh(repo, pr, mergeable=False)
            pr.state, pr.closed_at, pr.updated_at = "closed", now, now
            self._emit(repo, pr, "closed", identity, request_id)
            await self._publish(repo, pr, "closed", identity, "rest", request_id)
        elif state == "open" and pr.state == "closed":
            git = self.svc.store.git(repo)
            if await git.ref_sha(f"refs/heads/{pr.head_ref}") is None:
                raise _error(422, "Validation Failed", [{
                    "resource": "PullRequest", "code": "custom",
                    "message": "state cannot be changed. The head branch was deleted."}])
            pr.state, pr.closed_at, pr.updated_at = "open", None, now
            pr.head_sha = await git.ref_sha(f"refs/heads/{pr.head_ref}") or pr.head_sha
            await self._locked_head_ref(repo, pr)
            await self.refresh(repo, pr, mergeable=False)
            self._emit(repo, pr, "reopened", identity, request_id)
            await self._publish(repo, pr, "reopened", identity, "rest", request_id)
        return pr

    # ----------------------------------------------------------------------- merge

    async def merge(
        self,
        repo: RepoMeta,
        pr: PullRequest,
        identity: Identity,
        *,
        method: str,
        sha: str | None,
        commit_title: str | None,
        commit_message: str | None,
        request_id: str | None,
    ) -> str:
        if method not in ("merge", "squash", "rebase"):
            raise _error(422, "Validation Failed", [
                {"resource": "PullRequest", "field": "merge_method", "code": "invalid"}])
        if pr.state != "open" or pr.merging:
            raise _error(405, "Pull Request is not mergeable")
        if sha is not None and sha != pr.head_sha:
            raise _error(409, "Head branch was modified. Review and try the merge again.")
        if method == "rebase":
            raise _error(405, "Rebase merges are not supported by the Mockyard GHES emulator.")
        pr.merging = True
        try:
            git = self.svc.store.git(repo)
            await self.refresh(repo, pr, mergeable=False)
            base_sha = pr.base_sha
            clean, tree = await self.merge_tree(git, base_sha, pr.head_sha)
            if not clean or tree is None:
                pr.mergeable, pr.mergeable_key = False, (pr.head_sha, base_sha)
                raise _error(405, "Pull Request is not mergeable")
            refusal = await self.svc.protection.merge_refusal(repo, pr, identity, method)
            if refusal is not None:  # branch protection (mockyard_emulators.ghes.protection)
                raise _error(405, refusal)
            author = self.svc.person_for(identity)
            committer = Person("GitHub Enterprise",
                               f"noreply@{self.svc.config.enterprise.hostname}", author.date)
            if method == "merge":
                title = commit_title or (
                    f"Merge pull request #{pr.number} from {repo.owner}/{pr.head_ref}"
                )
                message = f"{title}\n\n{commit_message if commit_message is not None else pr.title}"
                parents = [base_sha, pr.head_sha]
            else:
                title = commit_title or f"{pr.title} (#{pr.number})"
                if commit_message is None:
                    subjects = [c.message.rstrip("\n")
                                for c in await git.read_commits(await self.commits(repo, pr))]
                    commit_message = "\n\n".join(f"* {m}" for m in subjects)
                message = f"{title}\n\n{commit_message}" if commit_message else title
                parents = [base_sha]
            new = await git.commit_tree(tree, parents, message.rstrip("\n") + "\n", author,
                                        committer)
            try:
                await self.svc.set_ref(repo, f"refs/heads/{pr.base_ref}", new,
                                       expected_old=base_sha, identity=identity,
                                       request_id=request_id, enforce_protection=False)
            except Exception as exc:
                from mockyard_emulators.ghes.service import ServiceError

                if isinstance(exc, ServiceError) and exc.status == 409:
                    raise _error(409, "Base branch was modified. Review and try the merge "
                                      "again.") from None
                raise
            now = self.svc.clock()
            pr.state, pr.closed_at, pr.merged_at, pr.updated_at = "closed", now, now, now
            pr.merged_by = identity.login
            pr.merge_commit_sha = new
            pr.base_sha = base_sha
            self._emit(repo, pr, "closed", identity, request_id, {"merged": True},
                       timeline={"event": "merged", "method": method,
                                 "merge_commit_sha": new})
            await self._publish(repo, pr, "closed", identity, "rest", request_id)
            return new
        finally:
            pr.merging = False

    # ------------------------------------------------------------------- tracking

    async def on_push(self, event: Push) -> None:
        """Domain-event handler: head pushes raise ``synchronize``; base pushes invalidate."""
        repo = self.svc.store.get(event.repo.owner, event.repo.name)
        if repo is None or not event.ref.startswith("refs/heads/"):
            return
        branch = event.ref[len("refs/heads/") :]
        for pr in self.for_repo(repo):
            if pr.state != "open":
                continue
            if pr.base_ref == branch and not event.deleted:
                pr.base_sha = event.after
            if pr.head_ref == branch and not event.deleted and event.after != pr.head_sha:
                before = pr.head_sha
                pr.head_sha = event.after
                await self._write_head_ref(repo, pr)  # the push holds the repository lock
                pr.updated_at = self.svc.clock()
                await self.refresh(repo, pr, mergeable=False)
                self._emit(repo, pr, "synchronize", event.actor, event.request_id,
                           {"before": before, "after": event.after},
                           timeline={"before": before, "after": event.after})
                await self._publish(repo, pr, "synchronize", event.actor, event.origin,
                                    event.request_id, before=before, after=event.after)

    # -------------------------------------------------------------------- comments

    async def add_comment(self, repo: RepoMeta, pr: PullRequest, identity: Identity,
                          body: str, request_id: str | None) -> IssueComment:
        now = self.svc.clock()
        c = IssueComment(next(self.state.comment_ids), repo.id, pr.number, body,
                         identity.login or "ghost", now, now, identity.app_id
                         if identity.kind == "installation" else None)
        self.state.comments[c.id] = c
        pr.comments += 1
        self._emit_comment(repo, c, "created", identity, request_id)
        self._emit(repo, pr, "commented", identity, request_id, {"comment_id": c.id},
                   timeline={"comment_id": c.id})
        await self._publish_comment(repo, pr, c, "created", identity, request_id)
        return c

    async def edit_comment(self, repo: RepoMeta, c: IssueComment, identity: Identity,
                           body: str, request_id: str | None) -> IssueComment:
        changes = {"body": {"from": c.body}}
        c.body = body
        c.updated_at = self.svc.clock()
        pr = self.get(repo, c.number)
        assert pr is not None
        self._emit_comment(repo, c, "edited", identity, request_id)
        self._emit(repo, pr, "comment_edited", identity, request_id, {"comment_id": c.id},
                   timeline={"comment_id": c.id})
        await self._publish_comment(repo, pr, c, "edited", identity, request_id, changes)
        return c

    async def delete_comment(self, repo: RepoMeta, c: IssueComment, identity: Identity,
                             request_id: str | None) -> None:
        self.state.comments.pop(c.id, None)
        pr = self.get(repo, c.number)
        assert pr is not None
        pr.comments = max(pr.comments - 1, 0)
        self.svc.sink.emit(
            "ghes.issue_comment.deleted",
            {"repo": repo.full_name, "number": c.number, "id": c.id,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.comment_entity(repo, c.id), deleted=True, correlation=request_id,
        )
        self._emit(repo, pr, "comment_deleted", identity, request_id, {"comment_id": c.id},
                   timeline={"comment_id": c.id})
        await self._publish_comment(repo, pr, c, "deleted", identity, request_id)

    def _emit_comment(self, repo: RepoMeta, c: IssueComment, action: str, identity: Identity,
                      request_id: str | None) -> None:
        self.svc.sink.emit(
            f"ghes.issue_comment.{action}",
            {"repo": repo.full_name, "number": c.number, "id": c.id,
             "actor": identity.to_event(), "request_id": request_id},
            entity=self.comment_entity(repo, c.id),
            state={"id": c.id, "number": c.number, "user": c.user, "body": c.body,
                   "created_at": c.created_at, "updated_at": c.updated_at},
            correlation=request_id,
        )

    async def _publish_comment(self, repo: RepoMeta, pr: PullRequest, c: IssueComment,
                               action: str, identity: Identity, request_id: str | None,
                               changes: dict[str, Any] | None = None) -> None:
        await self.svc.events.publish(
            IssueCommentChanged(
                RepoRef(repo.id, repo.owner, repo.name), identity, "rest", request_id,
                action=action, number=pr.number, comment=c.snapshot(), pull=pr.snapshot(),
                changes=changes or {},
            )
        )
