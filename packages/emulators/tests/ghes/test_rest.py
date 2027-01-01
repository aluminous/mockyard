"""REST operations, each response validated against the GHES 3.16 OpenAPI subset."""

from __future__ import annotations

import base64
from pathlib import Path

import httpx

from parity.openapi import validate, validate_error

from .conftest import ADMIN_TOKEN, ALICE_TOKEN, BOB_TOKEN, Server, git

ZERO = "0" * 40


def seeded(ghes: Server, ref: str = "refs/heads/main", repo: str = "acme/app") -> str:
    return ghes.emulator.service.seeded_shas[repo][ref]


# ------------------------------------------------------------------------- meta and users


def test_root_meta_rate_limit_headers(ghes: Server) -> None:
    with ghes.http() as http:
        root = validate(http.get("/api/v3"), "meta/root")
        assert root["repository_url"] == ghes.api("/repos/{owner}/{repo}")
        r = http.get("/api/v3/meta")
        meta = validate(r, "meta/get")
        assert meta["installed_version"] == "3.16.0"
        assert r.headers["x-github-enterprise-version"] == "3.16.0"
        assert r.headers.get_list("server") == ["GitHub.com"]  # no second uvicorn header
        assert r.headers["x-github-media-type"] == "github.v3; format=json"
        assert r.headers["x-github-request-id"]
        assert r.headers["x-ratelimit-limit"] == "5000"
        used = int(r.headers["x-ratelimit-used"])
        r2 = http.get("/api/v3/meta")
        assert int(r2.headers["x-ratelimit-used"]) == used + 1
        assert int(r2.headers["x-ratelimit-remaining"]) == 5000 - used - 1
        assert r.headers["x-oauth-scopes"] == "repo, workflow"
        rl = validate(http.get("/api/v3/rate_limit"), "rate-limit/get")
        assert rl["rate"]["used"] == used + 1 == rl["resources"]["core"]["used"]
    with ghes.http(token=None) as anon:
        r = anon.get("/api/v3/meta")
        assert r.headers["x-ratelimit-limit"] == "60"


def test_users_and_orgs(ghes: Server) -> None:
    with ghes.http() as http:
        me = validate(http.get("/api/v3/user"), "users/get-authenticated")
        assert me["login"] == "alice" and me["user_view_type"] == "private"
        assert me["email"] == "alice@acme.test" and me["name"] == "Alice Liddell"
        bob = validate(http.get("/api/v3/users/bob"), "users/get-by-username")
        assert bob["login"] == "bob" and bob["type"] == "User"
        org_as_user = validate(http.get("/api/v3/users/acme"), "users/get-by-username")
        assert org_as_user["type"] == "Organization"
        validate(http.get("/api/v3/users/nobody"), "users/get-by-username")
        org = validate(http.get("/api/v3/orgs/acme"), "orgs/get")
        assert org["login"] == "acme" and org["description"] == "The Acme organization"
        assert validate(http.get("/api/v3/orgs/alice"), "orgs/get")["message"] == "Not Found"
    with ghes.http(token=None) as anon:
        r = anon.get("/api/v3/user")
        body = validate(r, "users/get-authenticated")
        assert r.status_code == 401 and body["message"] == "Requires authentication"
    with ghes.http(token="unknown-token-xyz") as other:
        assert other.get("/api/v3/user").json()["login"] == "admin"  # default user
    basic = httpx.BasicAuth("bob", "whatever")
    with httpx.Client(base_url=ghes.url, auth=basic) as http:
        assert http.get("/api/v3/user").json()["login"] == "bob"


def test_identity_recorded_and_token_redacted(ghes: Server) -> None:
    seq = ghes.last_seq()
    with ghes.http(token=BOB_TOKEN) as http:
        http.get("/api/v3/repos/acme/app")
    ev = [e for e in ghes.events("ghes.api.request", after=seq)][-1]
    assert ev.data["operation_id"] == "repos/get" and ev.data["status"] == 200
    assert ev.data["identity"]["login"] == "bob"
    assert ev.data["identity"]["token"] == "<redacted>"
    assert BOB_TOKEN not in ev.to_json()


# ------------------------------------------------------------------------- repositories


def test_repo_get_list_and_visibility(ghes: Server) -> None:
    with ghes.http() as http:
        repo = validate(http.get("/api/v3/repos/acme/app"), "repos/get")
        assert repo["full_name"] == "acme/app" and repo["default_branch"] == "main"
        assert repo["clone_url"] == f"{ghes.url}/acme/app.git"
        assert repo["permissions"]["push"] is True
        assert repo["organization"]["login"] == "acme"
        assert repo["node_id"] == "MDEwOlJlcG9zaXRvcnkx"  # 010:Repository1
        same = validate(http.get("/api/v3/repos/ACME/App"), "repos/get")
        assert same["id"] == repo["id"]
        listed = validate(http.get("/api/v3/orgs/acme/repos?sort=full_name"), "repos/list-for-org")
        assert [r["name"] for r in listed] == ["app", "empty", "secret"]
        private = validate(http.get("/api/v3/orgs/acme/repos?type=private"), "repos/list-for-org")
        assert [r["name"] for r in private] == ["secret"]
    with ghes.http(token=None) as anon:
        assert validate(anon.get("/api/v3/repos/acme/secret"), "repos/get")["message"] == (
            "Not Found"
        )
        names = [r["name"] for r in anon.get("/api/v3/orgs/acme/repos").json()]
        assert "secret" not in names and "app" in names
        assert "permissions" not in anon.get("/api/v3/repos/acme/app").json()
    with ghes.http(token=BOB_TOKEN) as bob:  # not a member of acme
        assert bob.get("/api/v3/repos/acme/secret").status_code == 404


def test_pagination_link_headers(ghes: Server, admin) -> None:  # noqa: ANN001
    for i in range(5):
        admin.create_repo("acme", f"extra-{i}")
    with ghes.http() as http:
        url = "/api/v3/orgs/acme/repos?sort=full_name&per_page=3"
        first = http.get(url)
        validate(first, "repos/list-for-org")
        assert len(first.json()) == 3
        links = first.links
        assert set(links) == {"next", "last"}
        assert links["next"]["url"] == ghes.api("/orgs/acme/repos?sort=full_name&per_page=3&page=2")
        assert links["last"]["url"].endswith("page=3")
        assert first.headers["link"].index('rel="next"') < first.headers["link"].index('rel="last"')
        second = http.get(links["next"]["url"])
        assert set(second.links) == {"prev", "next", "last", "first"}
        third = http.get(links["last"]["url"])
        assert set(third.links) == {"prev", "first"}
        names = [r["name"] for p in (first, second, third) for r in p.json()]
        assert names == sorted(names) and len(names) == 8
        assert "link" not in http.get("/api/v3/orgs/acme/repos?per_page=100").headers


def test_create_update_delete_repo(ghes: Server) -> None:
    seq = ghes.last_seq()
    with ghes.http() as http:
        r = http.post("/api/v3/orgs/acme/repos",
                      json={"name": "svc", "private": True, "description": "d", "auto_init": True})
        repo = validate(r, "repos/create-in-org")
        assert r.status_code == 201 and r.headers["location"] == ghes.api("/repos/acme/svc")
        assert repo["private"] is True and repo["visibility"] == "private"
        dup = http.post("/api/v3/orgs/acme/repos", json={"name": "svc"})
        body = validate(dup, "repos/create-in-org")
        assert dup.status_code == 422 and body["errors"][0]["field"] == "name"
        assert validate(http.post("/api/v3/orgs/acme/repos", json={}), "repos/create-in-org")
        readme = http.get("/api/v3/repos/acme/svc/contents/README.md",
                          headers={"Accept": "application/vnd.github.raw+json"})
        assert readme.text == "# svc\nd\n"
        upd = http.patch("/api/v3/repos/acme/svc",
                         json={"description": "new", "private": False, "name": "svc2"})
        updated = validate(upd, "repos/update")
        assert updated["name"] == "svc2" and updated["description"] == "new"
        assert updated["visibility"] == "public"
        bad = http.patch("/api/v3/repos/acme/svc2", json={"default_branch": "nope"})
        assert validate(bad, "repos/update")["errors"][0]["field"] == "default_branch"
        mine = http.post("/api/v3/user/repos", json={"name": "scratch"})
        assert validate(mine, "repos/create-for-authenticated-user")["owner"]["login"] == "alice"
        assert validate(http.delete("/api/v3/repos/acme/svc2"), "repos/delete") is None
        assert http.get("/api/v3/repos/acme/svc2").status_code == 404
    kinds = [e.kind for e in ghes.events(after=seq) if e.kind.startswith("ghes.repo")]
    assert kinds[:1] == ["ghes.repo.created"] and "ghes.repo.deleted" in kinds
    assert ghes.entity("ghes/repos/acme/svc2") is None
    assert ghes.entity("ghes/repos/alice/scratch") is not None
    created = [e.kind for e in ghes.domain_events()]
    assert created[:3] == ["repository.created", "ref.created", "push"]


def test_writes_need_auth_and_membership(ghes: Server) -> None:
    with ghes.http(token=None) as anon:
        r = anon.post("/api/v3/orgs/acme/repos", json={"name": "x"})
        assert validate_error(r, "repos/create-in-org") and r.status_code == 401
        r = anon.put("/api/v3/repos/acme/app/contents/x", json={"message": "m", "content": ""})
        assert r.status_code == 401
        validate_error(r, "repos/create-or-update-file-contents")
    with ghes.http(token=BOB_TOKEN) as bob:
        r = bob.post("/api/v3/orgs/acme/repos", json={"name": "x"})
        assert validate(r, "repos/create-in-org") and r.status_code == 403


# ------------------------------------------------------------------- branches, commits


def test_branches_and_tags(ghes: Server, tmp_path: Path) -> None:
    main = seeded(ghes)
    with ghes.http() as http:
        branches = validate(http.get("/api/v3/repos/acme/app/branches"), "repos/list-branches")
        assert [(b["name"], b["commit"]["sha"]) for b in branches] == [
            ("develop", main), ("main", main)
        ]
        b = validate(http.get("/api/v3/repos/acme/app/branches/main"), "repos/get-branch")
        assert b["commit"]["sha"] == main and b["commit"]["commit"]["message"] == "Initial commit"
        missing = http.get("/api/v3/repos/acme/app/branches/nope")
        assert validate(missing, "repos/get-branch")["message"] == "Branch not found"
        http.post("/api/v3/repos/acme/app/git/refs",
                  json={"ref": "refs/heads/feature/slash", "sha": main})
        got = validate(http.get("/api/v3/repos/acme/app/branches/feature/slash"),
                       "repos/get-branch")
        assert got["name"] == "feature/slash"
        http.post("/api/v3/repos/acme/app/git/refs", json={"ref": "refs/tags/v1", "sha": main})
        tags = validate(http.get("/api/v3/repos/acme/app/tags"), "repos/list-tags")
        assert tags[0]["name"] == "v1" and tags[0]["commit"]["sha"] == main


def _push_commits(ghes: Server, tmp_path: Path, n: int = 3) -> list[str]:
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    shas = []
    for i in range(n):
        (work / "docs").mkdir(exist_ok=True)
        (work / "docs" / f"n{i}.md").write_text(f"note {i}\n" * (i + 1))
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", f"note {i}", cwd=work)
        shas.append(git("rev-parse", "HEAD", cwd=work).stdout.strip())
    (work / "README.md").write_text("changed\n")
    git("commit", "-q", "-am", "readme", cwd=work)
    shas.append(git("rev-parse", "HEAD", cwd=work).stdout.strip())
    git("push", "-q", "origin", "main", cwd=work)
    return shas


def test_list_and_get_commits(ghes: Server, tmp_path: Path) -> None:
    shas = _push_commits(ghes, tmp_path)
    with ghes.http() as http:
        listed = validate(http.get("/api/v3/repos/acme/app/commits?per_page=2"),
                          "repos/list-commits")
        assert [c["sha"] for c in listed] == [shas[3], shas[2]]
        r = http.get("/api/v3/repos/acme/app/commits?per_page=2&page=3")
        assert [c["sha"] for c in r.json()] == [seeded(ghes)]
        assert set(r.links) == {"prev", "first"}
        by_path = http.get("/api/v3/repos/acme/app/commits?path=README.md").json()
        assert [c["sha"] for c in by_path] == [shas[3], seeded(ghes)]
        since = http.get("/api/v3/repos/acme/app/commits?until=2026-01-02T00:00:00Z").json()
        assert [c["sha"] for c in since] == [seeded(ghes)]
        on_develop = http.get("/api/v3/repos/acme/app/commits?sha=develop").json()
        assert [c["sha"] for c in on_develop] == [seeded(ghes)]
        assert validate(http.get("/api/v3/repos/acme/empty/commits"),
                        "repos/list-commits")["message"] == "Git Repository is empty."
        one = validate(http.get(f"/api/v3/repos/acme/app/commits/{shas[3]}"), "repos/get-commit")
        assert one["files"][0]["filename"] == "README.md"
        assert one["files"][0]["status"] == "modified"
        assert one["stats"]["additions"] == 1 and one["stats"]["deletions"] == 3
        assert one["files"][0]["patch"].startswith("@@")
        assert one["parents"][0]["sha"] == shas[2]
        assert one["author"] is None  # pusher@acme.test is no configured user
        by_branch = validate(http.get("/api/v3/repos/acme/app/commits/main"), "repos/get-commit")
        assert by_branch["sha"] == shas[3]
        short = http.get(f"/api/v3/repos/acme/app/commits/{shas[0][:8]}").json()
        assert short["sha"] == shas[0] and short["files"][0]["status"] == "added"
        root = http.get(f"/api/v3/repos/acme/app/commits/{seeded(ghes)}").json()
        assert {f["filename"] for f in root["files"]} >= {"README.md", "scripts/run.sh"}
        sha_only = http.get("/api/v3/repos/acme/app/commits/main",
                            headers={"Accept": "application/vnd.github.sha"})
        assert sha_only.text == shas[3]
        diff = http.get("/api/v3/repos/acme/app/commits/main",
                        headers={"Accept": "application/vnd.github.diff"})
        assert diff.text.startswith("diff --git a/README.md b/README.md")
        bad = http.get("/api/v3/repos/acme/app/commits/does-not-exist")
        assert validate(bad, "repos/get-commit")["message"].startswith("No commit found")


def test_compare(ghes: Server, tmp_path: Path) -> None:
    shas = _push_commits(ghes, tmp_path, n=2)
    with ghes.http() as http:
        cmp = validate(http.get("/api/v3/repos/acme/app/compare/develop...main"),
                       "repos/compare-commits")
        assert cmp["status"] == "ahead" and cmp["ahead_by"] == 3 and cmp["behind_by"] == 0
        assert [c["sha"] for c in cmp["commits"]] == shas
        assert cmp["merge_base_commit"]["sha"] == seeded(ghes)
        assert {f["filename"] for f in cmp["files"]} == {"docs/n0.md", "docs/n1.md", "README.md"}
        back = validate(http.get("/api/v3/repos/acme/app/compare/main...develop"),
                        "repos/compare-commits")
        assert back["status"] == "behind" and back["behind_by"] == 3 and back["commits"] == []
        same = http.get("/api/v3/repos/acme/app/compare/main...main").json()
        assert same["status"] == "identical"
        missing = http.get("/api/v3/repos/acme/app/compare/main...nope")
        validate(missing, "repos/compare-commits")
        assert missing.status_code == 404


# ------------------------------------------------------------------------------ contents


def test_get_contents_media_types(ghes: Server) -> None:
    with ghes.http() as http:
        f = validate(http.get("/api/v3/repos/acme/app/contents/manifests/rollout.yaml"),
                     "repos/get-content")
        assert f["type"] == "file" and f["encoding"] == "base64"
        text = base64.b64decode(f["content"]).decode()
        assert "kind: Rollout" in text
        assert f["download_url"] == f"{ghes.url}/raw/acme/app/main/manifests/rollout.yaml"
        raw = http.get("/api/v3/repos/acme/app/contents/manifests/rollout.yaml",
                       headers={"Accept": "application/vnd.github.raw+json"})
        assert raw.status_code == 200 and raw.text == text
        assert raw.headers["x-github-media-type"] == "github.v3; param=raw; format=json"
        d = validate(http.get("/api/v3/repos/acme/app/contents/docs"), "repos/get-content")
        assert [(e["name"], e["type"]) for e in d] == [("deep", "dir"), ("guide.md", "file")]
        root = validate(http.get("/api/v3/repos/acme/app/contents"), "repos/get-content")
        assert {e["path"] for e in root} == {"README.md", "docs", "manifests", "scripts"}
        slash = http.get("/api/v3/repos/acme/app/contents/")
        assert validate(slash, "repos/get-content") == root
        develop = {"ref": "develop"}
        assert http.get("/api/v3/repos/acme/app/contents/", params=develop).json() \
            == http.get("/api/v3/repos/acme/app/contents", params=develop).json()
        obj = http.get("/api/v3/repos/acme/app/contents/docs",
                       headers={"Accept": "application/vnd.github.object"})
        tree = validate(obj, "repos/get-content", media="application/vnd.github.object")
        assert tree["type"] == "dir" and len(tree["entries"]) == 2
        obj_file = http.get("/api/v3/repos/acme/app/contents/README.md",
                            headers={"Accept": "application/vnd.github.object+json"})
        validate(obj_file, "repos/get-content", media="application/vnd.github.object")
        on_ref = http.get("/api/v3/repos/acme/app/contents/README.md?ref=develop").json()
        assert on_ref["url"].endswith("?ref=develop")
        missing = http.get("/api/v3/repos/acme/app/contents/nope.txt")
        assert validate(missing, "repos/get-content")["message"] == "Not Found"
        readme = validate(http.get("/api/v3/repos/acme/app/readme"), "repos/get-readme")
        assert readme["name"] == "README.md"


def test_etag_and_conditional_requests(ghes: Server) -> None:
    with ghes.http() as http:
        r = http.get("/api/v3/repos/acme/app/contents/README.md")
        etag = r.headers["etag"]
        assert etag.startswith('W/"')
        again = http.get("/api/v3/repos/acme/app/contents/README.md",
                         headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.content == b""
        validate(again, "repos/get-content")
        assert again.headers["etag"] == etag
        meta = http.get("/api/v3/meta")
        assert http.get("/api/v3/meta", headers={"If-None-Match": meta.headers["etag"]
                                                 .removeprefix("W/")}).status_code == 304
        head = http.head("/api/v3/repos/acme/app")
        assert head.status_code == 200 and head.content == b"" and head.headers["etag"]


def test_contents_write_visible_to_git(ghes: Server, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    seq = ghes.last_seq()
    with ghes.http() as http:
        r = http.put("/api/v3/repos/acme/app/contents/config/app.yaml",
                     json={"message": "add config",
                           "content": base64.b64encode(b"a: 1\n").decode()})
        created = validate(r, "repos/create-or-update-file-contents")
        assert r.status_code == 201 and created["content"]["path"] == "config/app.yaml"
        c1 = created["commit"]["sha"]
        assert created["commit"]["author"]["email"] == "alice@acme.test"
        blob = created["content"]["sha"]
        missing_sha = http.put("/api/v3/repos/acme/app/contents/config/app.yaml",
                               json={"message": "m", "content": base64.b64encode(b"x").decode()})
        assert validate(missing_sha, "repos/create-or-update-file-contents")["message"].endswith(
            "\"sha\" wasn't supplied."
        )
        wrong = http.put("/api/v3/repos/acme/app/contents/config/app.yaml",
                         json={"message": "m", "content": "eA==", "sha": "0" * 40})
        validate(wrong, "repos/create-or-update-file-contents")
        assert wrong.status_code == 409
        r2 = http.put("/api/v3/repos/acme/app/contents/config/app.yaml",
                      json={"message": "update config", "sha": blob, "branch": "main",
                            "content": base64.b64encode(b"a: 2\n").decode(),
                            "committer": {"name": "Bot", "email": "bot@acme.test",
                                          "date": "2026-02-03T04:05:06Z"}})
        updated = validate(r2, "repos/create-or-update-file-contents")
        assert r2.status_code == 200 and updated["commit"]["parents"][0]["sha"] == c1
        assert updated["commit"]["committer"] == {
            "name": "Bot", "email": "bot@acme.test", "date": "2026-02-03T04:05:06Z"
        }
        c2 = updated["commit"]["sha"]
        no_msg = http.put("/api/v3/repos/acme/app/contents/x.txt", json={"content": "eA=="})
        assert validate(no_msg, "repos/create-or-update-file-contents")
        assert no_msg.status_code == 422
        d = http.request("DELETE", "/api/v3/repos/acme/app/contents/README.md",
                         json={"message": "drop readme", "sha": "f" * 40})
        validate(d, "repos/delete-file")
        assert d.status_code == 409
        readme_sha = http.get("/api/v3/repos/acme/app/contents/README.md").json()["sha"]
        d = http.request("DELETE", "/api/v3/repos/acme/app/contents/README.md",
                         json={"message": "drop readme", "sha": readme_sha})
        deleted = validate(d, "repos/delete-file")
        assert deleted["content"] is None and deleted["commit"]["parents"][0]["sha"] == c2
        c3 = deleted["commit"]["sha"]
        gone = http.request("DELETE", "/api/v3/repos/acme/app/contents/README.md",
                            json={"message": "again", "sha": readme_sha})
        assert validate(gone, "repos/delete-file") and gone.status_code == 404
        on_empty = http.put("/api/v3/repos/acme/empty/contents/first.txt",
                            json={"message": "first", "content": "aGk="})
        assert validate(on_empty, "repos/create-or-update-file-contents")["commit"]["parents"] == []
        assert http.get("/api/v3/repos/acme/empty/branches").json()[0]["name"] == "main"
    git("pull", "-q", "--ff-only", cwd=work)
    assert git("rev-parse", "HEAD", cwd=work).stdout.strip() == c3
    assert (work / "config" / "app.yaml").read_text() == "a: 2\n"
    assert not (work / "README.md").exists()
    log = git("log", "--format=%s", "-3", cwd=work).stdout.split("\n")[:3]
    assert log == ["drop readme", "update config", "add config"]
    pushes = [p for p in ghes.domain_events("push") if p.repo.name == "app"]
    assert [(p.origin, p.after) for p in pushes] == [("rest", c1), ("rest", c2), ("rest", c3)]
    assert pushes[0].before == seeded(ghes) and pushes[1].before == c1
    journal = [e for e in ghes.events("ghes.push", after=seq) if e.data["repo"] == "acme/app"]
    assert [e.data["updates"][0]["after"] for e in journal] == [c1, c2, c3]


# ---------------------------------------------------------------------------- git data


def test_legacy_ref_reads(ghes: Server) -> None:
    """``GET git/refs...``: one object for an exact name, a list for a prefix, else 404."""
    main = seeded(ghes)
    R = "/api/v3/repos/acme/app/git"
    with ghes.http() as http:
        def names(path: str) -> list[str]:
            r = http.get(f"{R}/{path}")
            assert r.status_code == 200, r.text
            return [x["ref"] for x in r.json()]

        assert http.get(f"{R}/refs/tags").status_code == 404  # no tag yet
        for ref in ("refs/heads/feat", "refs/heads/feat-1", "refs/tags/v1"):
            assert http.post(f"{R}/refs", json={"ref": ref, "sha": main}).status_code == 201
        heads = ["refs/heads/develop", "refs/heads/feat", "refs/heads/feat-1", "refs/heads/main"]
        assert names("refs") == names("refs/") == [*heads, "refs/tags/v1"]
        assert names("refs/heads") == names("refs/heads/") == heads
        assert names("refs/tags") == ["refs/tags/v1"]
        assert names("refs/heads/fea") == ["refs/heads/feat", "refs/heads/feat-1"]
        assert http.get(f"{R}/refs/heads/fea").json() \
            == http.get(f"{R}/matching-refs/heads/fea").json()
        # an exact name wins over the longer names it is a prefix of
        exact = validate(http.get(f"{R}/refs/heads/feat"), "git/get-ref")
        assert exact == http.get(f"{R}/ref/heads/feat").json()
        missing = http.get(f"{R}/refs/heads/nope")
        assert validate(missing, "git/get-ref")["message"] == "Not Found"
        assert missing.status_code == 404
        first = http.get(f"{R}/refs", params={"per_page": 2})
        assert [x["ref"] for x in first.json()] == heads[:2]
        assert 'rel="next"' in first.headers["link"]
        # the current endpoint still takes exact names only
        assert http.get(f"{R}/ref/heads/fea").status_code == 404


def test_refs_crud(ghes: Server) -> None:
    main = seeded(ghes)
    R = "/api/v3/repos/acme/app/git"
    with ghes.http() as http:
        ref = validate(http.get(f"{R}/ref/heads/main"), "git/get-ref")
        assert ref == {
            "ref": "refs/heads/main",
            "node_id": ref["node_id"],
            "url": ghes.api("/repos/acme/app/git/refs/heads/main"),
            "object": {"sha": main, "type": "commit",
                       "url": ghes.api(f"/repos/acme/app/git/commits/{main}")},
        }
        assert validate(http.get(f"{R}/ref/heads/nope"), "git/get-ref")["message"] == "Not Found"
        r = http.post(f"{R}/refs", json={"ref": "refs/heads/feat-1", "sha": main})
        assert validate(r, "git/create-ref")["ref"] == "refs/heads/feat-1"
        assert r.status_code == 201 and r.headers["location"].endswith("/git/refs/heads/feat-1")
        for body, msg in [
            ({"ref": "refs/heads/feat-1", "sha": main}, "Reference already exists"),
            ({"ref": "heads/x", "sha": main}, "Reference name is invalid"),
            ({"ref": "refs/heads/y", "sha": "1" * 40}, "Object does not exist"),
        ]:
            bad = http.post(f"{R}/refs", json=body)
            assert validate(bad, "git/create-ref")["message"] == msg
        matching = validate(http.get(f"{R}/matching-refs/heads/feat"), "git/list-matching-refs")
        assert [m["ref"] for m in matching] == ["refs/heads/feat-1"]
        everything = http.get(f"{R}/matching-refs/").json()
        assert {m["ref"] for m in everything} == {
            "refs/heads/develop", "refs/heads/feat-1", "refs/heads/main"
        }
        tree = http.get(f"{R}/commits/{main}").json()["tree"]["sha"]
        c = http.post(f"{R}/commits", json={"message": "child", "tree": tree, "parents": [main]})
        child = validate(c, "git/create-commit")["sha"]
        orphan = http.post(f"{R}/commits", json={"message": "orphan", "tree": tree}).json()["sha"]
        upd = http.patch(f"{R}/refs/heads/feat-1", json={"sha": child})
        assert validate(upd, "git/update-ref")["object"]["sha"] == child
        nff = http.patch(f"{R}/refs/heads/feat-1", json={"sha": orphan})
        assert validate(nff, "git/update-ref")["message"] == "Update is not a fast forward"
        forced = http.patch(f"{R}/refs/heads/feat-1", json={"sha": orphan, "force": True})
        assert validate(forced, "git/update-ref")["object"]["sha"] == orphan
        absent = http.patch(f"{R}/refs/heads/absent", json={"sha": main})
        assert validate(absent, "git/update-ref")["message"] == "Reference does not exist"
        assert validate(http.delete(f"{R}/refs/heads/feat-1"), "git/delete-ref") is None
        again = http.delete(f"{R}/refs/heads/feat-1")
        assert again.status_code == 422
        validate(again, "git/delete-ref")
    kinds = [(e.kind, getattr(e, "forced", None)) for e in ghes.domain_events()
             if e.kind != "check_suite"]  # suites requested by pushes: see test_checks
    assert kinds == [
        ("ref.created", None), ("push", False),
        ("push", False),
        ("push", True),
        ("ref.deleted", None), ("push", False),
    ]


def test_git_objects(ghes: Server) -> None:
    main = seeded(ghes)
    R = "/api/v3/repos/acme/app/git"
    with ghes.http() as http:
        commit = validate(http.get(f"{R}/commits/{main}"), "git/get-commit")
        assert commit["author"] == {"name": "Mockyard Seed", "email": "seed@mockyard.invalid",
                                    "date": "2026-01-01T00:00:00Z"}
        assert commit["message"] == "Initial commit" and commit["parents"] == []
        assert validate(http.get(f"{R}/commits/{'a' * 40}"), "git/get-commit")["message"] == (
            "Not Found"
        )
        top = validate(http.get(f"{R}/trees/{commit['tree']['sha']}"), "git/get-tree")
        assert {e["path"] for e in top["tree"]} == {"README.md", "docs", "manifests", "scripts"}
        rec = validate(http.get(f"{R}/trees/main?recursive=1"), "git/get-tree")
        paths = {e["path"]: e for e in rec["tree"]}
        assert paths["docs/deep/nested.txt"]["type"] == "blob"
        assert paths["docs/deep"]["type"] == "tree"
        assert paths["scripts/run.sh"]["mode"] == "100755"
        assert rec["truncated"] is False
        blob_sha = paths["docs/guide.md"]["sha"]
        blob = validate(http.get(f"{R}/blobs/{blob_sha}"), "git/get-blob")
        assert base64.b64decode(blob["content"]) == b"Guide\n" and blob["size"] == 6
        raw = http.get(f"{R}/blobs/{blob_sha}", headers={"Accept": "application/vnd.github.raw"})
        assert raw.content == b"Guide\n"
        assert http.get(f"{R}/blobs/xyz").status_code == 422
        b = http.post(f"{R}/blobs", json={"content": "hello\n", "encoding": "utf-8"})
        new_blob = validate(b, "git/create-blob")
        assert b.status_code == 201
        assert new_blob["sha"] == "ce013625030ba8dba906f756967f9e9ca394464a"  # git hash-object
        b64 = http.post(f"{R}/blobs", json={"content": base64.b64encode(b"\x00\x01").decode(),
                                            "encoding": "base64"})
        assert validate(b64, "git/create-blob")["sha"]
        bad_enc = http.post(f"{R}/blobs", json={"content": "x", "encoding": "latin1"})
        assert bad_enc.status_code == 422
        assert validate(bad_enc, "git/create-blob")["errors"][0]["field"] == "encoding"
        t = http.post(f"{R}/trees", json={
            "base_tree": commit["tree"]["sha"],
            "tree": [
                {"path": "new/hello.txt", "mode": "100644", "type": "blob",
                 "sha": new_blob["sha"]},
                {"path": "inline.txt", "mode": "100644", "type": "blob", "content": "inline\n"},
                {"path": "README.md", "mode": "100644", "type": "blob", "sha": None},
                {"path": "copy-of-docs", "mode": "040000", "type": "tree",
                 "sha": paths["docs"]["sha"]},
            ],
        })
        tree = validate(t, "git/create-tree")
        names = {e["path"] for e in tree["tree"]}
        assert names == {"copy-of-docs", "docs", "inline.txt", "manifests", "new", "scripts"}
        bad_tree = http.post(f"{R}/trees", json={"tree": [{"path": "x", "mode": "100644",
                                                           "type": "blob", "sha": "1" * 40}]})
        assert validate(bad_tree, "git/create-tree") and bad_tree.status_code == 422
        c = http.post(f"{R}/commits", json={
            "message": "made by API", "tree": tree["sha"], "parents": [main],
            "author": {"name": "A", "email": "a@x.test", "date": "2026-03-01T00:00:00Z"},
        })
        made = validate(c, "git/create-commit")
        assert made["author"]["date"] == "2026-03-01T00:00:00Z"
        assert made["committer"]["name"] == "A"
        bad = http.post(f"{R}/commits", json={"message": "x", "tree": "2" * 40})
        assert validate(bad, "git/create-commit")["message"] == "Tree SHA does not exist"


def test_annotated_tag_object(ghes: Server, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    git("tag", "-a", "v2", "-m", "release two", cwd=work)
    git("push", "-q", "origin", "v2", cwd=work)
    tag_sha = git("rev-parse", "v2", cwd=work).stdout.strip()
    with ghes.http() as http:
        ref = http.get("/api/v3/repos/acme/app/git/ref/tags/v2").json()
        assert ref["object"] == {"sha": tag_sha, "type": "tag",
                                 "url": ghes.api(f"/repos/acme/app/git/tags/{tag_sha}")}
        tag = http.get(f"/api/v3/repos/acme/app/git/tags/{tag_sha}")
        assert tag.status_code == 200
        body = validate(tag, "git/get-tag")
        assert body["tag"] == "v2" and body["object"]["sha"] == seeded(ghes)
        assert body["message"] == "release two\n" and body["tagger"]["name"] == "Test Pusher"


# ------------------------------------------------------------------- errors and gaps


def test_unimplemented_operation_501(ghes: Server) -> None:
    seq = ghes.last_seq()
    with ghes.http() as http:
        r = http.get("/api/v3/repos/acme/app/commits/main/branches-where-head")
        assert r.status_code == 501
        body = r.json()
        assert "repos/list-branches-for-head-commit" in body["message"]
        assert body["status"] == "501"
        assert body["documentation_url"].startswith("https://docs.github.com/enterprise-server@3.16")
        http.get("/api/v3/repos/acme/app/pulls/1/comments")
        http.get("/api/v3/repos/acme/app/commits/main/branches-where-head")
        unknown = http.get("/api/v3/definitely/not/a/route")
        assert unknown.status_code == 404 and unknown.json()["message"] == "Not Found"
        wrong_method = http.post("/api/v3/meta")
        assert wrong_method.status_code == 404
    first = ghes.entity("ghes/unimplemented/1")
    assert first is not None
    assert first["operation_id"] == "repos/list-branches-for-head-commit" and first["count"] == 2
    second = ghes.entity("ghes/unimplemented/2")
    assert second is not None and second["operation_id"] == "pulls/list-review-comments"
    events = ghes.events("ghes.api.unimplemented", after=seq)
    assert len(events) == 3
    req = [e for e in ghes.events("ghes.api.request", after=seq) if e.data["status"] == 501]
    assert req[0].data["unimplemented"] == 1


def test_error_shapes(ghes: Server) -> None:
    with ghes.http() as http:
        r = http.get("/api/v3/repos/acme/nope")
        assert r.json() == {
            "message": "Not Found",
            "documentation_url": "https://docs.github.com/enterprise-server@3.16/rest/repos/repos#get-a-repository",
            "status": "404",
        }
        bad_json = http.post("/api/v3/orgs/acme/repos", content=b"{nope",
                             headers={"Content-Type": "application/json"})
        assert bad_json.status_code == 400 and bad_json.json()["message"] == (
            "Problems parsing JSON"
        )


def test_raw_file_urls(ghes: Server) -> None:
    with ghes.http(token=None) as anon:
        r = anon.get("/raw/acme/app/main/manifests/rollout.yaml")
        assert r.status_code == 200 and "kind: Rollout" in r.text
        assert r.headers["content-type"].startswith("text/plain")
        r2 = anon.get("/acme/app/raw/develop/README.md")
        assert r2.status_code == 200 and r2.text.startswith("# app")
        assert anon.get(f"/raw/acme/app/{seeded(ghes)}/README.md").status_code == 200
        assert anon.get("/raw/acme/secret/main/SECRET.md").status_code == 404
        assert anon.get("/raw/acme/app/main/missing.txt").status_code == 404
    with ghes.http(token=ADMIN_TOKEN) as http:
        assert http.get("/raw/acme/secret/main/SECRET.md").text == "top secret\n"
        http.post("/api/v3/repos/acme/app/git/refs",
                  json={"ref": "refs/heads/rel/v1", "sha": seeded(ghes)})
        assert http.get("/raw/acme/app/rel/v1/docs/guide.md").text == "Guide\n"
    with ghes.http(token=None) as anon:
        assert anon.get(f"/raw/acme/secret/main/SECRET.md?token={ALICE_TOKEN}").status_code == 200


def test_contents_edge_cases(ghes: Server, tmp_path: Path) -> None:
    """Behaviours the description spells out for repos/get-content and friends."""
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    (work / "link-to-guide").symlink_to("docs/guide.md")
    (work / "dangling").symlink_to("../outside")
    big = b"x" * (1024 * 1024 + 10)
    (work / "big.bin").write_bytes(big)
    main = seeded(ghes)
    (work / ".gitmodules").write_text(
        '[submodule "vendor/sub"]\n\tpath = vendor/sub\n\turl = https://example.test/sub.git\n'
    )
    git("add", "-A", cwd=work)
    git("update-index", "--add", "--cacheinfo", f"160000,{main},vendor/sub", cwd=work)
    git("commit", "-q", "-m", "edge cases", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)
    C = "/api/v3/repos/acme/app/contents"
    with ghes.http() as http:
        followed = validate(http.get(f"{C}/link-to-guide"), "repos/get-content")
        assert followed["type"] == "file" and followed["path"] == "docs/guide.md"
        link = validate(http.get(f"{C}/dangling"), "repos/get-content")
        assert link["type"] == "symlink" and link["target"] == "../outside"
        sub = validate(http.get(f"{C}/vendor/sub"), "repos/get-content")
        assert sub["type"] == "submodule"
        assert sub["submodule_git_url"] == "https://example.test/sub.git"
        listing = validate(http.get(f"{C}/vendor"), "repos/get-content")
        assert listing[0]["type"] == "file"  # submodules are "file" in listings
        too_big = http.get(f"{C}/big.bin")
        assert too_big.status_code == 403
        assert validate(too_big, "repos/get-content")["errors"][0]["code"] == "too_large"
        obj = http.get(f"{C}/big.bin", headers={"Accept": "application/vnd.github.object"})
        body = validate(obj, "repos/get-content", media="application/vnd.github.object")
        assert body["encoding"] == "none" and body["content"] == ""
        raw = http.get(f"{C}/big.bin", headers={"Accept": "application/vnd.github.raw"})
        assert raw.content == big
        empty = http.post("/api/v3/repos/acme/empty/git/refs",
                          json={"ref": "refs/heads/x", "sha": main})
        assert validate(empty, "git/create-ref")["message"] == "Git Repository is empty."
        bad_delete = http.post("/api/v3/repos/acme/app/git/trees", json={
            "base_tree": main, "tree": [{"path": "nope.txt", "mode": "100644", "type": "blob",
                                         "sha": None}]})
        assert validate(bad_delete, "git/create-tree")["message"] == "Invalid tree info"
        paged = http.get("/api/v3/repos/acme/app/compare/develop...main?per_page=1")
        cmp = validate(paged, "repos/compare-commits")
        assert len(cmp["commits"]) == 1 and cmp["files"]
        assert "next" not in paged.links  # one new commit only
        commit = validate(http.get("/api/v3/repos/acme/app/commits/main"), "repos/get-commit")
        assert {f["filename"] for f in commit["files"]} >= {"big.bin", "link-to-guide"}
