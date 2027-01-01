"""JSON shapes of the GHES REST API (field sets from the 3.16 OpenAPI schemas and examples)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from mockyard_emulators.ghes.apps import AppState
from mockyard_emulators.ghes.checks import CheckRun, CheckSuite, CommitStatus
from mockyard_emulators.ghes.config import AppInstallation
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.plumbing import CommitData, FileDiff, RefInfo, TreeEntry
from mockyard_emulators.ghes.protection import branch_summary
from mockyard_emulators.ghes.pulls import IssueComment, PullRequest
from mockyard_emulators.ghes.repos import RepoMeta, legacy_node_id
from mockyard_emulators.ghes.service import Account, GhesService

UNSIGNED = {"verified": False, "reason": "unsigned", "signature": None, "payload": None}


def q(path: str) -> str:
    """Quote a git path or ref for a URL, keeping ``/``."""
    return quote(path, safe="/")


def b64_lines(data: bytes) -> str:
    """Base64 with a newline after every 60 characters (and at the end), as GitHub sends."""
    text = base64.b64encode(data).decode()
    return "".join(text[i : i + 60] + "\n" for i in range(0, len(text), 60))


@dataclass(frozen=True)
class Urls:
    web: str
    """``http://host`` (+ mount prefix): html_url, clone_url, raw."""
    host: str
    isolated: bool = False
    """``enterprise.subdomain_isolation``: raw files and avatars are on their subdomains."""
    api_host: bool = False
    """The request came to ``api.<host>``: API URLs keep that form (no ``/api/v3``)."""

    def sub(self, label: str) -> str:
        """``http://<label>.host`` (+ mount prefix): an isolation subdomain of ``web``."""
        scheme, _, rest = self.web.partition("://")
        return f"{scheme}://{label}.{rest}"

    @property
    def api(self) -> str:
        return self.sub("api") if self.api_host else f"{self.web}/api/v3"

    def repo_api(self, repo: RepoMeta) -> str:
        return f"{self.api}/repos/{repo.owner}/{repo.name}"

    def repo_web(self, repo: RepoMeta) -> str:
        return f"{self.web}/{repo.owner}/{repo.name}"

    def raw(self, repo: RepoMeta, ref: str, path: str) -> str:
        base = self.sub("raw") if self.isolated else f"{self.web}/raw"
        return f"{base}/{repo.owner}/{repo.name}/{q(ref)}/{q(path)}"

    def avatar(self, kind: str, ident: int) -> str:
        """``kind``: ``u`` (a user, organization or bot) or ``b`` (a business)."""
        base = self.sub("avatars") if self.isolated else f"{self.web}/avatars"
        return f"{base}/{kind}/{ident}"


class Renderer:
    def __init__(self, service: GhesService, urls: Urls) -> None:
        self.svc = service
        self.u = urls

    # ---------------------------------------------------------------------------- users

    def simple_user(self, a: Account) -> dict[str, Any]:
        api = f"{self.u.api}/users/{a.login}"
        return {
            "login": a.login,
            "id": a.id,
            "node_id": a.node_id,
            "avatar_url": self.u.avatar("u", a.id),
            "gravatar_id": "",
            "url": api,
            "html_url": (
                f"{self.u.web}/apps/{a.app_slug}" if a.app_slug else f"{self.u.web}/{a.login}"
            ),
            "followers_url": f"{api}/followers",
            "following_url": f"{api}/following{{/other_user}}",
            "gists_url": f"{api}/gists{{/gist_id}}",
            "starred_url": f"{api}/starred{{/owner}}{{/repo}}",
            "subscriptions_url": f"{api}/subscriptions",
            "organizations_url": f"{api}/orgs",
            "repos_url": f"{api}/repos",
            "events_url": f"{api}/events{{/privacy}}",
            "received_events_url": f"{api}/received_events",
            "type": a.type,
            "site_admin": a.site_admin,
            "user_view_type": "public",
        }

    def _repo_counts(self, a: Account) -> tuple[int, int]:
        repos = [r for r in self.svc.store.all() if r.owner.lower() == a.login.lower()]
        public = sum(1 for r in repos if not r.private)
        return public, len(repos) - public

    def public_user(self, a: Account) -> dict[str, Any]:
        public, _ = self._repo_counts(a)
        out = self.simple_user(a)
        out.update(
            {
                "name": a.name,
                "company": None,
                "blog": "",
                "location": None,
                "email": a.email,
                "hireable": None,
                "bio": a.description,
                "twitter_username": None,
                "public_repos": public,
                "public_gists": 0,
                "followers": 0,
                "following": 0,
                "created_at": a.created_at,
                "updated_at": a.created_at,
            }
        )
        return out

    def private_user(self, a: Account) -> dict[str, Any]:
        _, private = self._repo_counts(a)
        out = self.public_user(a)
        out["user_view_type"] = "private"
        out["email"] = self.svc.email_of(a)
        out.update(
            {
                "private_gists": 0,
                "total_private_repos": private,
                "owned_private_repos": private,
                "disk_usage": 0,
                "collaborators": 0,
                "two_factor_authentication": False,
                "plan": {
                    "name": "enterprise",
                    "space": 976562499,
                    "collaborators": 0,
                    "private_repos": 9999,
                },
            }
        )
        return out

    def organization_full(self, a: Account) -> dict[str, Any]:
        public, private = self._repo_counts(a)
        api = f"{self.u.api}/orgs/{a.login}"
        return {
            "login": a.login,
            "id": a.id,
            "node_id": a.node_id,
            "url": api,
            "repos_url": f"{api}/repos",
            "events_url": f"{api}/events",
            "hooks_url": f"{api}/hooks",
            "issues_url": f"{api}/issues",
            "members_url": f"{api}/members{{/member}}",
            "public_members_url": f"{api}/public_members{{/member}}",
            "avatar_url": self.u.avatar("u", a.id),
            "description": a.description,
            "name": a.name or a.login,
            "company": "",
            "blog": f"{self.u.web}/{a.login}",
            "location": "",
            "email": f"{a.login}@{self.svc.config.enterprise.hostname}",
            "twitter_username": None,
            "is_verified": False,
            "has_organization_projects": True,
            "has_repository_projects": True,
            "public_repos": public,
            "public_gists": 0,
            "followers": 0,
            "following": 0,
            "html_url": f"{self.u.web}/{a.login}",
            "created_at": a.created_at,
            "updated_at": a.created_at,
            "archived_at": None,
            "type": "Organization",
            "total_private_repos": private,
            "owned_private_repos": private,
            "default_repository_branch": a.default_branch,
            "members_can_create_repositories": True,
        }

    def user_for_email(self, email: str) -> dict[str, Any] | None:
        acct = self.svc.user_by_email(email)
        return self.simple_user(acct) if acct else None

    # ----------------------------------------------------------------------- repositories

    def _repo_base(self, r: RepoMeta, identity: Identity) -> dict[str, Any]:
        owner = self.svc.account(r.owner)
        assert owner is not None
        R = self.u.repo_api(r)
        web = self.u.repo_web(r)
        out: dict[str, Any] = {
            "id": r.id,
            "node_id": r.node_id,
            "name": r.name,
            "full_name": r.full_name,
            "owner": self.simple_user(owner),
            "private": r.private,
            "html_url": web,
            "description": r.description,
            "fork": False,
            "url": R,
            "archive_url": f"{R}/{{archive_format}}{{/ref}}",
            "assignees_url": f"{R}/assignees{{/user}}",
            "blobs_url": f"{R}/git/blobs{{/sha}}",
            "branches_url": f"{R}/branches{{/branch}}",
            "collaborators_url": f"{R}/collaborators{{/collaborator}}",
            "comments_url": f"{R}/comments{{/number}}",
            "commits_url": f"{R}/commits{{/sha}}",
            "compare_url": f"{R}/compare/{{base}}...{{head}}",
            "contents_url": f"{R}/contents/{{+path}}",
            "contributors_url": f"{R}/contributors",
            "deployments_url": f"{R}/deployments",
            "downloads_url": f"{R}/downloads",
            "events_url": f"{R}/events",
            "forks_url": f"{R}/forks",
            "git_commits_url": f"{R}/git/commits{{/sha}}",
            "git_refs_url": f"{R}/git/refs{{/sha}}",
            "git_tags_url": f"{R}/git/tags{{/sha}}",
            "git_url": f"git://{self.u.host}/{r.full_name}.git",
            "issue_comment_url": f"{R}/issues/comments{{/number}}",
            "issue_events_url": f"{R}/issues/events{{/number}}",
            "issues_url": f"{R}/issues{{/number}}",
            "keys_url": f"{R}/keys{{/key_id}}",
            "labels_url": f"{R}/labels{{/name}}",
            "languages_url": f"{R}/languages",
            "merges_url": f"{R}/merges",
            "milestones_url": f"{R}/milestones{{/number}}",
            "notifications_url": f"{R}/notifications{{?since,all,participating}}",
            "pulls_url": f"{R}/pulls{{/number}}",
            "releases_url": f"{R}/releases{{/id}}",
            "ssh_url": f"git@{self.u.host.split(':')[0]}:{r.full_name}.git",
            "stargazers_url": f"{R}/stargazers",
            "statuses_url": f"{R}/statuses/{{sha}}",
            "subscribers_url": f"{R}/subscribers",
            "subscription_url": f"{R}/subscription",
            "tags_url": f"{R}/tags",
            "teams_url": f"{R}/teams",
            "trees_url": f"{R}/git/trees{{/sha}}",
            "clone_url": f"{web}.git",
            "mirror_url": None,
            "hooks_url": f"{R}/hooks",
            "svn_url": web,
            "homepage": r.homepage,
            "language": None,
            "forks_count": 0,
            "stargazers_count": 0,
            "watchers_count": 0,
            "size": 0,
            "default_branch": r.default_branch,
            "open_issues_count": 0,
            "is_template": False,
            "topics": list(r.topics),
            "has_issues": r.has_issues,
            "has_projects": r.has_projects,
            "has_wiki": r.has_wiki,
            "has_pages": False,
            "has_downloads": True,
            "has_discussions": False,
            "archived": r.archived,
            "disabled": False,
            "visibility": r.visibility,
            "pushed_at": r.pushed_at,
            "created_at": r.created_at,
            "updated_at": r.updated_at,
        }
        if identity.authenticated:
            write = self.svc.can_write(r, identity)
            out["permissions"] = {
                "admin": write,
                "maintain": write,
                "push": write,
                "triage": write,
                "pull": True,
            }
        out.update({"forks": 0, "open_issues": 0, "watchers": 0})
        return out

    def minimal_repository(self, r: RepoMeta, identity: Identity) -> dict[str, Any]:
        out = self._repo_base(r, identity)
        out["license"] = None
        out["allow_forking"] = True
        out["web_commit_signoff_required"] = False
        return out

    def full_repository(self, r: RepoMeta, identity: Identity) -> dict[str, Any]:
        out = self._repo_base(r, identity)
        owner = self.svc.account(r.owner)
        assert owner is not None
        out.update(
            {
                "allow_rebase_merge": True,
                "allow_squash_merge": True,
                "allow_auto_merge": False,
                "delete_branch_on_merge": False,
                "allow_merge_commit": True,
                "allow_update_branch": False,
                "use_squash_pr_title_as_default": False,
                "squash_merge_commit_title": "COMMIT_OR_PR_TITLE",
                "squash_merge_commit_message": "COMMIT_MESSAGES",
                "merge_commit_title": "MERGE_MESSAGE",
                "merge_commit_message": "PR_TITLE",
                "allow_forking": True,
                "web_commit_signoff_required": False,
                "license": None,
                "network_count": 0,
                "subscribers_count": 0,
            }
        )
        if owner.type == "Organization":
            out["organization"] = self.simple_user(owner)
        return out

    # ---------------------------------------------------------------------------- commits

    def commit(
        self,
        r: RepoMeta,
        c: CommitData,
        *,
        files: list[FileDiff] | None = None,
    ) -> dict[str, Any]:
        R = self.u.repo_api(r)
        out: dict[str, Any] = {
            "url": f"{R}/commits/{c.sha}",
            "sha": c.sha,
            "node_id": legacy_node_id("Commit", f"{r.id}:{c.sha}"),
            "html_url": f"{self.u.repo_web(r)}/commit/{c.sha}",
            "comments_url": f"{R}/commits/{c.sha}/comments",
            "commit": {
                "url": f"{R}/git/commits/{c.sha}",
                "author": {"name": c.author.name, "email": c.author.email, "date": c.author.date},
                "committer": {
                    "name": c.committer.name,
                    "email": c.committer.email,
                    "date": c.committer.date,
                },
                "message": c.message.rstrip("\n"),
                "tree": {"sha": c.tree, "url": f"{R}/git/trees/{c.tree}"},
                "comment_count": 0,
                "verification": dict(UNSIGNED),
            },
            "author": self.user_for_email(c.author.email),
            "committer": self.user_for_email(c.committer.email),
            "parents": [
                {
                    "sha": p,
                    "url": f"{R}/commits/{p}",
                    "html_url": f"{self.u.repo_web(r)}/commit/{p}",
                }
                for p in c.parents
            ],
        }
        if files is not None:
            adds = sum(f.additions for f in files)
            dels = sum(f.deletions for f in files)
            out["stats"] = {"total": adds + dels, "additions": adds, "deletions": dels}
            out["files"] = [self.diff_entry(r, c.sha, f) for f in files]
        return out

    def diff_entry(self, r: RepoMeta, ref: str, f: FileDiff) -> dict[str, Any]:
        R = self.u.repo_api(r)
        web = self.u.repo_web(r)
        out: dict[str, Any] = {
            "sha": f.new_sha if f.new_sha else f.old_sha,
            "filename": f.path,
            "status": f.status,
            "additions": f.additions,
            "deletions": f.deletions,
            "changes": f.additions + f.deletions,
            "blob_url": f"{web}/blob/{ref}/{q(f.path)}",
            "raw_url": f"{web}/raw/{ref}/{q(f.path)}",
            "contents_url": f"{R}/contents/{q(f.path)}?ref={ref}",
        }
        if f.patch is not None:
            out["patch"] = f.patch
        if f.old_path is not None and f.status == "renamed":
            out["previous_filename"] = f.old_path
        return out

    def git_commit(self, r: RepoMeta, c: CommitData) -> dict[str, Any]:
        R = self.u.repo_api(r)
        return {
            "sha": c.sha,
            "node_id": legacy_node_id("Commit", f"{r.id}:{c.sha}"),
            "url": f"{R}/git/commits/{c.sha}",
            "html_url": f"{self.u.repo_web(r)}/commit/{c.sha}",
            "author": {"name": c.author.name, "email": c.author.email, "date": c.author.date},
            "committer": {
                "name": c.committer.name,
                "email": c.committer.email,
                "date": c.committer.date,
            },
            "tree": {"sha": c.tree, "url": f"{R}/git/trees/{c.tree}"},
            "message": c.message.rstrip("\n"),
            "parents": [
                {
                    "sha": p,
                    "url": f"{R}/git/commits/{p}",
                    "html_url": f"{self.u.repo_web(r)}/commit/{p}",
                }
                for p in c.parents
            ],
            "verification": dict(UNSIGNED),
        }

    def git_ref(self, r: RepoMeta, ref: RefInfo) -> dict[str, Any]:
        R = self.u.repo_api(r)
        kind = {"commit": "commits", "tag": "tags", "tree": "trees", "blob": "blobs"}
        return {
            "ref": ref.name,
            "node_id": legacy_node_id("Ref", f"{r.id}:{ref.name}"),
            "url": f"{R}/git/{q(ref.name)}",
            "object": {
                "sha": ref.sha,
                "type": ref.type,
                "url": f"{R}/git/{kind.get(ref.type, 'commits')}/{ref.sha}",
            },
        }

    def short_branch(self, r: RepoMeta, name: str, sha: str) -> dict[str, Any]:
        return {
            "name": name,
            "commit": {"sha": sha, "url": f"{self.u.repo_api(r)}/commits/{sha}"},
            "protected": self.svc.protection.get(r, name) is not None,
        }

    def branch_with_protection(self, r: RepoMeta, name: str, c: CommitData) -> dict[str, Any]:
        R = self.u.repo_api(r)
        return {
            "name": name,
            "commit": self.commit(r, c),
            "_links": {
                "self": f"{R}/branches/{q(name)}",
                "html": f"{self.u.repo_web(r)}/tree/{q(name)}",
            },
            "protected": self.svc.protection.get(r, name) is not None,
            "protection": branch_summary(self.svc.protection.get(r, name)),
            "protection_url": f"{R}/branches/{q(name)}/protection",
        }

    # --------------------------------------------------------------------------- contents

    def content_entry(
        self, r: RepoMeta, ref: str, e: TreeEntry, *, with_ref: bool = True,
        listing: bool = False,
    ) -> dict[str, Any]:
        """One contents item. In a directory ``listing`` submodules are typed ``file`` (the
        description says so, "for backwards compatibility")."""
        R = self.u.repo_api(r)
        typ = {"tree": "dir", "commit": "file" if listing else "submodule"}.get(e.type, "file")
        if e.mode == "120000":
            typ = "symlink"
        name = e.path.rsplit("/", 1)[-1]
        self_url = f"{R}/contents/{q(e.path)}" + (f"?ref={quote(ref, safe='')}" if with_ref else "")
        git_kind = "trees" if e.type == "tree" else "blobs"
        git_url = None if e.type == "commit" else f"{R}/git/{git_kind}/{e.sha}"
        html_kind = "tree" if e.type in ("tree", "commit") else "blob"
        html_url = f"{self.u.repo_web(r)}/{html_kind}/{q(ref)}/{q(e.path)}"
        download = self.u.raw(r, ref, e.path) if typ in ("file", "symlink") else None
        return {
            "type": typ,
            "size": e.size or 0,
            "name": name,
            "path": e.path,
            "sha": e.sha,
            "url": self_url,
            "git_url": git_url,
            "html_url": html_url,
            "download_url": download,
            "_links": {"self": self_url, "git": git_url, "html": html_url},
        }

    def tree_entry(self, r: RepoMeta, e: TreeEntry) -> dict[str, Any]:
        R = self.u.repo_api(r)
        out: dict[str, Any] = {"path": e.path, "mode": e.mode, "type": e.type, "sha": e.sha}
        if e.type == "blob":
            out["size"] = e.size or 0
            out["url"] = f"{R}/git/blobs/{e.sha}"
        elif e.type == "tree":
            out["url"] = f"{R}/git/trees/{e.sha}"
        return out

    # ------------------------------------------------------------------- enterprise

    def enterprise(self) -> dict[str, Any]:
        ent = self.svc.config.enterprise
        return {
            "id": 1,
            "slug": ent.slug,
            "name": ent.slug,
            "node_id": legacy_node_id("Enterprise", 1),
            "avatar_url": self.u.avatar("b", 1),
            "description": None,
            "website_url": None,
            "html_url": f"{self.u.web}/enterprises/{ent.slug}",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }

    def account_object(self, login: str) -> dict[str, Any]:
        """A user/organization as ``simple-user``, or the enterprise object."""
        if self.svc.apps.is_enterprise(login):
            return self.enterprise()
        acct = self.svc.account(login)
        assert acct is not None
        return self.simple_user(acct)

    def org_simple(self, a: Account) -> dict[str, Any]:
        api = f"{self.u.api}/orgs/{a.login}"
        return {
            "login": a.login,
            "id": a.id,
            "node_id": a.node_id,
            "url": api,
            "repos_url": f"{api}/repos",
            "events_url": f"{api}/events",
            "hooks_url": f"{api}/hooks",
            "issues_url": f"{api}/issues",
            "members_url": f"{api}/members{{/member}}",
            "public_members_url": f"{api}/public_members{{/member}}",
            "avatar_url": self.u.avatar("u", a.id),
            "description": a.description,
        }

    def author_association(self, repo: RepoMeta, login: str) -> str:
        if login.lower() == repo.owner.lower():
            return "OWNER"
        owner = self.svc.account(repo.owner)
        acct = self.svc.account(login)
        if acct is not None and acct.type == "Bot":
            return "NONE"
        if owner is not None and owner.type == "Organization":
            members = owner.members
            if members is None or login.lower() in {m.lower() for m in members}:
                return "MEMBER"
        return "CONTRIBUTOR"

    def user_or_ghost(self, login: str) -> dict[str, Any]:
        acct = self.svc.account(login)
        if acct is None:
            acct = Account("ghost", 10001, "User")
        return self.simple_user(acct)

    # ------------------------------------------------------------------- pull requests

    def pull_request(
        self, r: RepoMeta, pr: PullRequest, identity: Identity, *, full: bool = True
    ) -> dict[str, Any]:
        R = self.u.repo_api(r)
        web = self.u.repo_web(r)
        n = pr.number
        owner = self.svc.account(r.owner)
        assert owner is not None
        repo_json = self.full_repository(r, identity)

        def side(ref: str, sha: str) -> dict[str, Any]:
            return {
                "label": f"{r.owner}:{ref}",
                "ref": ref,
                "sha": sha,
                "user": self.simple_user(owner),
                "repo": repo_json,
            }

        out: dict[str, Any] = {
            "url": f"{R}/pulls/{n}",
            "id": pr.id,
            "node_id": legacy_node_id("PullRequest", pr.id),
            "html_url": f"{web}/pull/{n}",
            "diff_url": f"{web}/pull/{n}.diff",
            "patch_url": f"{web}/pull/{n}.patch",
            "issue_url": f"{R}/issues/{n}",
            "number": n,
            "state": pr.state,
            "locked": False,
            "title": pr.title,
            "user": self.user_or_ghost(pr.user),
            "body": pr.body,
            "created_at": pr.created_at,
            "updated_at": pr.updated_at,
            "closed_at": pr.closed_at,
            "merged_at": pr.merged_at,
            "merge_commit_sha": pr.merge_commit_sha,
            "assignee": None,
            "assignees": [],
            "requested_reviewers": [],
            "requested_teams": [],
            "labels": self.svc.labels.render_for(self, r, n),
            "milestone": None,
            "draft": pr.draft,
            "commits_url": f"{R}/pulls/{n}/commits",
            "review_comments_url": f"{R}/pulls/{n}/comments",
            "review_comment_url": f"{R}/pulls/comments{{/number}}",
            "comments_url": f"{R}/issues/{n}/comments",
            "statuses_url": f"{R}/statuses/{pr.head_sha}",
            "head": side(pr.head_ref, pr.head_sha),
            "base": side(pr.base_ref, pr.base_sha),
            "_links": {
                "self": {"href": f"{R}/pulls/{n}"},
                "html": {"href": f"{web}/pull/{n}"},
                "issue": {"href": f"{R}/issues/{n}"},
                "comments": {"href": f"{R}/issues/{n}/comments"},
                "review_comments": {"href": f"{R}/pulls/{n}/comments"},
                "review_comment": {"href": f"{R}/pulls/comments{{/number}}"},
                "commits": {"href": f"{R}/pulls/{n}/commits"},
                "statuses": {"href": f"{R}/statuses/{pr.head_sha}"},
            },
            "author_association": self.author_association(r, pr.user),
            "auto_merge": None,
            "active_lock_reason": None,
        }
        if full:
            commits, additions, deletions, changed = pr.stats
            mergeable, state = self.svc.pulls.mergeable_state(r, pr)
            out.update(
                {
                    "merged": pr.merged,
                    "mergeable": mergeable,
                    "rebaseable": mergeable,
                    "mergeable_state": state,
                    "merged_by": self.user_or_ghost(pr.merged_by) if pr.merged_by else None,
                    "comments": pr.comments,
                    "review_comments": 0,
                    "maintainer_can_modify": pr.maintainer_can_modify,
                    "commits": commits,
                    "additions": additions,
                    "deletions": deletions,
                    "changed_files": changed,
                }
            )
        return out

    def issue_for_pull(self, r: RepoMeta, pr: PullRequest) -> dict[str, Any]:
        R = self.u.repo_api(r)
        web = self.u.repo_web(r)
        n = pr.number
        return {
            "id": pr.issue_id,
            "node_id": legacy_node_id("Issue", pr.issue_id),
            "url": f"{R}/issues/{n}",
            "repository_url": R,
            "labels_url": f"{R}/issues/{n}/labels{{/name}}",
            "comments_url": f"{R}/issues/{n}/comments",
            "events_url": f"{R}/issues/{n}/events",
            "html_url": f"{web}/pull/{n}",
            "number": n,
            "state": pr.state,
            "state_reason": None,
            "title": pr.title,
            "body": pr.body,
            "user": self.user_or_ghost(pr.user),
            "labels": self.svc.labels.render_for(self, r, n),
            "assignee": None,
            "assignees": [],
            "milestone": None,
            "locked": False,
            "active_lock_reason": None,
            "comments": pr.comments,
            "pull_request": {
                "url": f"{R}/pulls/{n}",
                "html_url": f"{web}/pull/{n}",
                "diff_url": f"{web}/pull/{n}.diff",
                "patch_url": f"{web}/pull/{n}.patch",
                "merged_at": pr.merged_at,
            },
            "closed_at": pr.closed_at,
            "created_at": pr.created_at,
            "updated_at": pr.updated_at,
            "draft": pr.draft,
            "author_association": self.author_association(r, pr.user),
            "reactions": self.reactions(f"{R}/issues/{n}/reactions"),
            "timeline_url": f"{R}/issues/{n}/timeline",
            "performed_via_github_app": None,
        }

    @staticmethod
    def reactions(url: str) -> dict[str, Any]:
        keys = ["+1", "-1", "laugh", "confused", "heart", "hooray", "eyes", "rocket"]
        return {"url": url, "total_count": 0, **{k: 0 for k in keys}}

    def issue_comment(self, r: RepoMeta, c: IssueComment) -> dict[str, Any]:
        R = self.u.repo_api(r)
        app = self.svc.apps.apps.get(c.app_id) if c.app_id is not None else None
        return {
            "id": c.id,
            "node_id": legacy_node_id("IssueComment", c.id),
            "url": f"{R}/issues/comments/{c.id}",
            "html_url": f"{self.u.repo_web(r)}/pull/{c.number}#issuecomment-{c.id}",
            "body": c.body,
            "user": self.user_or_ghost(c.user),
            "created_at": c.created_at,
            "updated_at": c.updated_at,
            "issue_url": f"{R}/issues/{c.number}",
            "author_association": self.author_association(r, c.user),
            "performed_via_github_app": self.integration(app) if app else None,
            "reactions": self.reactions(f"{R}/issues/comments/{c.id}/reactions"),
        }

    # -------------------------------------------------------------------------- apps

    def integration(self, app: AppState) -> dict[str, Any]:
        cfg = app.config
        return {
            "id": cfg.id,
            "slug": cfg.slug,
            "node_id": legacy_node_id("Integration", cfg.id),
            "client_id": cfg.effective_client_id(),
            "owner": self.account_object(cfg.owner),
            "name": cfg.name or cfg.slug,
            "description": cfg.description,
            "external_url": f"{self.u.web}/apps/{cfg.slug}",
            "html_url": f"{self.u.web}/apps/{cfg.slug}",
            "created_at": cfg.created_at,
            "updated_at": cfg.created_at,
            "permissions": dict(cfg.permissions),
            "events": list(cfg.events),
            "installations_count": len(app.installations),
        }

    def installation(self, app: AppState, inst: AppInstallation) -> dict[str, Any]:
        enterprise = self.svc.apps.is_enterprise(inst.account)
        acct = None if enterprise else self.svc.account(inst.account)
        if enterprise:
            target_type, target_id = "Enterprise", 1
        else:
            assert acct is not None
            target_type, target_id = acct.type, acct.id
        return {
            "id": inst.id,
            "account": self.account_object(inst.account),
            "repository_selection": inst.repository_selection,
            "access_tokens_url": f"{self.u.api}/app/installations/{inst.id}/access_tokens",
            "repositories_url": f"{self.u.api}/installation/repositories",
            "html_url": (
                f"{self.u.web}/enterprises/{inst.account}/settings/installations/{inst.id}"
                if enterprise
                else f"{self.u.web}/organizations/{inst.account}/settings/installations/{inst.id}"
                if target_type == "Organization"
                else f"{self.u.web}/settings/installations/{inst.id}"
            ),
            "app_id": app.id,
            "client_id": app.config.effective_client_id(),
            "app_slug": app.slug,
            "target_id": target_id,
            "target_type": target_type,
            "permissions": dict(app.config.permissions),
            "events": list(app.config.events),
            "created_at": inst.created_at,
            "updated_at": inst.created_at,
            "single_file_name": None,
            "has_multiple_single_files": False,
            "single_file_paths": [],
            "suspended_by": None,
            "suspended_at": None,
        }

    # ------------------------------------------------------------------------ checks

    def pull_requests_minimal(self, r: RepoMeta, sha: str) -> list[dict[str, Any]]:
        R = self.u.repo_api(r)
        repo = {"id": r.id, "url": R, "name": r.name}
        return [
            {
                "id": pr.id,
                "number": pr.number,
                "url": f"{R}/pulls/{pr.number}",
                "head": {"ref": pr.head_ref, "sha": pr.head_sha, "repo": repo},
                "base": {"ref": pr.base_ref, "sha": pr.base_sha, "repo": repo},
            }
            for pr in self.svc.pulls.for_repo(r)
            if pr.state == "open" and pr.head_sha == sha
        ]

    def check_run(self, r: RepoMeta, run: CheckRun) -> dict[str, Any]:
        R = self.u.repo_api(r)
        app = self.svc.apps.apps[run.app_id]
        return {
            "id": run.id,
            "head_sha": run.head_sha,
            "node_id": legacy_node_id("CheckRun", run.id),
            "external_id": run.external_id,
            "url": f"{R}/check-runs/{run.id}",
            "html_url": f"{self.u.repo_web(r)}/runs/{run.id}",
            "details_url": run.details_url,
            "status": run.status,
            "conclusion": run.conclusion,
            "started_at": run.started_at,
            "completed_at": run.completed_at,
            "output": {
                "title": run.output.get("title"),
                "summary": run.output.get("summary"),
                "text": run.output.get("text"),
                "annotations_count": len(run.annotations),
                "annotations_url": f"{R}/check-runs/{run.id}/annotations",
            },
            "name": run.name,
            "check_suite": {"id": run.suite_id},
            "app": self.integration(app),
            "pull_requests": self.pull_requests_minimal(r, run.head_sha),
        }

    def annotation(self, r: RepoMeta, run: CheckRun, a: dict[str, Any]) -> dict[str, Any]:
        return {
            "path": a["path"],
            "blob_href": f"{self.u.repo_web(r)}/blob/{run.head_sha}/{q(a['path'])}",
            "start_line": a["start_line"],
            "end_line": a["end_line"],
            "start_column": a.get("start_column"),
            "end_column": a.get("end_column"),
            "annotation_level": a["annotation_level"],
            "title": a.get("title"),
            "message": a["message"],
            "raw_details": a.get("raw_details"),
        }

    def check_suite(self, r: RepoMeta, suite: CheckSuite, head: CommitData,
                    runs_count: int, identity: Identity) -> dict[str, Any]:
        R = self.u.repo_api(r)
        app = self.svc.apps.apps[suite.app_id]
        return {
            "id": suite.id,
            "node_id": legacy_node_id("CheckSuite", suite.id),
            "head_branch": suite.head_branch,
            "head_sha": suite.head_sha,
            "status": suite.status,
            "conclusion": suite.conclusion,
            "url": f"{R}/check-suites/{suite.id}",
            "before": suite.before,
            "after": suite.after,
            "pull_requests": self.pull_requests_minimal(r, suite.head_sha),
            "app": self.integration(app),
            "repository": self.minimal_repository(r, identity),
            "created_at": suite.created_at,
            "updated_at": suite.updated_at,
            "head_commit": self.simple_commit(head),
            "latest_check_runs_count": runs_count,
            "check_runs_url": f"{R}/check-suites/{suite.id}/check-runs",
            "rerequestable": True,
            "runs_rerequestable": True,
        }

    @staticmethod
    def simple_commit(c: CommitData) -> dict[str, Any]:
        return {
            "id": c.sha,
            "tree_id": c.tree,
            "message": c.message.rstrip("\n"),
            "timestamp": c.committer.date,
            "author": {"name": c.author.name, "email": c.author.email},
            "committer": {"name": c.committer.name, "email": c.committer.email},
        }

    def commit_status(self, r: RepoMeta, st: CommitStatus, *, simple: bool = False
                      ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "url": f"{self.u.repo_api(r)}/statuses/{st.sha}",
            "avatar_url": self.u.avatar("u", self.svc.account(st.creator).id)
            if self.svc.account(st.creator) else None,
            "id": st.id,
            "node_id": legacy_node_id("StatusContext", st.id),
            "state": st.state,
            "description": st.description,
            "target_url": st.target_url,
            "context": st.context,
            "created_at": st.created_at,
            "updated_at": st.updated_at,
        }
        if not simple:
            out["creator"] = self.user_or_ghost(st.creator)
        return out
