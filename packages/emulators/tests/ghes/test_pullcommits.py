"""`commits/{sha}/pulls` (commit -> pull requests) and `pulls/{n}/update-branch`."""

from __future__ import annotations

import time
from pathlib import Path

from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate, validate_error

from .conftest import Receiver, Server, git
from .test_pulls import branch_with_commits, head
from .test_webhooks import check

R = "/api/v3/repos/acme/app"


def numbers(resp: object) -> list[int]:
    body = validate(resp, "repos/list-pull-requests-associated-with-commit")  # type: ignore[arg-type]
    return [p["number"] for p in body]


def test_commit_pulls_open_merge_and_squash(ghes: Server, tmp_path: Path,
                                            admin: GhesAdmin) -> None:
    wm = branch_with_commits(ghes, tmp_path, "f-merge", {"m1.txt": "1\n", "m2.txt": "2\n"})
    m1, m2 = head(wm, "HEAD~1"), head(wm)
    ws = branch_with_commits(ghes, tmp_path, "f-squash", {"s1.txt": "1\n"}, name="s")
    s1 = head(ws)
    seed = admin.branch_sha("acme", "app", "main")
    p1 = admin.open_pr("acme", "app", head="f-merge", title="feat: merge me")["number"]
    p2 = admin.open_pr("acme", "app", head="f-squash", title="fix: squash me")["number"]
    with ghes.http() as http:
        # open PRs: the commits of their heads (a branch name works as commit_sha too)
        assert numbers(http.get(f"{R}/commits/{m1}/pulls")) == [p1]
        assert numbers(http.get(f"{R}/commits/f-squash/pulls")) == [p2]
        assert numbers(http.get(f"{R}/commits/{seed}/pulls")) == []  # not from a PR
        merged = http.put(f"{R}/pulls/{p1}/merge", json={"merge_method": "merge"}).json()["sha"]
        squashed = http.put(f"{R}/pulls/{p2}/merge",
                            json={"merge_method": "squash"}).json()["sha"]
        # on the default branch: the merged PR that introduced the commit
        for sha in (m1, m2, merged):
            got = validate(http.get(f"{R}/commits/{sha}/pulls"),
                           "repos/list-pull-requests-associated-with-commit")
            assert [p["number"] for p in got] == [p1] and got[0]["merged_at"]
            assert got[0]["base"]["ref"] == "main"
        assert numbers(http.get(f"{R}/commits/{squashed}/pulls")) == [p2]
        # a squashed PR's original commit stays on its branch: the merged PR still lists
        assert numbers(http.get(f"{R}/commits/{s1}/pulls")) == [p2]
        unknown = http.get(f"{R}/commits/{'e' * 40}/pulls")
        assert unknown.status_code == 422
        assert validate_error(unknown, "repos/list-pull-requests-associated-with-commit")[
            "message"] == f"No commit found for SHA: {'e' * 40}"
        empty = http.get("/api/v3/repos/acme/empty/commits/main/pulls")
        assert empty.status_code == 409
        validate(empty, "repos/list-pull-requests-associated-with-commit")


def test_commit_pulls_pagination(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "p0", {"shared.txt": "s\n"})
    shared = head(work)
    for i in range(1, 4):
        git("checkout", "-q", "-B", f"p{i}", shared, cwd=work)
        (work / f"own{i}.txt").write_text(f"{i}\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", f"own {i}", cwd=work)
        git("push", "-q", "origin", f"p{i}", cwd=work)
        admin.open_pr("acme", "app", head=f"p{i}", title=f"PR {i}")
    with ghes.http() as http:
        first = http.get(f"{R}/commits/{shared}/pulls", params={"per_page": 2})
        assert numbers(first) == [1, 2] and 'rel="next"' in first.headers["link"]
        assert numbers(http.get(f"{R}/commits/{shared}/pulls",
                                params={"per_page": 2, "page": 2})) == [3]


def move_main(admin: GhesAdmin, path: str = "main-only.txt", text: str = "main\n") -> str:
    return admin.commit_files("acme", "app", {path: text}, message="main moves").sha


def test_update_branch(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "upd", {"u.txt": "u\n"})
    old_head = head(work)
    n = admin.open_pr("acme", "app", head="upd", title="Update me")["number"]
    with ghes.http() as http:
        same = http.put(f"{R}/pulls/{n}/update-branch", json={})
        assert same.status_code == 422
        assert validate(same, "pulls/update-branch")["message"] == (
            "There are no new commits on the base branch.")
        base = move_main(admin)
        wrong = http.put(f"{R}/pulls/{n}/update-branch", json={"expected_head_sha": "1" * 40})
        assert wrong.status_code == 422
        assert validate(wrong, "pulls/update-branch")["message"] == (
            "expected head sha didn't match current head ref.")
        ok = http.put(f"{R}/pulls/{n}/update-branch", json={"expected_head_sha": old_head})
        body = validate(ok, "pulls/update-branch")
        assert ok.status_code == 202 and body["message"] == "Updating pull request branch."
        assert body["url"].endswith(f"/acme/app/pull/{n}")
        pr = validate(http.get(f"{R}/pulls/{n}"), "pulls/get")
        new_head = pr["head"]["sha"]
        assert new_head != old_head and pr["base"]["sha"] == base
        ref = validate(http.get(f"{R}/git/ref/pull/{n}/head"), "git/get-ref")
        assert ref["object"]["sha"] == new_head
        commit = validate(http.get(f"{R}/git/commits/{new_head}"), "git/get-commit")
        assert [p["sha"] for p in commit["parents"]] == [old_head, base]
        assert commit["message"] == "Merge branch 'main' into upd"
        assert commit["committer"]["name"] == "GitHub Enterprise"
        assert commit["author"]["name"] == "Alice Liddell"
        assert pr["mergeable_state"] == "clean"
    actions = [e.action for e in ghes.domain_events("pull_request")]
    assert actions == ["opened", "synchronize"]
    pushes = [e for e in ghes.domain_events("push") if e.ref == "refs/heads/upd"]
    assert pushes[-1].before == old_head and pushes[-1].after == new_head
    state = ghes.entity(f"ghes/repos/acme/app/pulls/{n}")
    assert state is not None
    assert [e["event"] for e in state["timeline"]][-2:] == ["synchronize", "branch_updated"]


def test_update_branch_refusals(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "clash", {"main-only.txt": "branch\n"})
    n = admin.open_pr("acme", "app", head="clash", title="Clash")["number"]
    move_main(admin, text="main\n")
    with ghes.http() as http:
        conflict = http.put(f"{R}/pulls/{n}/update-branch")
        assert conflict.status_code == 422
        assert validate(conflict, "pulls/update-branch")["message"] == (
            "merge conflict between base and head")
        http.patch(f"{R}/pulls/{n}", json={"state": "closed"})
        closed = http.put(f"{R}/pulls/{n}/update-branch")
        assert closed.status_code == 422
        validate(closed, "pulls/update-branch")
        missing = http.put(f"{R}/pulls/77/update-branch")
        assert missing.status_code == 404
        validate_error(missing, "pulls/update-branch")
    with ghes.http(token=None) as anon:
        assert anon.put(f"{R}/pulls/{n}/update-branch").status_code == 401


def test_update_branch_webhooks_and_delay(hooked: Server, receiver: Receiver, tmp_path: Path,
                                         admin: GhesAdmin) -> None:
    work = branch_with_commits(hooked, tmp_path, "later", {"l.txt": "l\n"})
    old_head = head(work)
    n = admin.open_pr("acme", "app", head="later", title="Later")["number"]
    move_main(admin)
    pulls = hooked.emulator.service.config.pulls
    pulls.update_branch_delay = 0.5
    try:
        with hooked.http() as http:
            ok = http.put(f"{R}/pulls/{n}/update-branch")
            assert ok.status_code == 202
            assert http.get(f"{R}/pulls/{n}").json()["head"]["sha"] == old_head  # not yet
            deadline = time.monotonic() + 10
            while http.get(f"{R}/pulls/{n}").json()["head"]["sha"] == old_head:
                assert time.monotonic() < deadline, "update-branch never ran"
                time.sleep(0.05)
    finally:
        pulls.update_branch_delay = 0.0
    sync = receiver.wait("pull_request", "synchronize", path="/ok/ci")[0]
    p = check(sync, "pull-request-synchronize")
    assert p["before"] == old_head and p["pull_request"]["head"]["sha"] == p["after"]
    push = [h for h in receiver.wait("push", path="/ok/ci", count=2)
            if h.payload["ref"] == "refs/heads/later"][-1]
    assert check(push, "push")["after"] == p["after"]
