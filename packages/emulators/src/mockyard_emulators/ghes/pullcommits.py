"""Commit -> pull-request association and ``update-branch`` (merge the base into the head).

Association (``commits/{sha}/pulls``). What the emulator knows per pull request: its head and
base SHAs (for a merged PR, as they were at the merge) and, once merged, the merge or squash
commit. A PR *contains* a commit when the commit is in ``base..head``. A merged PR
*introduced* the commits it contained (merge method ``merge``: they reach the base branch
with the merge commit) and its merge commit itself (``merge``: the two-parent commit;
``squash``: the squash commit, the only one that reaches the base). ``rebase`` merges are not
emulated (the merge answers 405), so there are no rebased copies to associate.

* A commit on the default branch: the merged PRs that introduced it.
* Any other commit: the open PRs that contain it and the merged PRs that introduced it (for
  a squash merge, the PR's original commits stay on its head branch only).

``update-branch`` merges the base's tip into the head branch (parents head, base; message
``Merge branch '<base>' into <head>``; author the caller, committer ``GitHub Enterprise``) and
moves the head branch through the same path as a REST ref update: ``push`` webhook,
``synchronize``, ``refs/pull/<n>/head``, check suites, a new test merge. The checks run before
the 202; the merge itself runs at once (``pulls.update_branch_delay: 0``) or that many seconds
later in the background, as GitHub's job does (it is then re-checked and skipped when the head
moved or the merge no longer applies; the PR timeline records the outcome).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.plumbing import GitRepo, Person
from mockyard_emulators.ghes.repos import RepoMeta

if TYPE_CHECKING:
    from mockyard_emulators.ghes.pulls import PullRequest
    from mockyard_emulators.ghes.service import GhesService

log = logging.getLogger(__name__)


def _error(status: int, message: str, errors: list[dict] | None = None) -> Exception:
    from mockyard_emulators.ghes.service import ServiceError

    return ServiceError(status, message, errors)


def merge_method(pr: PullRequest) -> str | None:
    for entry in reversed(pr.timeline):
        if entry.get("event") == "merged":
            return entry.get("method")
    return None


async def _contains(git: GitRepo, pr: PullRequest, sha: str) -> bool:
    return (await git.is_ancestor(sha, pr.head_sha)
            and not await git.is_ancestor(sha, pr.base_sha))


async def associated_pulls(svc: GhesService, repo: RepoMeta, sha: str) -> list[PullRequest]:
    """The PRs ``commits/{sha}/pulls`` lists for the commit ``sha`` (oldest number first)."""
    git = svc.store.git(repo)
    tip = await git.ref_sha(f"refs/heads/{repo.default_branch}")
    on_default = tip is not None and await git.is_ancestor(sha, tip)
    out = []
    for pr in svc.pulls.for_repo(repo):
        if pr.merged:
            introduced = sha == pr.merge_commit_sha or (
                merge_method(pr) != "squash" and await _contains(git, pr, sha))
            if introduced or (not on_default and await _contains(git, pr, sha)):
                out.append(pr)
        elif pr.state == "open" and not on_default:
            await svc.pulls.refresh(repo, pr, mergeable=False)
            if await _contains(git, pr, sha):
                out.append(pr)
    return out


class BranchUpdater:
    def __init__(self, service: GhesService) -> None:
        self.svc = service
        self._tasks: set[asyncio.Task[None]] = set()

    def reset(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

    async def _check(self, repo: RepoMeta, pr: PullRequest,
                     expected_head_sha: str | None) -> None:
        if pr.state != "open":
            raise _error(422, "Validation Failed", [{
                "resource": "PullRequest", "code": "custom",
                "message": "Cannot update a closed pull request."}])
        git = self.svc.store.git(repo)
        await self.svc.pulls.refresh(repo, pr, mergeable=False)
        if expected_head_sha is not None and expected_head_sha != pr.head_sha:
            raise _error(422, "expected head sha didn't match current head ref.")
        if await git.ref_sha(f"refs/heads/{pr.head_ref}") != pr.head_sha:
            raise _error(422, "Validation Failed", [{
                "resource": "PullRequest", "code": "custom",
                "message": "The head branch of this pull request does not exist or moved."}])
        if await git.is_ancestor(pr.base_sha, pr.head_sha):
            raise _error(422, "There are no new commits on the base branch.")
        clean, _ = await self.svc.pulls.merge_tree(git, pr.head_sha, pr.base_sha)
        if not clean:
            raise _error(422, "merge conflict between base and head")

    async def update(self, repo: RepoMeta, pr: PullRequest, identity: Identity,
                     expected_head_sha: str | None, request_id: str | None) -> None:
        """Validate (raises ``ServiceError`` 422), then merge now or after the delay."""
        await self._check(repo, pr, expected_head_sha)
        delay = self.svc.config.pulls.update_branch_delay
        if delay <= 0:
            await self._merge(repo, pr, identity, pr.head_sha, request_id)
            return
        task = asyncio.create_task(
            self._later(delay, self.svc.generation, repo, pr, identity, pr.head_sha,
                        request_id), name=f"update-branch-{repo.full_name}#{pr.number}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _later(self, delay: float, generation: int, repo: RepoMeta, pr: PullRequest,
                     identity: Identity, head: str, request_id: str | None) -> None:
        await asyncio.sleep(delay)
        if generation != self.svc.generation or self.svc.pulls.get(repo, pr.number) is not pr:
            return
        from mockyard_emulators.ghes.service import ServiceError

        try:
            await self._check(repo, pr, head)
            await self._merge(repo, pr, identity, head, request_id)
        except ServiceError as exc:
            self.svc.pulls.note(repo, pr, "branch_update_failed", identity,
                                {"reason": exc.message if not exc.errors
                                 else exc.errors[0].get("message", exc.message)})
        except Exception:
            log.exception("update-branch of %s#%d failed", repo.full_name, pr.number)

    async def _merge(self, repo: RepoMeta, pr: PullRequest, identity: Identity, head: str,
                     request_id: str | None) -> None:
        git = self.svc.store.git(repo)
        base = pr.base_sha
        clean, tree = await self.svc.pulls.merge_tree(git, head, base)
        if not clean or tree is None:
            raise _error(422, "merge conflict between base and head")
        author = self.svc.person_for(identity)
        committer = Person("GitHub Enterprise",
                           f"noreply@{self.svc.config.enterprise.hostname}", author.date)
        message = f"Merge branch '{pr.base_ref}' into {pr.head_ref}\n"
        sha = await git.commit_tree(tree, [head, base], message, author, committer)
        from mockyard_emulators.ghes.service import ServiceError

        try:
            await self.svc.set_ref(repo, f"refs/heads/{pr.head_ref}", sha, expected_old=head,
                                   identity=identity, request_id=request_id)
        except ServiceError as exc:
            if exc.status == 409:
                raise _error(422, "expected head sha didn't match current head ref.") from None
            raise
        self.svc.pulls.note(repo, pr, "branch_updated", identity,
                            {"before": head, "after": sha, "base": base})
