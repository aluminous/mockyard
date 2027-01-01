"""Classic branch protection: the API, merge refusals and bypass, mergeable_state, refused
pushes (real git), refused REST ref writes, reviews, seeding and reset."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mockyard.ghes import GhesEmulator
from mockyard.ghes.cli import BackgroundGhes, build_local_app
from mockyard.ghes.client import GhesAdmin
from mockyard.ghes.identity import Identity
from mockyard.ghes.protection import MESSAGES, text
from mockyard.runtime.app import ControlRuntime
from parity.openapi import validate, validate_error

from .conftest import ADMIN_TOKEN, BOB_TOKEN, CONFIG, Server, git
from .test_checks import token_for
from .test_pulls import branch_with_commits, head

R = "/api/v3/repos/acme/app"
P = f"{R}/branches/main/protection"

FULL = {
    "required_status_checks": {"strict": True, "contexts": ["ci"]},
    "enforce_admins": False,
    "required_pull_request_reviews": {"required_approving_review_count": 1,
                                      "dismiss_stale_reviews": True,
                                      "dismissal_restrictions": {"users": ["admin"]},
                                      "bypass_pull_request_allowances": {"users": ["alice"],
                                                                         "apps": ["ci-bot"]}},
    "restrictions": {"users": ["alice"], "teams": [], "apps": ["ci-bot"]},
    "required_linear_history": True,
    "allow_force_pushes": None,
    "required_conversation_resolution": True,
}


def protect(ghes: Server, branch: str = "main", **body: Any) -> None:
    """PUT the protection of ``branch`` as the org owner (admin)."""
    payload = {"required_status_checks": None, "enforce_admins": None,
               "required_pull_request_reviews": None, "restrictions": None, **body}
    with ghes.http(token=ADMIN_TOKEN) as http:
        r = http.put(f"{R}/branches/{branch}/protection", json=payload)
        validate(r, "repos/update-branch-protection")
        assert r.status_code == 200, r.text


def open_pr(ghes: Server, tmp_path: Path, branch: str = "feature",
            files: dict[str, str] | None = None) -> tuple[int, str]:
    work = branch_with_commits(ghes, tmp_path, branch, files or {f"{branch}.txt": "x\n"})
    with ghes.http() as http:
        pr = http.post(f"{R}/pulls", json={"title": "Change", "head": branch, "base": "main"})
        assert pr.status_code == 201, pr.text
    return pr.json()["number"], head(work)


def merge(ghes: Server, number: int, token: str | None = None, **body: Any) -> httpx.Response:
    with ghes.http(**({"token": token} if token else {})) as http:
        return http.put(f"{R}/pulls/{number}/merge", json=body)


def refused(resp: httpx.Response, message: str) -> None:
    validate(resp, "pulls/merge")
    assert resp.status_code == 405 and resp.json()["message"] == message, resp.text


def state(ghes: Server, number: int) -> str:
    with ghes.http() as http:
        http.get(f"{R}/pulls/{number}")  # mergeability is computed on read
        return http.get(f"{R}/pulls/{number}").json()["mergeable_state"]


def run(bot: httpx.Client, sha: str, name: str = "ci", **body: Any) -> dict[str, Any]:
    r = bot.post(f"{R}/check-runs", json={"name": name, "head_sha": sha, **body})
    assert r.status_code == 201, r.text
    return r.json()


# --------------------------------------------------------------------------- the API


def test_protection_api_round_trip(ghes: Server, tmp_path: Path) -> None:
    with ghes.http(token=ADMIN_TOKEN) as http:
        r = http.get(P)
        validate(r, "repos/get-branch-protection")
        assert r.status_code == 404 and r.json()["message"] == "Branch not protected"
        put = http.put(P, json=FULL)
        body = validate(put, "repos/update-branch-protection")
        assert body["required_status_checks"]["checks"] == [{"context": "ci", "app_id": None}]
        assert body["restrictions"]["users"][0]["login"] == "alice"
        assert body["restrictions"]["apps"][0]["slug"] == "ci-bot"
        assert body["required_linear_history"] == {"enabled": True}
        assert body["allow_force_pushes"] == {"enabled": False}
        got = validate(http.get(P), "repos/get-branch-protection")
        assert got["required_pull_request_reviews"]["dismiss_stale_reviews"] is True
        assert got["required_conversation_resolution"] == {"enabled": True}
        assert got["enforce_admins"]["enabled"] is False
        branch = validate(http.get(f"{R}/branches/main"), "repos/get-branch")
        assert branch["protected"] is True
        assert branch["protection"] == {"enabled": True, "required_status_checks": {
            "enforcement_level": "non_admins", "contexts": ["ci"],
            "checks": [{"context": "ci", "app_id": None}]}}
        names = [b["name"] for b in validate(http.get(f"{R}/branches?protected=true"),
                                             "repos/list-branches")]
        assert names == ["main"]
        unprotected = validate(http.get(f"{R}/branches?protected=false"), "repos/list-branches")
        assert [b["protected"] for b in unprotected] == [False] and unprotected[0]["name"] == (
            "develop")
        # status checks
        checks = validate(http.get(f"{P}/required_status_checks"),
                          "repos/get-status-checks-protection")
        assert checks["strict"] is True and checks["contexts_url"].endswith("/contexts")
        patched = http.patch(f"{P}/required_status_checks",
                             json={"strict": False, "checks": [{"context": "ci", "app_id": 101}]})
        assert validate(patched, "repos/update-status-check-protection")["checks"] == [
            {"context": "ci", "app_id": 101}]
        assert validate(http.get(f"{P}/required_status_checks/contexts"),
                        "repos/get-all-status-check-contexts") == ["ci"]
        added = http.post(f"{P}/required_status_checks/contexts", json=["lint"])
        assert validate(added, "repos/add-status-check-contexts") == ["ci", "lint"]
        put_ctx = http.put(f"{P}/required_status_checks/contexts", json={"contexts": ["a", "b"]})
        assert validate(put_ctx, "repos/set-status-check-contexts") == ["a", "b"]
        removed = http.request("DELETE", f"{P}/required_status_checks/contexts", json=["a"])
        assert validate(removed, "repos/remove-status-check-contexts") == ["b"]
        gone = http.delete(f"{P}/required_status_checks")
        validate(gone, "repos/remove-status-check-protection")
        off = http.get(f"{P}/required_status_checks")
        validate(off, "repos/get-status-checks-protection")
        assert off.status_code == 404 and off.json()["message"] == text("checks_off")
        # reviews
        reviews = http.get(f"{P}/required_pull_request_reviews")
        got_reviews = validate(reviews, "repos/get-pull-request-review-protection")
        assert got_reviews["dismissal_restrictions"]["users"][0]["login"] == "admin"
        upd = http.patch(f"{P}/required_pull_request_reviews",
                         json={"required_approving_review_count": 2})
        assert validate(upd, "repos/update-pull-request-review-protection")[
            "required_approving_review_count"] == 2
        bad = http.patch(f"{P}/required_pull_request_reviews",
                         json={"required_approving_review_count": 9})
        validate(bad, "repos/update-pull-request-review-protection")
        assert bad.status_code == 422
        validate(http.delete(f"{P}/required_pull_request_reviews"),
                 "repos/delete-pull-request-review-protection")
        # enforce admins, signatures
        on = http.post(f"{P}/enforce_admins")
        assert validate(on, "repos/set-admin-branch-protection")["enabled"] is True
        assert validate(http.get(f"{P}/enforce_admins"),
                        "repos/get-admin-branch-protection")["enabled"] is True
        assert http.get(f"{R}/branches/main").json()["protection"]["required_status_checks"][
            "enforcement_level"] == "off"
        validate(http.delete(f"{P}/enforce_admins"), "repos/delete-admin-branch-protection")
        sig = http.post(f"{P}/required_signatures")
        assert validate(sig, "repos/create-commit-signature-protection")["enabled"] is True
        assert validate(http.get(f"{P}/required_signatures"),
                        "repos/get-commit-signature-protection")["enabled"] is True
        validate(http.delete(f"{P}/required_signatures"),
                 "repos/delete-commit-signature-protection")
        # restrictions
        assert validate(http.get(f"{P}/restrictions"), "repos/get-access-restrictions")[
            "apps_url"].endswith("/restrictions/apps")
        users = http.get(f"{P}/restrictions/users")
        assert [u["login"] for u in validate(users,
                                              "repos/get-users-with-access-to-protected-branch")
                ] == ["alice"]
        add_u = http.post(f"{P}/restrictions/users", json={"users": ["bob"]})
        assert [u["login"] for u in validate(add_u, "repos/add-user-access-restrictions")] == [
            "alice", "bob"]
        set_u = http.put(f"{P}/restrictions/users", json={"users": ["bob"]})
        assert len(validate(set_u, "repos/set-user-access-restrictions")) == 1
        rm_u = http.request("DELETE", f"{P}/restrictions/users", json={"users": ["bob"]})
        assert validate(rm_u, "repos/remove-user-access-restrictions") == []
        apps = http.get(f"{P}/restrictions/apps")
        assert [a["slug"] for a in validate(apps,
                                            "repos/get-apps-with-access-to-protected-branch")
                ] == ["ci-bot"]
        add_a = http.post(f"{P}/restrictions/apps", json={"apps": ["deployer"]})
        assert len(validate(add_a, "repos/add-app-access-restrictions")) == 2
        set_a = http.put(f"{P}/restrictions/apps", json={"apps": ["deployer"]})
        assert [a["slug"] for a in validate(set_a, "repos/set-app-access-restrictions")] == [
            "deployer"]
        rm_a = http.request("DELETE", f"{P}/restrictions/apps", json={"apps": ["deployer"]})
        assert validate(rm_a, "repos/remove-app-access-restrictions") == []
        validate(http.delete(f"{P}/restrictions"), "repos/delete-access-restrictions")
        assert http.get(f"{P}/restrictions").status_code == 404
        validate(http.delete(P), "repos/delete-branch-protection")
        assert http.get(f"{R}/branches/main").json()["protected"] is False
    entity = ghes.entity("ghes/repos/acme/app")
    assert entity is not None and "protection" not in entity
    kinds = [e.kind for e in ghes.events() if e.kind.startswith("ghes.branch_protection")]
    assert kinds[0] == "ghes.branch_protection.updated" and kinds[-1].endswith(".deleted")


def test_protection_api_refusals(ghes: Server) -> None:
    with ghes.http() as alice:  # a member with write access, not an admin
        r = alice.put(P, json=FULL)
        validate(r, "repos/update-branch-protection")
        assert r.status_code == 403 and r.json()["message"] == text("admin_required")
        assert alice.get(P).status_code == 403
    with token_for(ghes, 101, 201) as bot:  # no administration permission
        r = bot.get(P)
        validate_error(r, "repos/get-branch-protection")
        assert r.json()["message"] == "Resource not accessible by integration"
    with ghes.http(token=ADMIN_TOKEN) as http:
        missing = http.put(f"{R}/branches/nope/protection", json=FULL)
        validate(missing, "repos/update-branch-protection")
        assert missing.status_code == 404 and missing.json()["message"] == "Branch not found"
        partial = http.put(P, json={"enforce_admins": True})
        validate(partial, "repos/update-branch-protection")
        assert partial.status_code == 422 and "required_status_checks" in partial.json()[
            "message"]
        teams = http.put(P, json={**FULL, "restrictions": {"users": [], "teams": ["core"]}})
        validate(teams, "repos/update-branch-protection")
        assert teams.status_code == 422 and "Teams are not emulated" in teams.json()["errors"][0]
        unknown = http.put(P, json={**FULL, "restrictions": {"users": ["zed"], "teams": []}})
        assert unknown.status_code == 422
    with ghes.http() as alice:  # owner of alice/notes: admin of her own repository
        notes = "/api/v3/repos/alice/notes/branches/trunk/protection"
        r = alice.put(notes, json={**FULL, "required_pull_request_reviews": None})
        validate(r, "repos/update-branch-protection")
        assert r.status_code == 422 and r.json()["errors"] == [text("user_restrictions")]
        ok = alice.put(notes, json={**FULL, "restrictions": None,
                                    "required_pull_request_reviews": None})
        assert ok.status_code == 200, ok.text


def test_rulesets_answer_501_naming_classic_protection(ghes: Server) -> None:
    with ghes.http() as http:
        for path in (f"{R}/rulesets", f"{R}/rules/branches/main", "/api/v3/orgs/acme/rulesets"):
            r = http.get(path)
            assert r.status_code == 501
            assert "Rulesets are not emulated; classic branch protection is" in r.json()[
                "message"]


# ---------------------------------------------------------------------- merge refusals


def test_required_check_run_blocks_then_allows_the_merge(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci"]})
    number, sha = open_pr(ghes, tmp_path)
    assert state(ghes, number) == "blocked"
    refused(merge(ghes, number), 'Required status check "ci" is expected.')
    with token_for(ghes, 101, 201) as bot:
        rid = run(bot, sha, status="in_progress")["id"]
        refused(merge(ghes, number), 'Required status check "ci" is in progress.')
        bot.patch(f"{R}/check-runs/{rid}", json={"conclusion": "failure"})
        refused(merge(ghes, number), 'Required status check "ci" is failing.')
        assert state(ghes, number) == "blocked"
        run(bot, sha, conclusion="success")  # a re-run: the latest run per app and name wins
        run(bot, sha, name="lint", conclusion="failure")  # not required: unstable
    assert state(ghes, number) == "unstable"
    ok = merge(ghes, number, sha=sha)
    assert validate(ok, "pulls/merge")["merged"] is True


def test_statuses_satisfy_contexts_and_both_kinds_must_pass(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci", "build"]})
    number, sha = open_pr(ghes, tmp_path)
    refused(merge(ghes, number), "2 of 2 required status checks are expected.")
    with ghes.http() as http:
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "build"})
        http.post(f"{R}/statuses/{sha}", json={"state": "pending", "context": "CI"})
        refused(merge(ghes, number), 'Required status check "ci" is in progress.')
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "ci"})
        with token_for(ghes, 101, 201) as bot:
            run(bot, sha, conclusion="timed_out")  # a check run and a status named ci
        refused(merge(ghes, number), 'Required status check "ci" is failing.')
        with token_for(ghes, 101, 201) as bot:
            run(bot, sha, conclusion="neutral")  # neutral and skipped count as passing
    assert merge(ghes, number).status_code == 200


def test_app_binding_of_a_required_check(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_status_checks={"strict": False, "contexts": [],
                                          "checks": [{"context": "ci", "app_id": 101}]})
    number, sha = open_pr(ghes, tmp_path)
    with ghes.http() as http:
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "ci"})
    with token_for(ghes, 103, 203) as other:
        run(other, sha, conclusion="success")
    refused(merge(ghes, number),
            'Required status check "ci" was not set by the expected GitHub App.')
    with token_for(ghes, 101, 201) as bot:
        run(bot, sha, conclusion="success")
    assert merge(ghes, number).status_code == 200


def test_strict_requires_an_up_to_date_head(ghes: Server, tmp_path: Path,
                                            admin: GhesAdmin) -> None:
    protect(ghes, required_status_checks={"strict": True, "contexts": ["ci"]})
    number, sha = open_pr(ghes, tmp_path)
    with token_for(ghes, 101, 201) as bot:
        run(bot, sha, conclusion="success")
    assert state(ghes, number) == "clean"
    admin.commit_files("acme", "app", {"other.txt": "o\n"}, branch="main", message="moves main")
    assert state(ghes, number) == "behind"
    refused(merge(ghes, number), text("behind"))


def test_admins_bypass_unless_enforce_admins(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci"]},
            enforce_admins=False)
    number, _ = open_pr(ghes, tmp_path)
    refused(merge(ghes, number, BOB_TOKEN), 'Required status check "ci" is expected.')
    assert merge(ghes, number, ADMIN_TOKEN).status_code == 200
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci"]},
            enforce_admins=True)
    second, _ = open_pr(ghes, tmp_path, "second")
    refused(merge(ghes, second, ADMIN_TOKEN), 'Required status check "ci" is expected.')


def test_admin_mapping(ghes: Server) -> None:
    svc = ghes.emulator.service
    app = svc.store.get("acme", "app")
    notes = svc.store.get("alice", "notes")
    assert app is not None and notes is not None
    p = svc.protection
    assert p.is_admin(app, Identity("user", login="admin"))  # org owner (admins)
    assert not p.is_admin(app, Identity("user", login="alice"))  # member with write access
    assert p.is_admin(notes, Identity("user", login="alice"))  # owner of a user repository
    assert not p.is_admin(notes, Identity("user", login="bob", site_admin=True))
    inst = Identity("installation", login="ci-bot[bot]", app_id=101, installation_id=201,
                    permissions=(("administration", "write"),))
    assert p.is_admin(app, inst)
    assert not p.is_admin(app, Identity("installation", login="ci-bot[bot]", app_id=101,
                                        installation_id=201,
                                        permissions=(("contents", "write"),)))


def test_linear_history_restrictions_and_lock(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_linear_history=True,
            restrictions={"users": ["alice"], "teams": [], "apps": []})
    number, _ = open_pr(ghes, tmp_path)
    refused(merge(ghes, number, merge_method="merge"), text("linear_merge"))
    refused(merge(ghes, number, BOB_TOKEN, merge_method="squash"), text("restricted"))
    assert merge(ghes, number, merge_method="squash").status_code == 200
    protect(ghes, lock_branch=True)
    second, _ = open_pr(ghes, tmp_path, "second")
    refused(merge(ghes, second), text("lock"))
    assert state(ghes, second) == "blocked"


# ---------------------------------------------------------------------------- reviews


def test_required_reviews(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_pull_request_reviews={"required_approving_review_count": 1,
                                                 "dismiss_stale_reviews": True})
    number, sha = open_pr(ghes, tmp_path)  # opened by alice
    assert state(ghes, number) == "blocked"
    refused(merge(ghes, number, BOB_TOKEN), text("reviews_one"))
    reviews = f"{R}/pulls/{number}/reviews"
    with ghes.http() as alice:
        own = alice.post(reviews, json={"event": "APPROVE"})
        validate(own, "pulls/create-review")
        assert own.status_code == 422 and own.json()["errors"] == [text("own_approve")]
    with ghes.http(token=BOB_TOKEN) as bob:
        pending = bob.post(reviews, json={"body": "looking"})
        rv = validate(pending, "pulls/create-review")
        assert rv["state"] == "PENDING" and "submitted_at" not in rv
        with ghes.http() as alice:
            assert validate(alice.get(reviews), "pulls/list-reviews") == []  # not hers
        upd = bob.put(f"{reviews}/{rv['id']}", json={"body": "LGTM"})
        assert validate(upd, "pulls/update-review")["body"] == "LGTM"
        sub = bob.post(f"{reviews}/{rv['id']}/events", json={"event": "APPROVE"})
        approved = validate(sub, "pulls/submit-review")
        assert approved["state"] == "APPROVED" and approved["commit_id"] == sha
        assert validate(bob.get(f"{reviews}/{rv['id']}"), "pulls/get-review")["id"] == rv["id"]
        again = bob.post(f"{reviews}/{rv['id']}/events", json={"event": "APPROVE"})
        validate(again, "pulls/submit-review")
        assert again.status_code == 422
        draft = validate(bob.post(reviews, json={}), "pulls/create-review")
        deleted = bob.delete(f"{reviews}/{draft['id']}")
        assert validate(deleted, "pulls/delete-pending-review")["id"] == draft["id"]
    assert state(ghes, number) == "clean"
    with ghes.http(token=ADMIN_TOKEN) as owner:
        changes = owner.post(reviews, json={"event": "REQUEST_CHANGES", "body": "no"})
        blocking = validate(changes, "pulls/create-review")
    refused(merge(ghes, number, BOB_TOKEN), text("changes_requested"))
    with ghes.http() as alice:
        dismissed = alice.put(f"{reviews}/{blocking['id']}/dismissals", json={"message": "ok"})
        assert validate(dismissed, "pulls/dismiss-review")["state"] == "DISMISSED"
        twice = alice.put(f"{reviews}/{blocking['id']}/dismissals", json={"message": "ok"})
        validate(twice, "pulls/dismiss-review")
        assert twice.status_code == 422
    # dismiss_stale_reviews: a push to the head dismisses bob's approval
    branch_with_commits(ghes, tmp_path, "feature", {"more.txt": "m\n"})
    with ghes.http() as alice:
        states = [x["state"] for x in alice.get(reviews).json()]
    assert states == ["DISMISSED", "DISMISSED"]
    refused(merge(ghes, number, BOB_TOKEN), text("reviews_one"))
    protect(ghes, required_pull_request_reviews={"required_approving_review_count": 2})
    refused(merge(ghes, number, BOB_TOKEN), MESSAGES["reviews_many"][0].format(count=2))
    pr_file = ghes.entity(f"ghes/repos/acme/app/pulls/{number}")
    assert pr_file is not None and [x["state"] for x in pr_file["reviews"]] == [
        "DISMISSED", "DISMISSED"]
    assert "reviewed" in [e["event"] for e in pr_file["timeline"]]


def test_review_bypass_allowance(ghes: Server, tmp_path: Path) -> None:
    protect(ghes, required_pull_request_reviews={
        "required_approving_review_count": 1,
        "bypass_pull_request_allowances": {"users": ["bob"], "teams": []}})
    number, _ = open_pr(ghes, tmp_path)
    refused(merge(ghes, number), text("reviews_one"))
    assert merge(ghes, number, BOB_TOKEN).status_code == 200


# -------------------------------------------------------------------- pushes and REST


def push(work: Path, *refspecs: str, force: bool = False) -> tuple[int, str]:
    args = ["push", "--porcelain", "origin", *refspecs] + (["--force"] if force else [])
    proc = git(*args, cwd=work, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def test_git_push_rejections(ghes: Server, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    protect(ghes, required_pull_request_reviews={"required_approving_review_count": 0})
    (work / "direct.txt").write_text("d\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "direct", cwd=work)
    git("branch", "side", cwd=work)
    code, out = push(work, "HEAD:main", "side")
    assert code != 0
    assert "remote: error: GH006: Protected branch update failed for refs/heads/main." in out
    assert "remote: error: Changes must be made through a pull request." in out
    assert "refs/heads/main\t[remote rejected] (hook declined)" in out
    assert "refs/heads/side\t[new branch]" in out  # the other ref of the push went through
    # the org owner bypasses (enforce_admins off)
    owner = tmp_path / "o"
    git("clone", "-q", ghes.remote(user="admin", password=ADMIN_TOKEN), str(owner))
    git("fetch", "-q", "origin", "side", cwd=owner)
    assert push(owner, "FETCH_HEAD:main")[0] == 0
    # force pushes and deletion (no other rule)
    protect(ghes)
    git("fetch", "-q", "origin", cwd=work)
    git("reset", "-q", "--hard", "origin/main~1", cwd=work)
    code, out = push(work, "HEAD:main", force=True)
    assert code != 0 and "remote: error: Cannot force-push to this protected branch" in out
    protect(ghes, "develop")  # git itself refuses to delete the default branch
    code, out = push(work, ":develop")
    assert code != 0 and "remote: error: Cannot delete this protected branch" in out
    protect(ghes, "develop", allow_deletions=True)
    assert push(work, ":develop")[0] == 0
    protect(ghes, allow_force_pushes=True)
    assert push(work, "HEAD:main", force=True)[0] == 0


def test_git_push_needs_green_required_checks(ghes: Server, tmp_path: Path) -> None:
    work = branch_with_commits(ghes, tmp_path, "candidate", {"c.txt": "c\n"})
    sha = head(work)
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci"]},
            required_linear_history=True)
    code, out = push(work, "HEAD:main")
    assert code != 0 and 'remote: error: Required status check "ci" is expected.' in out
    with ghes.http() as http:
        http.post(f"{R}/statuses/{sha}", json={"state": "failure", "context": "ci"})
        assert 'Required status check "ci" is failing.' in push(work, "HEAD:main")[1]
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "ci"})
    assert push(work, "HEAD:main")[0] == 0  # the same commit, now green, fast-forwards main
    git("checkout", "-q", "-b", "m2", "HEAD~1", cwd=work)
    (work / "z.txt").write_text("z\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "z", cwd=work)
    git("merge", "-q", "--no-ff", "-m", "merge", "candidate", cwd=work)
    with ghes.http() as http:
        http.post(f"{R}/statuses/{head(work)}", json={"state": "success", "context": "ci"})
    git("push", "-q", "origin", "HEAD:refs/heads/m2", cwd=work)
    with ghes.http() as http:
        http.post(f"{R}/statuses/{head(work)}", json={"state": "success", "context": "ci"})
    code, out = push(work, "HEAD:main")
    assert code != 0 and text("linear_push") in out


def test_rest_ref_writes_to_a_protected_branch(ghes: Server, tmp_path: Path,
                                              admin: GhesAdmin) -> None:
    number, sha = open_pr(ghes, tmp_path)
    protect(ghes, required_pull_request_reviews={"required_approving_review_count": 0})
    reason = text("rest_prefix", ref="refs/heads/main", reason=text("pr_required"))
    with ghes.http() as http:
        r = http.patch(f"{R}/git/refs/heads/main", json={"sha": sha})
        validate(r, "git/update-ref")
        assert r.status_code == 422 and r.json()["message"] == reason
        d = http.delete(f"{R}/git/refs/heads/main")
        validate(d, "git/delete-ref")
        assert d.status_code == 422 and text("delete") in d.json()["message"]
        c = http.put(f"{R}/contents/new.txt", json={"message": "m", "content": "eA=="})
        validate(c, "repos/create-or-update-file-contents")
        assert c.status_code == 409 and c.json()["message"] == reason
        other = http.put(f"{R}/contents/new.txt", json={"message": "m", "content": "eA==",
                                                        "branch": "develop"})
        assert other.status_code == 201  # unprotected branches are unaffected
    # the emulator's own merge is not a push: the merge endpoint still works
    assert merge(ghes, number).status_code == 200
    admin.commit_files("acme", "app", {"x.txt": "x\n"}, branch="main")  # the owner bypasses


def test_update_branch_behind_then_merge_and_protected_head(ghes: Server, tmp_path: Path,
                                                            admin: GhesAdmin) -> None:
    """strict: behind -> update-branch (a push to the head) -> checks again -> merge; and an
    update-branch into a protected head branch is refused like any push (also when delayed)."""
    protect(ghes, required_status_checks={"strict": True, "contexts": ["ci"]})
    number, sha = open_pr(ghes, tmp_path)
    with ghes.http() as http:
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "ci"})
    admin.commit_files("acme", "app", {"other.txt": "o\n"}, branch="main")
    assert state(ghes, number) == "behind"
    with ghes.http() as http:
        r = http.put(f"{R}/pulls/{number}/update-branch", json={"expected_head_sha": sha})
        assert r.status_code == 202, r.text
        new = http.get(f"{R}/pulls/{number}").json()["head"]["sha"]
        assert new != sha and state(ghes, number) == "blocked"  # ci is not on the new head
        http.post(f"{R}/statuses/{new}", json={"state": "success", "context": "ci"})
    assert state(ghes, number) == "clean"
    assert merge(ghes, number, sha=new).status_code == 200
    # a protected head branch: update-branch is a push to it
    admin.commit_files("acme", "app", {"dev.txt": "d\n"}, branch="develop")
    protect(ghes, "develop", required_pull_request_reviews={"required_approving_review_count": 0})
    with ghes.http() as http:
        pr = http.post(f"{R}/pulls", json={"title": "D", "head": "develop", "base": "main"})
        n2 = pr.json()["number"]
        r = http.put(f"{R}/pulls/{n2}/update-branch", json={})
        assert r.status_code == 422 and r.json()["message"] == text(
            "rest_prefix", ref="refs/heads/develop", reason=text("pr_required"))
        cfg = ghes.emulator.service.config.pulls
        cfg.update_branch_delay = 0.2
        try:
            assert http.put(f"{R}/pulls/{n2}/update-branch", json={}).status_code == 202
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                pr_file = ghes.entity(f"ghes/repos/acme/app/pulls/{n2}") or {}
                failed = [e for e in pr_file.get("timeline", [])
                          if e["event"] == "branch_update_failed"]
                if failed:
                    break
                time.sleep(0.1)
        finally:
            cfg.update_branch_delay = 0.0
    assert failed and text("pr_required") in failed[0]["reason"]


def test_fault_layer_on_protection_endpoints(ghes: Server, admin: GhesAdmin) -> None:
    protect(ghes, required_status_checks={"strict": False, "contexts": ["ci"]})
    admin.fault(status=502, path=f"{P}", times=1)
    with ghes.http(token=ADMIN_TOKEN) as http:
        assert http.get(P).status_code == 502
        assert http.get(P).status_code == 200
    admin.clear_faults()


# --------------------------------------------------------------------- seeds, reset


def test_seeded_protection_reset_and_state(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)
    raw = yaml.safe_load((config / "ghes.yaml").read_text())
    app = next(r for r in raw["repositories"] if r["name"] == "app")
    app["protection"] = {"main": {"required_status_checks": {"contexts": ["ci"]},
                                  "required_pull_request_reviews": {
                                      "required_approving_review_count": 2}}}
    app["admins"] = ["bob"]
    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=tmp_path / "data", sink=runtime.sink("ghes"),
                            config_dir=config)
    with BackgroundGhes(build_local_app(runtime, emulator)) as srv:
        auth = {"Authorization": f"token {BOB_TOKEN}"}
        with httpx.Client(base_url=srv.url, headers=auth, timeout=30) as http:
            got = http.get(P).json()  # bob is a repository admin by config
            assert got["required_status_checks"]["contexts"] == ["ci"]
            assert got["required_pull_request_reviews"]["required_approving_review_count"] == 2
            assert http.delete(P).status_code == 204
            assert http.get(P).status_code == 404
            with GhesAdmin(srv.url, token=ADMIN_TOKEN) as admin:
                admin.reset()
            assert http.get(P).status_code == 200
        rec = runtime.store.get("ghes/repos/acme/app")
        assert rec is not None and rec.state["protection"]["main"][
            "required_status_checks"] == {"contexts": ["ci"]}


def test_protect_branch_helper_and_facade(ghes: Server, tmp_path: Path) -> None:
    from mockyard.testing.facades import GitHub

    gh = GitHub(ghes.url, GhesAdmin(ghes.url, token=ADMIN_TOKEN))
    gh.protect_branch("acme/app", required_checks=["ci"], required_reviews=1, strict=True)
    with ghes.http(token=ADMIN_TOKEN) as http:
        got = http.get(P).json()
    assert got["required_status_checks"]["strict"] is True
    number, _ = open_pr(ghes, tmp_path)
    refused(merge(ghes, number, BOB_TOKEN), text("reviews_one"))
    approved = gh.review_pr("acme/app", number, token=BOB_TOKEN)
    assert approved["state"] == "APPROVED"
    refused(merge(ghes, number, BOB_TOKEN), 'Required status check "ci" is expected.')
    gh.unprotect_branch("acme/app")
    assert merge(ghes, number, BOB_TOKEN).status_code == 200
    asyncio.run(asyncio.sleep(0))
