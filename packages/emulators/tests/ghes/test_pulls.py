"""Pull requests and issue comments, responses validated against the OpenAPI subset."""

from __future__ import annotations

from pathlib import Path

from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate

from .conftest import BOB_TOKEN, Server, git

R = "/api/v3/repos/acme/app"


def branch_with_commits(ghes: Server, tmp_path: Path, branch: str, files: dict[str, str],
                        name: str = "w") -> Path:
    work = tmp_path / name
    if not work.exists():
        git("clone", "-q", ghes.remote(), str(work))
    git("checkout", "-q", "-B", branch, "origin/main", cwd=work)
    for path, text in files.items():
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git("add", path, cwd=work)
        git("commit", "-q", "-m", f"edit {path}", cwd=work)
    git("push", "-q", "-f", "origin", branch, cwd=work)
    return work


def head(work: Path, rev: str = "HEAD") -> str:
    return git("rev-parse", rev, cwd=work).stdout.strip()


def test_pull_request_lifecycle(ghes: Server, tmp_path: Path) -> None:
    work = branch_with_commits(ghes, tmp_path, "feature", {"a.txt": "a\n", "b.txt": "b\n"})
    with ghes.http() as http:
        r = http.post(f"{R}/pulls", json={"title": "Add a and b", "head": "feature",
                                          "base": "main", "body": "Please"})
        pr = validate(r, "pulls/create")
        assert r.status_code == 201 and pr["number"] == 1 and r.headers["location"] == pr["url"]
        assert pr["head"]["sha"] == head(work) and pr["base"]["ref"] == "main"
        assert pr["head"]["label"] == "acme:feature"
        assert (pr["commits"], pr["changed_files"], pr["additions"]) == (2, 2, 2)
        assert pr["mergeable"] is True and pr["mergeable_state"] == "clean"
        assert pr["user"]["login"] == "alice" and pr["author_association"] == "MEMBER"
        got = validate(http.get(f"{R}/pulls/1"), "pulls/get")
        assert got["state"] == "open" and got["merged"] is False
        issue = validate(http.get(f"{R}/issues/1"), "issues/get")
        assert issue["pull_request"]["url"] == pr["url"] and issue["number"] == 1
        commits = validate(http.get(f"{R}/pulls/1/commits"), "pulls/list-commits")
        assert [c["commit"]["message"] for c in commits] == ["edit a.txt", "edit b.txt"]
        files = validate(http.get(f"{R}/pulls/1/files"), "pulls/list-files")
        assert [f["filename"] for f in files] == ["a.txt", "b.txt"]
        not_merged = http.get(f"{R}/pulls/1/merge")
        assert not_merged.status_code == 404
        validate(not_merged, "pulls/check-if-merged")
        dup = http.post(f"{R}/pulls", json={"title": "again", "head": "acme:feature",
                                            "base": "main"})
        assert validate(dup, "pulls/create")["errors"][0]["message"].startswith(
            "A pull request already exists")
        none = http.post(f"{R}/pulls", json={"title": "x", "head": "develop", "base": "main"})
        assert validate(none, "pulls/create")["errors"][0]["message"] == (
            "No commits between main and develop")
        bad = http.post(f"{R}/pulls", json={"title": "x", "head": "nope", "base": "main"})
        assert validate(bad, "pulls/create")["errors"][0]["field"] == "head"
        # synchronize: a push to the head branch moves the PR head
        (work / "c.txt").write_text("c\n")
        git("add", "c.txt", cwd=work)
        git("commit", "-q", "-m", "edit c.txt", cwd=work)
        git("push", "-q", "origin", "feature", cwd=work)
        moved = http.get(f"{R}/pulls/1").json()
        assert moved["head"]["sha"] == head(work) and moved["commits"] == 3
        sync = [e for e in ghes.domain_events("pull_request")]
        assert [e.action for e in sync] == ["opened", "synchronize"]
        assert sync[1].after == head(work)
        # edit, close, reopen
        upd = http.patch(f"{R}/pulls/1", json={"title": "Add a, b, c", "body": "Now"})
        assert validate(upd, "pulls/update")["title"] == "Add a, b, c"
        closed = validate(http.patch(f"{R}/pulls/1", json={"state": "closed"}), "pulls/update")
        assert closed["state"] == "closed" and closed["closed_at"] and not closed["merged"]
        reopened = http.patch(f"{R}/pulls/1", json={"state": "open"}).json()
        assert reopened["state"] == "open" and reopened["closed_at"] is None
        actions = [e.action for e in ghes.domain_events("pull_request")]
        assert actions == ["opened", "synchronize", "edited", "closed", "reopened"]
        edited = ghes.domain_events("pull_request")[2]
        assert edited.changes == {"title": {"from": "Add a and b"}, "body": {"from": "Please"}}
    state = ghes.entity("ghes/repos/acme/app/pulls/1")
    assert state is not None and state["state"] == "open" and state["head"]["ref"] == "feature"


def test_merge_and_squash_visible_to_git(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    w1 = branch_with_commits(ghes, tmp_path, "f-merge", {"m1.txt": "1\n", "m2.txt": "2\n"})
    branch_with_commits(ghes, tmp_path, "f-squash", {"s1.txt": "1\n", "s2.txt": "2\n"})
    p1 = admin.open_pr("acme", "app", head="f-merge", title="Merge me")
    p2 = admin.open_pr("acme", "app", head="f-squash", title="Squash me")
    assert (p1["number"], p2["number"]) == (1, 2)
    base_before = admin.branch_sha("acme", "app", "main")
    with ghes.http() as http:
        guard = http.put(f"{R}/pulls/1/merge", json={"sha": "0" * 40})
        assert validate(guard, "pulls/merge") and guard.status_code == 409
        m = http.put(f"{R}/pulls/1/merge", json={"sha": p1["head"]["sha"]})
        merged = validate(m, "pulls/merge")
        assert merged["merged"] is True and merged["message"] == "Pull Request successfully merged"
        again = http.put(f"{R}/pulls/1/merge", json={})
        assert validate(again, "pulls/merge") and again.status_code == 405
        s = http.put(f"{R}/pulls/2/merge", json={"merge_method": "squash"})
        squashed = validate(s, "pulls/merge")["sha"]
        branch_with_commits(ghes, tmp_path, "f-rebase", {"r.txt": "r\n"})
        rebase = http.post(f"{R}/pulls", json={"title": "r", "head": "f-rebase", "base": "main"})
        assert rebase.status_code == 201
        no_rebase = http.put(f"{R}/pulls/3/merge", json={"merge_method": "rebase"})
        assert validate(no_rebase, "pulls/merge") and no_rebase.status_code == 405
        done = validate(http.get(f"{R}/pulls/1"), "pulls/get")
        assert done["merged"] and done["merge_commit_sha"] == merged["sha"]
        assert done["merged_by"]["login"] == "alice" and done["state"] == "closed"
        assert done["commits"] == 2  # stats frozen at merge time
        assert http.get(f"{R}/pulls/1/merge").status_code == 204
        assert http.get(f"{R}/branches/f-merge").status_code == 200  # head branch kept
    git("fetch", "-q", "origin", cwd=w1)
    log = git("log", "--format=%H %P|%s", "origin/main", "-3", cwd=w1).stdout.splitlines()
    sq_line, merge_line = log[0], log[1]
    assert sq_line.startswith(squashed) and sq_line.endswith("|Squash me (#2)")
    assert len(sq_line.split("|")[0].split()) == 2  # one parent
    merge_parents = merge_line.split("|")[0].split()[1:]
    assert merge_parents == [base_before, p1["head"]["sha"]]
    assert merge_line.endswith("|Merge pull request #1 from acme/f-merge")
    body = git("log", "--format=%b", "-1", squashed, cwd=w1).stdout
    assert "* edit s1.txt" in body and "* edit s2.txt" in body
    assert git("show", f"{squashed}:s2.txt", cwd=w1).stdout == "2\n"
    closed = [e for e in ghes.domain_events("pull_request") if e.action == "closed"]
    assert [e.pull.merged for e in closed] == [True, True]


def test_conflicts_and_numbering(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "c1", {"README.md": "one\n"})
    branch_with_commits(ghes, tmp_path, "c2", {"README.md": "two\n"})
    admin.open_pr("acme", "app", head="c1")
    second = admin.open_pr("acme", "app", head="c2")
    assert second["number"] == 2 and second["mergeable"] is True
    admin.merge_pr("acme", "app", 1)
    with ghes.http() as http:
        pr = validate(http.get(f"{R}/pulls/2"), "pulls/get")
        assert pr["mergeable"] is False and pr["mergeable_state"] == "dirty"
        r = http.put(f"{R}/pulls/2/merge", json={})
        assert r.status_code == 405 and r.json()["message"] == "Pull Request is not mergeable"
        other = http.post("/api/v3/repos/acme/secret/pulls",
                          json={"title": "x", "head": "main", "base": "main"})
        assert other.status_code == 422  # numbering is per repository: nothing created
        for i in range(3):
            branch_with_commits(ghes, tmp_path, f"many-{i}", {f"n{i}.txt": "x\n"})
            admin.open_pr("acme", "app", head=f"many-{i}", title=f"many {i}")
        listed = http.get(f"{R}/pulls?per_page=2")
        page = validate(listed, "pulls/list")
        assert [p["number"] for p in page] == [5, 4] and "next" in listed.links
        allp = http.get(f"{R}/pulls?state=all&sort=created&direction=asc&per_page=100").json()
        assert [p["number"] for p in allp] == [1, 2, 3, 4, 5]
        closed = http.get(f"{R}/pulls?state=closed").json()
        assert [p["number"] for p in closed] == [1]
        by_head = http.get(f"{R}/pulls?head=acme:many-1").json()
        assert [p["number"] for p in by_head] == [4]
        assert http.get(f"{R}/pulls?base=develop").json() == []
        assert validate(http.get(f"{R}/pulls?state=bogus"), "pulls/list")


def orphan(work: Path, branch: str) -> str:
    """Commit a root commit on ``branch`` that shares no history with ``main``."""
    git("checkout", "-q", "--orphan", branch, cwd=work)
    (work / "orphan.txt").write_text("orphan\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "orphan", cwd=work)
    return head(work)


def test_create_without_common_history_is_refused(ghes: Server, tmp_path: Path) -> None:
    work = branch_with_commits(ghes, tmp_path, "feature", {"a.txt": "a\n"})
    orphan(work, "island")
    git("push", "-q", "origin", "island", cwd=work)
    with ghes.http() as http:
        r = http.post(f"{R}/pulls", json={"title": "x", "head": "island", "base": "main"})
        assert r.status_code == 422
        assert validate(r, "pulls/create")["errors"] == [{
            "resource": "PullRequest", "code": "custom",
            "message": "The island branch has no history in common with main."}]
        assert http.get(f"{R}/pulls?state=all").json() == []
        ok = http.post(f"{R}/pulls", json={"title": "x", "head": "feature", "base": "main"})
        assert ok.status_code == 201 and ok.json()["number"] == 1  # no number was used
    assert [e.number for e in ghes.domain_events("pull_request")] == [1]


def test_open_pr_force_pushed_to_unrelated_history(ghes: Server, tmp_path: Path,
                                                   admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "feature", {"a.txt": "a\n"})
    admin.open_pr("acme", "app", head="feature", title="x")
    sha = orphan(work, "island")
    git("push", "-q", "-f", "origin", "island:feature", cwd=work)
    with ghes.http() as http:
        r = http.get(f"{R}/pulls/1")
        pr = validate(r, "pulls/get")
        assert r.status_code == 200 and pr["state"] == "open" and pr["head"]["sha"] == sha
        assert pr["mergeable"] is False and pr["mergeable_state"] == "dirty"
        assert pr["merge_commit_sha"] is None
        refused = http.put(f"{R}/pulls/1/merge")
        assert refused.status_code == 405 and validate(refused, "pulls/merge")
        update = http.put(f"{R}/pulls/1/update-branch")
        assert update.status_code == 422 and validate(update, "pulls/update-branch")
    git("fetch", "-q", "origin", "refs/pull/1/head", cwd=work)  # fetches keep working
    assert head(work, "FETCH_HEAD") == sha


def test_head_branch_deleted_keeps_pr_open(ghes: Server, tmp_path: Path,
                                           admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "gone", {"g.txt": "g\n"})
    pr = admin.open_pr("acme", "app", head="gone")
    git("push", "-q", "origin", "--delete", "gone", cwd=work)
    with ghes.http() as http:
        got = http.get(f"{R}/pulls/{pr['number']}").json()
        assert got["state"] == "open" and got["head"]["sha"] == pr["head"]["sha"]
        http.patch(f"{R}/pulls/{pr['number']}", json={"state": "closed"})
        r = http.patch(f"{R}/pulls/{pr['number']}", json={"state": "open"})
        assert r.status_code == 422


def test_mergeable_null_first(tmp_path: Path) -> None:
    import asyncio

    import httpx

    from mockyard_emulators.core.app import ControlRuntime
    from mockyard_emulators.ghes import GhesEmulator
    from mockyard_emulators.ghes.config import parse_config

    async def run() -> None:
        cfg = parse_config({"users": [{"login": "u"}], "pulls": {"mergeable_null_first": True},
                            "repositories": [{"owner": "u", "name": "r"}]})
        emu = GhesEmulator(data_dir=tmp_path / "d", sink=ControlRuntime.create().sink("ghes"),
                           config=cfg)
        transport = httpx.ASGITransport(app=emu.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://h",
                                     headers={"Authorization": "token x"}) as http:
            await http.put("/api/v3/repos/u/r/contents/a", json={"message": "a",
                                                                  "content": "YQ=="})
            main = (await http.get("/api/v3/repos/u/r/git/ref/heads/main")).json()
            await http.post("/api/v3/repos/u/r/git/refs",
                            json={"ref": "refs/heads/f", "sha": main["object"]["sha"]})
            await http.put("/api/v3/repos/u/r/contents/b", json={"message": "b",
                                                                  "content": "Yg==",
                                                                  "branch": "f"})
            first = (await http.post("/api/v3/repos/u/r/pulls",
                                     json={"title": "t", "head": "f", "base": "main"})).json()
            assert first["mergeable"] is None and first["mergeable_state"] == "unknown"
            second = (await http.get("/api/v3/repos/u/r/pulls/1")).json()
            assert second["mergeable"] is True and second["mergeable_state"] == "clean"

    asyncio.run(run())


def test_issue_comments_crud(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "talk", {"t.txt": "t\n"})
    pr = admin.open_pr("acme", "app", head="talk")
    n = pr["number"]
    with ghes.http() as http:
        c = http.post(f"{R}/issues/{n}/comments", json={"body": "LGTM"})
        created = validate(c, "issues/create-comment")
        assert c.status_code == 201 and created["user"]["login"] == "alice"
        assert created["issue_url"].endswith(f"/issues/{n}")
        cid = created["id"]
        second = http.post(f"{R}/issues/{n}/comments", json={"body": "ship it"}).json()
        listed = validate(http.get(f"{R}/issues/{n}/comments"), "issues/list-comments")
        assert [x["body"] for x in listed] == ["LGTM", "ship it"]
        repo_wide = validate(http.get(f"{R}/issues/comments"), "issues/list-comments-for-repo")
        assert [x["id"] for x in repo_wide] == [cid, second["id"]]
        got = validate(http.get(f"{R}/issues/comments/{cid}"), "issues/get-comment")
        assert got["body"] == "LGTM"
        upd = http.patch(f"{R}/issues/comments/{cid}", json={"body": "LGTM!"})
        assert validate(upd, "issues/update-comment")["body"] == "LGTM!"
        assert validate(http.delete(f"{R}/issues/comments/{cid}"), "issues/delete-comment") is None
        missing = http.get(f"{R}/issues/comments/{cid}")
        assert validate(missing, "issues/get-comment") and missing.status_code == 404
        assert http.get(f"{R}/pulls/{n}").json()["comments"] == 1
        no_pr = http.post(f"{R}/issues/99/comments", json={"body": "x"})
        assert validate(no_pr, "issues/create-comment") and no_pr.status_code == 404
        empty = http.post(f"{R}/issues/{n}/comments", json={})
        assert validate(empty, "issues/create-comment") and empty.status_code == 422
        assert validate(http.get(f"{R}/issues/99"), "issues/get")["message"] == "Not Found"
    with ghes.http(token=BOB_TOKEN) as bob:
        r = bob.post("/api/v3/repos/acme/secret/issues/1/comments", json={"body": "x"})
        assert r.status_code == 404
    actions = [e.action for e in ghes.domain_events("issue_comment")]
    assert actions == ["created", "created", "edited", "deleted"]
    assert ghes.entity(f"ghes/repos/acme/app/comments/{cid}") is None
    assert ghes.entity(f"ghes/repos/acme/app/comments/{second['id']}") is not None


def test_review_comments_are_unimplemented(ghes: Server, tmp_path: Path,
                                           admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "rev", {"r.txt": "r\n"})
    n = admin.open_pr("acme", "app", head="rev")["number"]
    with ghes.http() as http:
        for method, path, oid in [
            ("GET", f"{R}/pulls/{n}/comments", "pulls/list-review-comments"),
            ("GET", f"{R}/pulls/comments/1", "pulls/get-review-comment"),
        ]:
            r = http.request(method, path, json={} if method == "POST" else None)
            assert r.status_code == 501 and oid in r.json()["message"]
