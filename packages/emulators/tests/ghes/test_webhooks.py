"""App webhooks: payloads validated against the description's webhook schemas, headers,
signatures, ordering, failures, redelivery."""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate, validate_webhook

from .conftest import ADMIN_TOKEN, Hook, Receiver, Server, git
from .test_apps import bearer, jwt
from .test_pulls import branch_with_commits

R = "/api/v3/repos/acme/app"


def check(hook: Hook, key: str, *, signed: bool = True) -> dict:
    headers = dict(hook.headers)
    if not signed:
        assert "x-hub-signature" not in headers and "x-hub-signature-256" not in headers
        headers["x-hub-signature-256"] = "(unsigned)"
    else:
        assert hook.sha1_ok and hook.sha256_ok, "HMAC signatures do not verify"
    validate_webhook(key, hook.payload, headers)
    assert headers["user-agent"].startswith("GitHub-Hookshot/")
    assert headers["x-github-enterprise-host"] == "ghes.acme.test"
    assert headers["x-github-enterprise-version"] == "3.16.0"
    assert headers["x-github-hook-installation-target-type"] == "integration"
    return hook.payload


def test_push_create_delete(hooked: Server, receiver: Receiver, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", hooked.remote(), str(work))
    git("checkout", "-q", "-b", "topic", cwd=work)
    (work / "t.txt").write_text("t\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "topic work", cwd=work)
    sha = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    git("push", "-q", "origin", "topic", cwd=work)
    create = receiver.wait("create", path="/ok/ci")[0]
    p = check(create, "create")
    assert (p["ref"], p["ref_type"], p["master_branch"]) == ("topic", "branch", "main")
    assert p["installation"]["id"] == 201 and p["sender"]["login"] == "alice"
    assert p["enterprise"]["slug"] == "acme-ent" and p["organization"]["login"] == "acme"
    push = receiver.wait("push", path="/ok/ci")[0]
    pp = check(push, "push")
    assert (pp["ref"], pp["before"], pp["after"], pp["created"]) == (
        "refs/heads/topic", "0" * 40, sha, True)
    assert [c["id"] for c in pp["commits"]] == [sha] and pp["head_commit"]["id"] == sha
    assert pp["commits"][0]["added"] == ["t.txt"] and pp["pusher"]["name"] == "alice"
    assert pp["repository"]["organization"] == "acme"
    assert isinstance(pp["repository"]["created_at"], int)
    assert push.headers["x-github-event"] == "push"
    assert push.headers["x-github-hook-installation-target-id"] == "101"
    assert push.headers["x-github-hook-id"] == "10101"
    assert push.headers["content-type"] == "application/json"
    form = receiver.wait("push", path="/ok/deploy")[0]
    assert form.headers["content-type"] == "application/x-www-form-urlencoded"
    assert check(form, "push")["installation"]["id"] == 202
    assert form.headers["x-github-delivery"] != push.headers["x-github-delivery"]
    assert not receiver.matching("create", path="/ok/deploy")  # not subscribed
    # ent-auditor: pull_request and checks only (its check_suite deliveries: test_checks)
    assert not [h for h in receiver.matching(path="/ok/ent") if h.event != "check_suite"]
    git("tag", "v9", cwd=work)
    git("push", "-q", "origin", "v9", cwd=work)
    tag = receiver.wait("create", path="/ok/ci", count=2)[1]
    assert check(tag, "create")["ref_type"] == "tag"
    git("push", "-q", "origin", "--delete", "topic", cwd=work)
    delete = receiver.wait("delete", path="/ok/ci")[0]
    d = check(delete, "delete")
    assert (d["ref"], d["ref_type"]) == ("topic", "branch")
    gone = receiver.wait("push", path="/ok/ci", count=3)[2]
    gp = check(gone, "push")
    assert gp["deleted"] is True and gp["after"] == "0" * 40 and gp["head_commit"] is None


def test_pull_request_events(hooked: Server, receiver: Receiver, tmp_path: Path) -> None:
    work = branch_with_commits(hooked, tmp_path, "feat", {"f.txt": "f\n"})
    with hooked.http() as http:
        n = http.post(f"{R}/pulls", json={"title": "Feat", "head": "feat", "base": "main"}
                      ).json()["number"]
        http.patch(f"{R}/pulls/{n}", json={"title": "Feature", "body": "b"})
        (work / "g.txt").write_text("g\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "more", cwd=work)
        new = git("rev-parse", "HEAD", cwd=work).stdout.strip()
        git("push", "-q", "origin", "feat", cwd=work)
        http.patch(f"{R}/pulls/{n}", json={"state": "closed"})
        http.patch(f"{R}/pulls/{n}", json={"state": "open"})
        http.put(f"{R}/pulls/{n}/merge", json={"merge_method": "squash"})
    hooks = receiver.wait("pull_request", path="/ok/ci", count=6)
    assert [h.action for h in hooks] == ["opened", "edited", "synchronize", "closed",
                                         "reopened", "closed"]
    for h in hooks:
        check(h, f"pull-request-{h.action}")
    opened, edited, sync, closed, _, merged = (h.payload for h in hooks)
    assert opened["number"] == n and opened["pull_request"]["head"]["ref"] == "feat"
    assert opened["pull_request"]["mergeable"] is None  # computed later, as on GitHub
    assert edited["changes"] == {"title": {"from": "Feat"}, "body": {"from": ""}}
    assert sync["after"] == new and sync["pull_request"]["head"]["sha"] == new
    assert closed["pull_request"]["merged"] is False
    assert merged["pull_request"]["merged"] is True
    assert merged["pull_request"]["merge_commit_sha"]
    # push (on feat) is queued before synchronize: per-app order follows domain order
    ci = [(h.event, h.action) for h in receiver.matching(path="/ok/ci")]
    assert ci.index(("push", None)) < ci.index(("pull_request", "synchronize"))
    ent = receiver.wait("pull_request", path="/ok/ent", count=6)
    assert [h.action for h in ent] == [h.action for h in hooks]
    check(ent[0], "pull-request-opened", signed=False)
    assert ent[0].payload["installation"]["id"] == 203


def test_issue_comment_events(hooked: Server, receiver: Receiver, tmp_path: Path) -> None:
    branch_with_commits(hooked, tmp_path, "c", {"c.txt": "c\n"})
    with GhesAdmin(hooked.url, token="ghp_alice_token_0002") as alice:
        n = alice.open_pr("acme", "app", head="c")["number"]
        cid = alice.comment("acme", "app", n, "first")["id"]
        alice.api("PATCH", f"/repos/acme/app/issues/comments/{cid}", json={"body": "edited"})
        alice.api("DELETE", f"/repos/acme/app/issues/comments/{cid}")
    hooks = receiver.wait("issue_comment", path="/ok/ci", count=3)
    assert [h.action for h in hooks] == ["created", "edited", "deleted"]
    for h in hooks:
        check(h, f"issue-comment-{h.action}")
    created, edited, _ = (h.payload for h in hooks)
    assert created["comment"]["body"] == "first" and created["issue"]["number"] == n
    assert created["issue"]["pull_request"]["url"].endswith(f"/pulls/{n}")
    assert edited["changes"] == {"body": {"from": "first"}}


def test_ping_installation_and_bot_sender(hooked: Server, receiver: Receiver) -> None:
    with GhesAdmin(hooked.url, token=ADMIN_TOKEN) as admin:
        admin.ping(101)
        admin.installation_event(101, 201, "created")
        token = admin.installation_token(101, 201)
        with GhesAdmin(hooked.url, token=token) as bot:
            bot.commit_files("acme", "app", {"by-bot.txt": "x"}, message="bot")
    ping = receiver.wait("ping", path="/ok/ci")[0]
    p = check(ping, "ping")
    assert p["hook_id"] == 10101 and p["hook"]["app_id"] == 101 and p["zen"]
    inst = receiver.wait("installation", path="/ok/ci")[0]
    ip = check(inst, "installation-created")
    assert ip["installation"]["id"] == 201
    assert {r["full_name"] for r in ip["repositories"]} == {"acme/app", "acme/secret",
                                                           "acme/empty"}
    with GhesAdmin(hooked.url, token=ADMIN_TOKEN) as admin:
        admin.installation_event(101, 204, "deleted")
    removed = receiver.wait("installation", "deleted", path="/ok/ci")[0]
    assert check(removed, "installation-deleted")["installation"]["account"]["login"] == "alice"
    push = receiver.wait("push", path="/ok/ci")[0]
    check(push, "push")
    assert push.payload["sender"]["login"] == "ci-bot[bot]"
    assert push.payload["sender"]["type"] == "Bot"


def test_receiver_down_slow_failing(hooked: Server, receiver: Receiver,
                                    admin: GhesAdmin, tmp_path: Path) -> None:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/hook"
    admin.set_app_webhook(101, dead)
    admin.set_app_webhook(102, receiver.url("/fail"))
    service = hooked.emulator.service
    service.config.webhook_timeout = 2.0
    admin.set_app_webhook(103, receiver.url("/slow"))
    receiver.slow_delay = 3.0
    # The slow app gets only the pull_request delivery here (no check suites on push).
    admin.api("PATCH", f"{R.removeprefix('/api/v3')}/check-suites/preferences", json={
        "auto_trigger_checks": [{"app_id": 103, "setting": False},
                                {"app_id": 101, "setting": False}]})
    try:
        admin.create_branch("acme", "app", "slow")
        admin.commit_files("acme", "app", {"x.txt": "x"}, message="x", branch="slow")
        with hooked.http() as http:
            started = time.monotonic()
            pr = http.post(f"{R}/pulls", json={"title": "t", "head": "slow", "base": "main"})
            assert pr.status_code == 201
            # each call returns long before the 2 s delivery timeout / 3 s receiver delay
            assert time.monotonic() - started < 2.0
        work = tmp_path / "w"
        git("clone", "-q", hooked.remote(), str(work))
        started = time.monotonic()
        git("push", "-q", "origin", "HEAD:refs/heads/quick", cwd=work)
        assert time.monotonic() - started < 2.0  # neither the API nor git push waits
        assert admin.drain_webhooks(15)
    finally:
        service.config.webhook_timeout = 10.0
    down = admin.deliveries(app_id=101, event="push")[0]
    assert down["status_code"] == 0 and down["status"] == "failed to connect to host"
    failing = admin.deliveries(app_id=102, event="push")
    # three pushes (two branch creations, a commit): one attempt each, no automatic retry
    assert len(failing) == 3 and len({d["guid"] for d in failing}) == 3
    assert failing[0]["status_code"] == 500
    assert failing[0]["status"] == "Invalid HTTP Response: 500"
    slow = admin.deliveries(app_id=103, event="pull_request")[0]
    assert slow["status"] == "timed out" and slow["status_code"] == 0
    assert admin.deliveries(status="failure") and not admin.deliveries(status="success")
    entity = hooked.entity(f"ghes/deliveries/{down['id']}-push")
    assert entity is not None and entity["guid"] == down["guid"]
    assert entity["request"]["headers"]["X-Hub-Signature-256"] == "<redacted>"
    assert entity["error"]


def test_redelivery_and_delivery_api(hooked: Server, receiver: Receiver,
                                     admin: GhesAdmin) -> None:
    admin.api("PATCH", "/repos/acme/app/check-suites/preferences", json={
        "auto_trigger_checks": [{"app_id": 101, "setting": False}]})  # pushes only, here
    for i in range(3):
        admin.commit_files("acme", "app", {f"r{i}.txt": "r"}, message=f"r{i}")
    receiver.wait("push", path="/ok/ci", count=3)
    assert admin.drain_webhooks()
    h = bearer(jwt(101))
    with httpx.Client(base_url=hooked.url + "/api/v3", headers=h) as http:
        listed = http.get("/app/hook/deliveries?per_page=2")
        items = validate(listed, "apps/list-webhook-deliveries")
        assert len(items) == 2 and items[0]["id"] > items[1]["id"]
        assert items[0]["event"] == "push" and items[0]["status"] == "OK"
        assert "cursor=" in listed.links["next"]["url"]
        rest = http.get(listed.links["next"]["url"]).json()
        ids = [d["id"] for d in items + rest]
        assert ids == sorted(ids, reverse=True) and len(ids) == len(set(ids))
        assert http.get("/app/hook/deliveries?status=failure").json() == []
        one = validate(http.get(f"/app/hook/deliveries/{items[0]['id']}"),
                       "apps/get-webhook-delivery")
        assert one["request"]["headers"]["X-GitHub-Event"] == "push"
        assert one["request"]["payload"]["ref"] == "refs/heads/main"
        assert one["response"]["payload"] == '{"ok": true}'
        guid = one["guid"]
        re = http.post(f"/app/hook/deliveries/{items[0]['id']}/attempts")
        assert re.status_code == 202
        validate(re, "apps/redeliver-webhook-delivery")
        other = http.get(f"/app/hook/deliveries/{items[0]['id']}",
                         headers=bearer(jwt(102)))
        assert other.status_code == 404  # another app's delivery
    again = receiver.wait("push", path="/ok/ci", count=4)[3]
    assert again.headers["x-github-delivery"] == guid
    assert again.sha256_ok
    admin.redeliver(items[0]["id"])
    receiver.wait("push", path="/ok/ci", count=5)
    assert admin.drain_webhooks()
    redone = [d for d in admin.deliveries(app_id=101) if d["guid"] == guid]
    assert [d["redelivery"] for d in redone] == [False, True, True]
    found = admin.wait_for_delivery(event="push", app_id=101)
    assert found["id"] == max(d["id"] for d in admin.deliveries())


def test_reset_clears_everything(hooked: Server, receiver: Receiver, admin: GhesAdmin) -> None:
    admin.create_branch("acme", "app", "z")
    admin.commit_files("acme", "app", {"z.txt": "z"}, branch="z")
    n = admin.open_pr("acme", "app", head="z")["number"]
    admin.comment("acme", "app", n, "hi")
    token = admin.installation_token(101, 201)
    admin.wait_for_delivery(event="pull_request", action="opened")
    admin.reset()
    assert admin.deliveries() == []
    with hooked.http() as http:
        assert http.get(f"{R}/pulls/{n}").status_code == 404
        assert http.get(f"{R}/issues/comments").json() == []
        assert http.get(f"{R}/pulls", params={"state": "all"}).json() == []
    assert httpx.get(hooked.api("/repos/acme/app"),
                     headers={"Authorization": f"token {token}"}).status_code == 401
    cfg = admin.as_app(101, "GET", "/app/hook/config")
    assert cfg["url"] == ""  # back to the configured (empty) URL


def test_pull_request_state_file(hooked: Server, receiver: Receiver, admin: GhesAdmin,
                                 tmp_path: Path) -> None:
    """``ghes/repos/<org>/<repo>/pulls/<n>.yaml`` is self-contained: summary first, then the
    conversation, the timeline and the delivery entities raised for the PR."""
    import yaml

    from mockyard_emulators.core import project

    work = branch_with_commits(hooked, tmp_path, "story", {"s.txt": "s\n"})
    first = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    with GhesAdmin(hooked.url, token="ghp_alice_token_0002") as alice:
        n = alice.open_pr("acme", "app", head="story", title="Story")["number"]
        keep = alice.comment("acme", "app", n, "looks good")["id"]
        drop = alice.comment("acme", "app", n, "typo")["id"]
        alice.api("DELETE", f"/repos/acme/app/issues/comments/{drop}")
        alice.api("PATCH", f"/repos/acme/app/pulls/{n}", json={"title": "Story v2"})
    (work / "t.txt").write_text("t\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "more", cwd=work)
    second = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    git("push", "-q", "origin", "story", cwd=work)
    merged = admin.merge_pr("acme", "app", n, method="squash")["sha"]
    assert admin.drain_webhooks()
    root = tmp_path / "state"
    project(root, hooked.runtime.journal.read())
    path = root / "ghes" / "repos" / "acme" / "app" / "pulls" / f"{n}.yaml"
    data = yaml.safe_load(path.read_text())
    assert list(data)[:8] == ["number", "title", "state", "merged", "draft", "user", "head",
                              "base"]
    assert list(data).index("mergeable") < list(data).index("body")
    assert list(data)[-4:] == ["comments", "timeline", "deliveries", "meta"]
    assert (data["title"], data["state"], data["merged"]) == ("Story v2", "closed", True)
    assert data["comments_count"] == 1
    assert [(c["id"], c["user"], c["body"]) for c in data["comments"]] == [
        (keep, "alice", "looks good")]
    events = [(e["event"], e["actor"]) for e in data["timeline"]]
    assert events == [("opened", "alice"), ("commented", "alice"), ("commented", "alice"),
                      ("comment_deleted", "alice"), ("edited", "alice"),
                      ("synchronize", "alice"), ("merged", "admin")]
    tl = data["timeline"]
    assert tl[0]["head"] == first and tl[3]["comment_id"] == drop
    assert tl[4]["fields"] == ["title"]
    assert (tl[5]["before"], tl[5]["after"]) == (first, second)
    assert tl[6]["merge_commit_sha"] == merged and tl[6]["method"] == "squash"
    assert all(e["at"].endswith("Z") for e in tl)
    deliveries = data["deliveries"]
    expected = {f"ghes/deliveries/{d['id']}-{d['event']}" for d in admin.deliveries()
                if d["event"] in ("pull_request", "issue_comment")}
    # ci-bot: 4 pull_request + 3 issue_comment; ent-auditor: the 4 pull_request only
    assert set(deliveries) == expected and len(deliveries) == 11
    for p in deliveries:
        assert (root / f"{p}.yaml").exists()
