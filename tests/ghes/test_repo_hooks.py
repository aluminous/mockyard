"""Organization and repository webhooks: CRUD, ping on creation, event selection, delivery
headers and signatures, deliveries API with redelivery, config-declared hooks and reset."""

from __future__ import annotations

import hashlib
import hmac
import shutil
from pathlib import Path

import httpx
import pytest
import yaml

from mockyard.ghes import GhesEmulator
from mockyard.ghes.cli import BackgroundGhes, build_local_app
from mockyard.ghes.client import GhesAdmin
from mockyard.runtime.app import ControlRuntime
from parity.openapi import validate, validate_webhook

from .conftest import ADMIN_TOKEN, CONFIG, Hook, Receiver, Server, git
from .test_checks import main_sha, token_for
from .test_pulls import branch_with_commits

ORG = "/api/v3/orgs/acme/hooks"
REPO = "/api/v3/repos/acme/app/hooks"


def org_id(ghes: Server) -> int:
    acct = ghes.emulator.service.account("acme")
    assert acct is not None
    return acct.id


def repo_id(ghes: Server) -> int:
    repo = ghes.emulator.service.store.get("acme", "app")
    assert repo is not None
    return repo.id


def signed(hook: Hook, secret: str) -> bool:
    want = "sha256=" + hmac.new(secret.encode(), hook.body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(hook.headers.get("x-hub-signature-256", ""), want)


def create(http: httpx.Client, path: str, url: str, **body: object) -> dict:
    r = http.post(path, json={"name": "web", "config": {"url": url, "content_type": "json",
                                                        "secret": "hook-secret"}, **body})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def owner(ghes: Server, receiver: Receiver) -> httpx.Client:
    receiver.clear()
    with ghes.http(token=ADMIN_TOKEN) as http:
        yield http
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.drain_webhooks(15)


def test_org_hook_crud_ping_and_push(ghes: Server, receiver: Receiver, owner: httpx.Client,
                                     tmp_path: Path) -> None:
    r = owner.post(ORG, json={"name": "web", "events": ["push", "pull_request"],
                              "config": {"url": receiver.url("/ok/org"), "content_type": "json",
                                         "secret": "org-secret", "insecure_ssl": "1"}})
    hook = validate(r, "orgs/create-webhook")
    assert r.status_code == 201 and r.headers["location"] == hook["url"]
    assert hook["type"] == "Organization" and hook["config"]["secret"] == "********"
    ping = receiver.wait("ping", path="/ok/org")[0]
    validate_webhook("ping", ping.payload, ping.headers)
    assert ping.headers["x-github-hook-installation-target-type"] == "organization"
    assert ping.headers["x-github-hook-installation-target-id"] == str(org_id(ghes))
    assert ping.headers["x-github-hook-id"] == str(hook["id"])
    assert signed(ping, "org-secret") and ping.payload["hook"]["id"] == hook["id"]
    assert ping.payload["organization"]["login"] == "acme"
    listed = validate(owner.get(ORG), "orgs/list-webhooks")
    assert [h["id"] for h in listed] == [hook["id"]]
    assert validate(owner.get(f"{ORG}/{hook['id']}"), "orgs/get-webhook")["active"] is True
    branch_with_commits(ghes, tmp_path, "topic", {"t.txt": "t\n"})
    push = receiver.wait("push", path="/ok/org")[0]
    validate_webhook("push", push.payload, push.headers)
    assert "installation" not in push.payload and signed(push, "org-secret")
    assert push.payload["repository"]["full_name"] == "acme/app"
    assert receiver.matching("create", path="/ok/org") == []  # not subscribed
    upd = owner.patch(f"{ORG}/{hook['id']}", json={"events": ["*"], "active": False,
                                                    "config": {"url": receiver.url("/ok/o2")}})
    body = validate(upd, "orgs/update-webhook")
    assert body["events"] == ["*"] and "secret" not in body["config"]  # replaced config
    cfg = owner.patch(f"{ORG}/{hook['id']}/config", json={"secret": "again"})
    assert validate(cfg, "orgs/update-webhook-config-for-org")["secret"] == "********"
    got = owner.get(f"{ORG}/{hook['id']}/config")
    assert validate(got, "orgs/get-webhook-config-for-org")["url"].endswith("/ok/o2")
    ping_inactive = owner.post(f"{ORG}/{hook['id']}/pings")
    validate(ping_inactive, "orgs/ping-webhook")
    deleted = owner.delete(f"{ORG}/{hook['id']}")
    validate(deleted, "orgs/delete-webhook")
    assert owner.get(f"{ORG}/{hook['id']}").status_code == 404
    assert ghes.entity(f"ghes/hooks/{hook['id']}") is None


def test_repo_hook_form_content_and_event_selection(ghes: Server, receiver: Receiver,
                                                     owner: httpx.Client,
                                                     tmp_path: Path) -> None:
    r = owner.post(REPO, json={"config": {"url": receiver.url("/ok/repo"), "secret": "rs"},
                               "events": ["*"]})
    hook = validate(r, "repos/create-webhook")
    assert hook["type"] == "Repository" and hook["config"]["content_type"] == "form"
    assert hook["last_response"] == {"code": None, "status": "unused", "message": None}
    only_pr = create(owner, REPO, receiver.url("/ok/pr"), events=["pull_request"])
    create(owner, REPO, receiver.url("/ok/off"), active=False)
    ping = receiver.wait("ping", path="/ok/repo")[0]
    assert ping.headers["content-type"] == "application/x-www-form-urlencoded"
    assert ping.headers["x-github-hook-installation-target-type"] == "repository"
    assert ping.headers["x-github-hook-installation-target-id"] == str(repo_id(ghes))
    assert ping.payload["repository"]["full_name"] == "acme/app" and signed(ping, "rs")
    sha = main_sha(ghes)
    with token_for(ghes, 101, 201) as bot:
        run = bot.post("/api/v3/repos/acme/app/check-runs",
                       json={"name": "ci", "head_sha": sha}).json()
        bot.patch(f"/api/v3/repos/acme/app/check-runs/{run['id']}",
                  json={"conclusion": "success"})
        bot.post(f"/api/v3/repos/acme/app/check-runs/{run['id']}/rerequest")
    created = receiver.wait("check_run", "created", path="/ok/repo")[0]
    validate_webhook("check-run-created", created.payload, created.headers)
    receiver.wait("check_run", "completed", path="/ok/repo")
    receiver.wait("check_suite", "completed", path="/ok/repo")
    branch_with_commits(ghes, tmp_path, "feature", {"f.txt": "f\n"})
    with ghes.http() as alice:
        pr = alice.post("/api/v3/repos/acme/app/pulls",
                        json={"title": "T", "head": "feature", "base": "main"}).json()
    opened = receiver.wait("pull_request", "opened", path="/ok/pr")[0]
    validate_webhook("pull-request-opened", opened.payload, opened.headers)
    with ghes.http(token=ADMIN_TOKEN) as http:
        http.post(f"/api/v3/repos/acme/app/pulls/{pr['number']}/reviews",
                  json={"event": "APPROVE"})
    review = receiver.wait("pull_request_review", "submitted", path="/ok/repo")[0]
    validate_webhook("pull-request-review-submitted", review.payload, review.headers)
    assert review.payload["review"]["state"] == "approved"
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.drain_webhooks(15)
    assert receiver.matching("check_run", "rerequested", path="/ok/repo") == []
    assert receiver.matching("check_suite", "requested", path="/ok/repo") == []
    assert receiver.matching("push", path="/ok/pr") == []
    assert receiver.matching(path="/ok/off") == []
    got = validate(owner.get(f"{REPO}/{only_pr['id']}"), "repos/get-webhook")
    assert got["last_response"]["code"] == 200 and got["last_response"]["status"] == "active"
    upd = owner.patch(f"{REPO}/{only_pr['id']}", json={"add_events": ["push"],
                                                        "remove_events": ["pull_request"]})
    assert validate(upd, "repos/update-webhook")["events"] == ["push"]
    cfg = owner.patch(f"{REPO}/{only_pr['id']}/config", json={"content_type": "json"})
    assert validate(cfg, "repos/update-webhook-config-for-repo")["content_type"] == "json"
    assert validate(owner.get(f"{REPO}/{only_pr['id']}/config"),
                    "repos/get-webhook-config-for-repo")["url"].endswith("/ok/pr")
    assert len(validate(owner.get(REPO), "repos/list-webhooks")) == 3
    validate(owner.post(f"{REPO}/{only_pr['id']}/pings"), "repos/ping-webhook")
    receiver.wait("ping", path="/ok/pr")
    validate(owner.delete(f"{REPO}/{only_pr['id']}"), "repos/delete-webhook")
    bad = owner.post(REPO, json={"config": {"url": receiver.url("/x")}, "events": ["nope"]})
    validate(bad, "repos/create-webhook")
    assert bad.status_code == 422


def test_hook_deliveries_and_redelivery(ghes: Server, receiver: Receiver, owner: httpx.Client,
                                        tmp_path: Path) -> None:
    ops = {"orgs": ("orgs/list-webhook-deliveries", "orgs/get-webhook-delivery",
                    "orgs/redeliver-webhook-delivery"),
           "repos": ("repos/list-webhook-deliveries", "repos/get-webhook-delivery",
                     "repos/redeliver-webhook-delivery")}
    for path, base in ((ORG, "orgs"), (REPO, "repos")):
        list_op, get_op, redeliver_op = ops[base]
        receiver.clear()
        hook = create(owner, path, receiver.url(f"/fail/{base}"))
        receiver.wait("ping", path=f"/fail/{base}")
        with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
            admin.drain_webhooks(15)
        r = owner.get(f"{path}/{hook['id']}/deliveries")
        items = validate(r, list_op)
        assert [(d["event"], d["status"]) for d in items] == [("ping",
                                                               "Invalid HTTP Response: 500")]
        one = owner.get(f"{path}/{hook['id']}/deliveries/{items[0]['id']}")
        full = validate(one, get_op)
        assert full["request"]["headers"]["X-GitHub-Hook-ID"] == str(hook["id"])
        re = owner.post(f"{path}/{hook['id']}/deliveries/{items[0]['id']}/attempts")
        validate(re, redeliver_op)
        assert re.status_code == 202
        second = receiver.wait("ping", path=f"/fail/{base}", count=2)
        assert second[0].headers["x-github-delivery"] == second[1].headers["x-github-delivery"]
        with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
            admin.drain_webhooks(15)
            assert len(admin.deliveries(event="ping")) >= 2
        again = validate(owner.get(f"{path}/{hook['id']}/deliveries"),
                         list_op)
        assert [d["redelivery"] for d in again] == [True, False]
        app_view = owner.get(f"{path}/{hook['id']}/deliveries/999")
        assert app_view.status_code == 404


def test_hook_permissions(ghes: Server, owner: httpx.Client, receiver: Receiver) -> None:
    hook = create(owner, ORG, receiver.url("/ok/p"))
    with ghes.http() as alice:  # a member, not an owner
        assert alice.get(ORG).status_code == 404
        assert alice.get(f"{ORG}/{hook['id']}").status_code == 404
        assert alice.post(REPO, json={"config": {"url": "http://x"}}).status_code == 404
    with token_for(ghes, 101, 201) as bot:  # no organization_hooks permission
        assert bot.get(ORG).status_code == 404
    assert owner.get("/api/v3/orgs/nope/hooks").status_code == 404


def test_declared_hooks_seed_and_reset(tmp_path: Path, receiver: Receiver) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    receiver.clear()
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)
    raw = yaml.safe_load((config / "ghes.yaml").read_text())
    raw["organizations"][0]["hooks"] = [{"id": 7, "url": receiver.url("/ok/declared"),
                                         "content_type": "json", "secret": "decl",
                                         "events": ["push"]}]
    app = next(r for r in raw["repositories"] if r["name"] == "app")
    app["hooks"] = [{"url": receiver.url("/ok/declared-repo"), "events": ["create"]}]
    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=tmp_path / "data", sink=runtime.sink("ghes"),
                            config_dir=config)
    with BackgroundGhes(build_local_app(runtime, emulator)) as srv:
        auth = {"Authorization": f"token {ADMIN_TOKEN}"}
        with httpx.Client(base_url=srv.url, headers=auth, timeout=30) as http:
            assert [h["id"] for h in http.get(ORG).json()] == [7]
            repo_hooks = http.get(REPO).json()
            assert [h["id"] for h in repo_hooks] == [1]  # the next free id
            extra = create(http, REPO, receiver.url("/ok/extra"))
            assert extra["id"] == 8
            work = tmp_path / "w"
            remote = f"http://admin:{ADMIN_TOKEN}@127.0.0.1:{srv.port}/acme/app.git"
            git("clone", "-q", remote, str(work))
            git("push", "-q", "origin", "HEAD:refs/heads/fresh", cwd=work)
            push = receiver.wait("push", path="/ok/declared")[0]
            assert signed(push, "decl")
            receiver.wait("create", path="/ok/declared-repo")
            with GhesAdmin(srv.url, token=ADMIN_TOKEN) as admin:
                admin.drain_webhooks(15)
                admin.reset()
            assert [h["id"] for h in http.get(REPO).json()] == [1]  # API-created one gone
        rec = runtime.store.get("ghes/hooks/7")
        assert rec is not None and rec.state["scope"] == "organization"
        assert rec.state["target"] == "acme" and "decl" not in str(rec.state)


def test_create_hook_helper(ghes: Server, receiver: Receiver) -> None:
    from mockyard.testing.facades import GitHub

    receiver.clear()
    gh = GitHub(ghes.url, GhesAdmin(ghes.url, token=ADMIN_TOKEN))
    hook = gh.create_hook("acme", url=receiver.url("/ok/helper"), events=["push"])
    assert hook["scope"] == "organization"
    receiver.wait("ping", path="/ok/helper")
    repo_hook = gh.create_hook("acme/app", url=receiver.url("/ok/helper-repo"))
    assert repo_hook["target"] == "acme/app"
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.drain_webhooks(15)
        assert admin.deliveries(event="ping")[-1]["hook_id"] == repo_hook["id"]
