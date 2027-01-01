"""Checks API and commit statuses: lifecycle, suites, permissions, webhooks, PR integration."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml

from mockyard_emulators.core import project
from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate, validate_error

from .conftest import ADMIN_TOKEN, ALICE_TOKEN, Receiver, Server, git
from .test_pulls import branch_with_commits
from .test_webhooks import check

R = "/api/v3/repos/acme/app"


def token_for(server: Server, app_id: int, installation_id: int) -> httpx.Client:
    with GhesAdmin(server.url) as admin:
        token = admin.installation_token(app_id, installation_id)
    return httpx.Client(base_url=server.url,
                        headers={"Authorization": f"token {token}",
                                 "Accept": "application/vnd.github+json"}, timeout=30)


def main_sha(server: Server) -> str:
    return server.emulator.service.seeded_shas["acme/app"]["refs/heads/main"]


def annotations(n: int, start: int = 1) -> list[dict]:
    return [{"path": "README.md", "start_line": i, "end_line": i, "annotation_level": "warning",
             "message": f"note {i}"} for i in range(start, start + n)]


def test_check_run_lifecycle(hooked: Server, receiver: Receiver) -> None:
    sha = main_sha(hooked)
    with token_for(hooked, 101, 201) as bot:
        r = bot.post(f"{R}/check-runs", json={"name": "lint", "head_sha": sha,
                                              "external_id": "job-1"})
        run = validate(r, "checks/create")
        assert r.status_code == 201 and run["status"] == "queued"
        assert run["conclusion"] is None and run["app"]["slug"] == "ci-bot"
        assert run["details_url"].endswith("/apps/ci-bot") and run["started_at"]
        rid = run["id"]
        upd = bot.patch(f"{R}/check-runs/{rid}", json={
            "status": "in_progress",
            "output": {"title": "Linting", "summary": "half way", "annotations": annotations(50),
                       "images": [{"alt": "chart", "image_url": "http://x/c.png"}]},
            "actions": [{"label": "Fix", "description": "Fix the lint", "identifier": "fix"}],
        })
        assert validate(upd, "checks/update")["status"] == "in_progress"
        more = bot.patch(f"{R}/check-runs/{rid}", json={
            "output": {"summary": "nearly", "annotations": annotations(2, 51)}})
        assert validate(more, "checks/update")["output"]["annotations_count"] == 52
        page = bot.get(f"{R}/check-runs/{rid}/annotations?per_page=50&page=2")
        listed = validate(page, "checks/list-annotations")
        assert [a["message"] for a in listed] == ["note 51", "note 52"]
        assert listed[0]["blob_href"].endswith(f"/blob/{sha}/README.md")
        for body, field in [
            ({"output": {"summary": "x", "annotations": annotations(51)}}, "output.annotations"),
            ({"status": "completed"}, "conclusion"),
            ({"status": "waiting"}, "status"),
            ({"actions": [{"label": "a", "description": "d", "identifier": str(i)}
                          for i in range(4)]}, "actions"),
        ]:
            bad = bot.patch(f"{R}/check-runs/{rid}", json=body)
            assert bad.status_code == 422, body
            assert validate_error(bad, "checks/update")["errors"][0]["field"] == field
        done = bot.patch(f"{R}/check-runs/{rid}", json={
            "conclusion": "success", "output": {"title": "Lint", "summary": "all good",
                                                "text": "details"}})
        final = validate(done, "checks/update")
        assert final["status"] == "completed" and final["conclusion"] == "success"
        assert final["completed_at"] and final["output"]["title"] == "Lint"
        got = validate(bot.get(f"{R}/check-runs/{rid}"), "checks/get")
        assert got["external_id"] == "job-1" and got["check_suite"]["id"]
        suite_id = got["check_suite"]["id"]
        suite = validate(bot.get(f"{R}/check-suites/{suite_id}"), "checks/get-suite")
        assert suite["status"] == "completed" and suite["conclusion"] == "success"
        assert suite["latest_check_runs_count"] == 1 and suite["head_branch"] == "main"
        second = bot.post(f"{R}/check-runs", json={"name": "lint", "head_sha": sha,
                                                   "conclusion": "failure",
                                                   "output": {"title": "t", "summary": "s"}})
        assert validate(second, "checks/create")["status"] == "completed"
        test = bot.post(f"{R}/check-runs", json={"name": "test", "head_sha": "main"})
        assert test.status_code == 422  # head_sha must be a sha
        bot.post(f"{R}/check-runs", json={"name": "test", "head_sha": sha,
                                          "status": "in_progress"})
    with hooked.http() as http:  # reads need read access only (a user token here)
        latest = validate(http.get(f"{R}/commits/main/check-runs"), "checks/list-for-ref")
        assert sorted(x["name"] for x in latest["check_runs"]) == ["lint", "test"]
        assert latest["total_count"] == 2
        everything = http.get(f"{R}/commits/{sha}/check-runs?filter=all").json()
        assert everything["total_count"] == 3
        only = http.get(f"{R}/commits/{sha}/check-runs?filter=all&check_name=lint"
                        "&status=completed&app_id=101").json()
        assert [x["conclusion"] for x in only["check_runs"]] == ["failure", "success"]
        suites = validate(http.get(f"{R}/commits/heads/main/check-suites?app_id=101"),
                          "checks/list-suites-for-ref")
        assert [s["id"] for s in suites["check_suites"]] == [suite_id]
        in_suite = validate(http.get(f"{R}/check-suites/{suite_id}/check-runs?filter=all"),
                            "checks/list-for-suite")
        assert in_suite["total_count"] == 3
        suite = http.get(f"{R}/check-suites/{suite_id}").json()
        assert suite["status"] == "in_progress"  # 'test' is still running
    hooks = receiver.wait("check_run", path="/ok/ci", count=5)
    assert [h.action for h in hooks] == ["created", "completed", "created", "completed",
                                         "created"]
    for h in hooks:
        check(h, f"check-run-{h.action}")
    assert hooks[1].payload["check_run"]["conclusion"] == "success"
    completed = receiver.wait("check_suite", "completed", path="/ok/ci")[0]
    assert check(completed, "check-suite-completed")["check_suite"]["conclusion"] == "success"
    run_state = hooked.entity(f"ghes/repos/acme/app/check-runs/{rid}")
    assert run_state is not None and run_state["conclusion"] == "success"
    assert len(run_state["annotations"]) == 52
    assert hooked.entity(f"ghes/repos/acme/app/check-suites/{suite_id}") is not None


def test_suites_on_push_create_suite_and_preferences(hooked: Server, receiver: Receiver,
                                                     tmp_path: Path) -> None:
    work = branch_with_commits(hooked, tmp_path, "suite-1", {"a.txt": "a\n"})
    sha = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    ci = receiver.wait("check_suite", "requested", path="/ok/ci")[0]
    p = check(ci, "check-suite-requested")
    assert (p["check_suite"]["head_sha"], p["check_suite"]["head_branch"]) == (sha, "suite-1")
    assert p["check_suite"]["status"] == "queued" and p["installation"]["id"] == 201
    ent = receiver.wait("check_suite", "requested", path="/ok/ent")[0]
    check(ent, "check-suite-requested", signed=False)
    assert not receiver.matching("check_suite", path="/ok/deploy")  # no checks permission
    with hooked.http() as http:
        suites = http.get(f"{R}/commits/{sha}/check-suites").json()
        assert sorted(s["app"]["id"] for s in suites["check_suites"]) == [101, 103]
        prefs = http.patch(f"{R}/check-suites/preferences", json={
            "auto_trigger_checks": [{"app_id": 101, "setting": False}]})
        body = validate(prefs, "checks/set-suites-preferences")
        assert body["preferences"]["auto_trigger_checks"] == [{"app_id": 101, "setting": False}]
        bad = http.patch(f"{R}/check-suites/preferences",
                         json={"auto_trigger_checks": [{"app_id": 999, "setting": True}]})
        assert bad.status_code == 422
    (work / "b.txt").write_text("b\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "b", cwd=work)
    git("push", "-q", "origin", "suite-1", cwd=work)
    new = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    receiver.wait("check_suite", "requested", path="/ok/ent", count=2)
    with hooked.http() as http:
        apps = [s["app"]["id"] for s in http.get(f"{R}/commits/{new}/check-suites").json()[
            "check_suites"]]
        assert apps == [103]  # auto trigger off for ci-bot
    with token_for(hooked, 101, 201) as bot:
        made = bot.post(f"{R}/check-suites", json={"head_sha": new})
        assert validate(made, "checks/create-suite")["head_sha"] == new
        assert made.status_code == 201
        again = bot.post(f"{R}/check-suites", json={"head_sha": new})
        assert again.status_code == 200 and again.json()["id"] == made.json()["id"]
        validate(again, "checks/create-suite")
        rr = bot.post(f"{R}/check-suites/{made.json()['id']}/rerequest")
        assert rr.status_code == 201
        validate(rr, "checks/rerequest-suite")
    rer = receiver.wait("check_suite", "rerequested", path="/ok/ci")[0]
    assert check(rer, "check-suite-rerequested")["check_suite"]["status"] == "queued"


def test_rerequest_and_requested_action(hooked: Server, receiver: Receiver,
                                        admin: GhesAdmin) -> None:
    sha = main_sha(hooked)
    with token_for(hooked, 101, 201) as bot:
        rid = bot.post(f"{R}/check-runs", json={
            "name": "deploy", "head_sha": sha, "status": "in_progress",
            "actions": [{"label": "Retry", "description": "Run it again",
                         "identifier": "retry"}]}).json()["id"]
        early = bot.post(f"{R}/check-runs/{rid}/rerequest")
        assert early.status_code == 422
        validate(early, "checks/rerequest-run")
        bot.patch(f"{R}/check-runs/{rid}", json={"conclusion": "failure"})
        rr = bot.post(f"{R}/check-runs/{rid}/rerequest")
        assert rr.status_code == 201 and validate(rr, "checks/rerequest-run") == {}
        suite_id = bot.get(f"{R}/check-runs/{rid}").json()["check_suite"]["id"]
        suite = bot.get(f"{R}/check-suites/{suite_id}").json()
        assert (suite["status"], suite["conclusion"]) == ("queued", None)
        run = bot.get(f"{R}/check-runs/{rid}").json()
        assert run["conclusion"] == "failure"  # "the check run itself is not updated"
    with token_for(hooked, 103, 203) as other:
        denied = other.post(f"{R}/check-runs/{rid}/rerequest")
        assert denied.status_code == 403
        validate(denied, "checks/rerequest-run")
    rer = receiver.wait("check_run", "rerequested", path="/ok/ci")[0]
    check(rer, "check-run-rerequested")
    admin.request_check_action("acme", "app", rid, "retry", sender="alice")
    act = receiver.wait("check_run", "requested_action", path="/ok/ci")[0]
    p = check(act, "check-run-requested-action")
    assert p["requested_action"] == {"identifier": "retry"} and p["sender"]["login"] == "alice"
    with pytest.raises(Exception, match="no action"):
        admin.request_check_action("acme", "app", rid, "nope")
    assert not receiver.matching("check_run", path="/ok/ent")  # only the owning app


def test_check_permissions(hooked: Server) -> None:
    sha = main_sha(hooked)
    body = {"name": "x", "head_sha": sha}
    with hooked.http() as user:
        r = user.post(f"{R}/check-runs", json=body)
        assert r.status_code == 403
        assert validate_error(r, "checks/create")["message"] == (
            "You must authenticate via a GitHub App.")
    with hooked.http(token=None) as anon:
        r = anon.post(f"{R}/check-runs", json=body)
        assert r.status_code == 401
        assert anon.get(f"{R}/commits/{sha}/check-runs").status_code == 200  # public repo
        assert anon.get("/api/v3/repos/acme/secret/commits/main/check-runs").status_code == 404
    with token_for(hooked, 102, 202) as deployer:  # no checks permission
        r = deployer.post(f"{R}/check-runs", json=body)
        assert r.status_code == 403
        assert r.json()["message"] == "Resource not accessible by integration"
    with token_for(hooked, 101, 201) as bot:
        rid = bot.post(f"{R}/check-runs", json=body).json()["id"]
    with token_for(hooked, 103, 203) as other:
        r = other.patch(f"{R}/check-runs/{rid}", json={"status": "in_progress"})
        assert r.status_code == 403
        assert "can only be modified by the GitHub App that created it" in r.json()["message"]
        own = other.post(f"{R}/check-runs", json={"name": "audit", "head_sha": sha})
        assert own.status_code == 201  # enterprise-owned app with checks: write


def test_commit_statuses(hooked: Server, receiver: Receiver) -> None:
    sha = main_sha(hooked)
    with hooked.http() as http:
        empty = validate(http.get(f"{R}/commits/main/status"),
                         "repos/get-combined-status-for-ref")
        assert empty["state"] == "pending" and empty["total_count"] == 0
        r = http.post(f"{R}/statuses/{sha}", json={"state": "pending", "context": "ci/build",
                                                   "description": "building",
                                                   "target_url": "http://ci/1"})
        st = validate(r, "repos/create-commit-status")
        assert r.status_code == 201 and st["creator"]["login"] == "alice"
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "CI/Build"})
        http.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "ci/test"})
        combined = validate(http.get(f"{R}/commits/main/status"),
                            "repos/get-combined-status-for-ref")
        assert combined["state"] == "success" and combined["total_count"] == 2
        listed = validate(http.get(f"{R}/commits/{sha}/statuses"),
                          "repos/list-commit-statuses-for-ref")
        assert [s["state"] for s in listed] == ["success", "success", "pending"]  # newest first
        http.post(f"{R}/statuses/{sha}", json={"state": "error", "context": "ci/test"})
        assert http.get(f"{R}/commits/{sha}/status").json()["state"] == "failure"
        bad = http.post(f"{R}/statuses/{sha}", json={"state": "great"})
        assert bad.status_code == 422
        validate_error(bad, "repos/create-commit-status")
        assert http.get(f"{R}/commits/nope/status").status_code == 404
    with token_for(hooked, 102, 202) as deployer:
        r = deployer.post(f"{R}/statuses/{sha}", json={"state": "success"})
        assert r.status_code == 403
    with token_for(hooked, 101, 201) as bot:
        r = bot.post(f"{R}/statuses/{sha}", json={"state": "success", "context": "bot"})
        assert validate(r, "repos/create-commit-status")["creator"]["login"] == "ci-bot[bot]"
    hooks = receiver.wait("status", path="/ok/ci", count=5)
    for h in hooks:
        check(h, "status")
    assert hooks[0].payload["branches"][0]["name"] in ("main", "develop")
    assert hooks[0].payload["state"] == "pending" and hooks[0].payload["sha"] == sha
    state = hooked.entity(f"ghes/repos/acme/app/statuses/{sha}")
    assert state is not None and state["state"] == "failure"


def test_pull_request_checks_section(hooked: Server, receiver: Receiver, admin: GhesAdmin,
                                     tmp_path: Path) -> None:
    work = branch_with_commits(hooked, tmp_path, "checked", {"c.txt": "c\n"})
    head = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    n = admin.open_pr("acme", "app", head="checked")["number"]
    with token_for(hooked, 101, 201) as bot:
        rid = bot.post(f"{R}/check-runs", json={
            "name": "release", "head_sha": head, "status": "in_progress",
            "details_url": "http://release/1",
            "output": {"title": "Rolling out", "summary": "target-a"}}).json()["id"]
        run = bot.get(f"{R}/check-runs/{rid}").json()
        assert [p["number"] for p in run["pull_requests"]] == [n]
        bot.patch(f"{R}/check-runs/{rid}", json={
            "conclusion": "failure", "output": {"title": "Failed", "summary": "target-b"}})
    with GhesAdmin(hooked.url, token=ALICE_TOKEN) as alice:
        alice.create_status("acme", "app", head, "success", context="ci/build")
    with hooked.http() as http:
        pr = http.get(f"{R}/pulls/{n}").json()
        assert pr["mergeable"] is True and pr["mergeable_state"] == "unstable"
    with GhesAdmin(hooked.url, token=ADMIN_TOKEN) as a:
        assert a.wait_for_check("acme", "app", head, check_name="release",
                                conclusion="failure")["id"] == rid
        assert a.combined_status("acme", "app", head)["state"] == "success"
        assert a.statuses("acme", "app", head)[0]["context"] == "ci/build"
        assert a.check_run("acme", "app", rid)["name"] == "release"
        assert a.check_runs("acme", "app", head)[0]["id"] == rid
    assert admin.drain_webhooks()
    root = tmp_path / "state"
    project(root, hooked.runtime.journal.read())
    data = yaml.safe_load((root / "ghes" / "repos" / "acme" / "app" / "pulls" /
                           f"{n}.yaml").read_text())
    checks = data["checks"]
    assert checks["head_sha"] == head and checks["combined_status"] == "success"
    assert checks["check_runs"] == [{
        "id": rid, "name": "release", "app": "ci-bot", "status": "completed",
        "conclusion": "failure", "started_at": checks["check_runs"][0]["started_at"],
        "completed_at": checks["check_runs"][0]["completed_at"], "title": "Failed",
        "details_url": "http://release/1"}]
    assert checks["statuses"] == [{"context": "ci/build", "state": "success",
                                   "description": None}]
    done = [e for e in data["timeline"] if e["event"] == "check_completed"]
    assert done == [{"event": "check_completed", "actor": "ci-bot[bot]", "at": done[0]["at"],
                     "name": "release", "app": "ci-bot", "conclusion": "failure",
                     "check_run_id": rid}]
    assert list(data).index("checks") > list(data).index("body")
    assert (root / "ghes" / "repos" / "acme" / "app" / "check-runs" / f"{rid}.yaml").exists()


def test_reset_clears_checks(hooked: Server, admin: GhesAdmin) -> None:
    sha = main_sha(hooked)
    with token_for(hooked, 101, 201) as bot:
        bot.post(f"{R}/check-runs", json={"name": "x", "head_sha": sha})
    admin.create_status("acme", "app", sha, "failure")
    admin.reset()
    assert admin.check_runs("acme", "app", sha) == []
    assert admin.combined_status("acme", "app", sha)["total_count"] == 0
    with hooked.http() as http:
        assert http.get(f"{R}/check-runs/1").status_code == 404
