"""Releases: CRUD, tags, drafts, latest, generated notes, `release` webhooks."""

from __future__ import annotations

from pathlib import Path

from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate, validate_error

from .conftest import BOB_TOKEN, Receiver, Server, git
from .test_pulls import branch_with_commits
from .test_webhooks import check

R = "/api/v3/repos/acme/app"


def test_release_lifecycle(ghes: Server, admin: GhesAdmin) -> None:
    main = admin.branch_sha("acme", "app", "main")
    with ghes.http() as http:
        none = http.get(f"{R}/releases/latest")
        assert none.status_code == 404
        validate(none, "repos/get-latest-release")
        made = http.post(f"{R}/releases", json={"tag_name": "v1.0.0", "name": "One",
                                                "body": "First", "target_commitish": main})
        rel = validate(made, "repos/create-release")
        assert made.status_code == 201 and made.headers["location"] == rel["url"]
        assert (rel["tag_name"], rel["draft"], rel["prerelease"]) == ("v1.0.0", False, False)
        assert rel["published_at"] and rel["author"]["login"] == "alice"
        assert rel["html_url"].endswith("/acme/app/releases/tag/v1.0.0")
        assert rel["upload_url"].endswith(
            f"/api/uploads/repos/acme/app/releases/{rel['id']}/assets{{?name,label}}")
        assert rel["created_at"] == "2026-01-01T00:00:00Z"  # the commit's date (seed)
        tag = validate(http.get(f"{R}/git/ref/tags/v1.0.0"), "git/get-ref")
        assert tag["object"] == {**tag["object"], "type": "commit", "sha": main}  # lightweight
        assert validate(http.get(f"{R}/releases/latest"), "repos/get-latest-release")[
            "id"] == rel["id"]
        by_tag = validate(http.get(f"{R}/releases/tags/v1.0.0"), "repos/get-release-by-tag")
        assert by_tag["id"] == rel["id"]
        got = validate(http.get(f"{R}/releases/{rel['id']}"), "repos/get-release")
        assert got["body"] == "First"
        dup = http.post(f"{R}/releases", json={"tag_name": "v1.0.0"})
        assert validate(dup, "repos/create-release")["errors"][0]["code"] == "already_exists"
        badref = http.post(f"{R}/releases", json={"tag_name": "v9", "target_commitish": "nope"})
        assert validate(badref, "repos/create-release")["errors"][0]["field"] == (
            "target_commitish")
        badtag = http.post(f"{R}/releases", json={"tag_name": "bad..tag"})
        assert validate(badtag, "repos/create-release")["errors"][0]["field"] == "tag_name"
        # a draft makes no tag and is hidden from readers without push access
        draft = validate(http.post(f"{R}/releases", json={
            "tag_name": "v1.1.0", "draft": True, "target_commitish": "develop"}),
            "repos/create-release")
        assert draft["draft"] and draft["published_at"] is None and draft["tarball_url"] is None
        assert http.get(f"{R}/git/ref/tags/v1.1.0").status_code == 404
        assert http.get(f"{R}/releases/tags/v1.1.0").status_code == 404
        assert [r["tag_name"] for r in validate(http.get(f"{R}/releases"),
                                                "repos/list-releases")] == ["v1.1.0", "v1.0.0"]
        with ghes.http(token=None) as anon:
            assert [r["tag_name"] for r in anon.get(f"{R}/releases").json()] == ["v1.0.0"]
            hidden = anon.get(f"{R}/releases/{draft['id']}")
            assert hidden.status_code == 404
            validate_error(hidden, "repos/get-release")
        # publishing the draft creates its tag at target_commitish and makes it latest
        pub = http.patch(f"{R}/releases/{draft['id']}", json={"draft": False, "body": "Two"})
        published = validate(pub, "repos/update-release")
        assert not published["draft"] and published["published_at"] and published["body"] == "Two"
        develop = admin.branch_sha("acme", "app", "develop")
        assert http.get(f"{R}/git/ref/tags/v1.1.0").json()["object"]["sha"] == develop
        assert http.get(f"{R}/releases/latest").json()["tag_name"] == "v1.1.0"
        # a pre-release is never latest; make_latest false keeps the latest; legacy picks
        pre = validate(http.post(f"{R}/releases", json={"tag_name": "v2.0.0-rc1",
                                                        "prerelease": True}),
                       "repos/create-release")
        assert pre["prerelease"]
        assert http.get(f"{R}/releases/latest").json()["tag_name"] == "v1.1.0"
        validate(http.patch(f"{R}/releases/{rel['id']}", json={"make_latest": "true"}),
                 "repos/update-release")
        assert http.get(f"{R}/releases/latest").json()["tag_name"] == "v1.0.0"
        http.post(f"{R}/releases", json={"tag_name": "v1.2.0", "make_latest": "false"})
        assert http.get(f"{R}/releases/latest").json()["tag_name"] == "v1.0.0"
        http.patch(f"{R}/releases/{rel['id']}", json={"make_latest": "legacy"})
        assert http.get(f"{R}/releases/latest").json()["tag_name"] == "v1.2.0"  # version
        bad = http.patch(f"{R}/releases/{rel['id']}", json={"make_latest": "maybe"})
        assert bad.status_code == 422
        validate_error(bad, "repos/update-release")
        # deleting keeps the tag
        gone = http.delete(f"{R}/releases/{pre['id']}")
        assert gone.status_code == 204
        validate(gone, "repos/delete-release")
        assert http.get(f"{R}/git/ref/tags/v2.0.0-rc1").status_code == 200
        missing = http.delete(f"{R}/releases/{pre['id']}")
        assert missing.status_code == 404
        validate(missing, "repos/delete-release")
        assert validate(http.get(f"{R}/releases", params={"per_page": 2}),
                        "repos/list-releases")[0]["tag_name"] == "v1.2.0"
    with ghes.http(token=BOB_TOKEN) as bob:  # any authenticated reader may write (assumed)
        assert bob.post(f"{R}/releases", json={"tag_name": "v0.0.1"}).status_code == 201
    state = ghes.entity(f"ghes/repos/acme/app/releases/{rel['id']}")
    assert state is not None and state["tag_name"] == "v1.0.0" and state["latest"] is False
    assert ghes.entity(f"ghes/repos/acme/app/releases/{pre['id']}") is None


def test_release_on_existing_annotated_tag(ghes: Server, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))
    git("tag", "-a", "v3.0.0", "-m", "annotated", cwd=work)
    git("push", "-q", "origin", "v3.0.0", cwd=work)
    with ghes.http() as http:
        rel = validate(http.post(f"{R}/releases", json={"tag_name": "v3.0.0",
                                                        "target_commitish": "develop"}),
                       "repos/create-release")
        assert rel["target_commitish"] == "develop"  # stored, unused: the tag exists
        ref = http.get(f"{R}/git/ref/tags/v3.0.0").json()
        assert ref["object"]["type"] == "tag"  # unchanged annotated tag


def test_generate_release_notes(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    with ghes.http() as http:
        http.post(f"{R}/releases", json={"tag_name": "v1.0.0"})
        branch_with_commits(ghes, tmp_path, "n1", {"n1.txt": "1\n"})
        branch_with_commits(ghes, tmp_path, "n2", {"n2.txt": "2\n"})
        a = admin.open_pr("acme", "app", head="n1", title="feat: one")["number"]
        b = admin.open_pr("acme", "app", head="n2", title="fix: two")["number"]
        admin.merge_pr("acme", "app", a, method="squash")
        admin.merge_pr("acme", "app", b, method="merge")
        notes = validate(http.post(f"{R}/releases/generate-notes", json={"tag_name": "v1.1.0"}),
                         "repos/generate-release-notes")
        web = f"{ghes.url}/acme/app"
        assert notes["name"] == "v1.1.0"
        assert notes["body"] == "\n".join([
            "## What's Changed",
            f"* feat: one by @admin in {web}/pull/{a}",
            f"* fix: two by @admin in {web}/pull/{b}",
            "",
            "## New Contributors",
            f"* @admin made their first contribution in {web}/pull/{a}",
            "",
            f"**Full Changelog**: {web}/compare/v1.0.0...v1.1.0",
        ])
        first = validate(http.post(f"{R}/releases/generate-notes", json={
            "tag_name": "v1.0.0"}), "repos/generate-release-notes")
        assert first["body"] == f"**Full Changelog**: {web}/commits/v1.0.0"
        since = http.post(f"{R}/releases/generate-notes",
                          json={"tag_name": "v1.1.0", "previous_tag_name": "nope"})
        assert since.status_code == 404
        validate(since, "repos/generate-release-notes")
        rel = validate(http.post(f"{R}/releases", json={
            "tag_name": "v1.1.0", "body": "Intro", "generate_release_notes": True}),
            "repos/create-release")
        assert rel["name"] == "v1.1.0" and rel["body"].startswith("Intro\n\n## What's Changed")


def test_release_webhooks(hooked: Server, receiver: Receiver) -> None:
    with hooked.http() as http:
        draft = http.post(f"{R}/releases", json={"tag_name": "v5.0.0", "draft": True}).json()
        http.patch(f"{R}/releases/{draft['id']}", json={"draft": False, "name": "Five"})
        http.patch(f"{R}/releases/{draft['id']}", json={"prerelease": True})
        http.patch(f"{R}/releases/{draft['id']}", json={"prerelease": False})
        http.patch(f"{R}/releases/{draft['id']}", json={"draft": True})
        http.delete(f"{R}/releases/{draft['id']}")
        http.post(f"{R}/releases", json={"tag_name": "v6.0.0"})
    want = ["created", "edited", "published", "released", "prereleased", "released",
            "unpublished", "deleted", "created", "published", "released"]
    hooks = receiver.wait("release", path="/ok/ci", count=len(want))
    assert [h.action for h in hooks] == want
    for h in hooks:
        check(h, f"release-{h.action}")
    assert hooks[1].payload["changes"] == {"name": {"from": ""}}
    assert hooks[-1].payload["release"]["tag_name"] == "v6.0.0"
    # the published v6.0.0 created its tag: create + push like any REST ref create
    created = receiver.wait("create", path="/ok/ci", count=2)
    assert [h.payload["ref"] for h in created] == ["v5.0.0", "v6.0.0"]
    assert not receiver.matching("release", path="/ok/ent")  # not subscribed


def test_admin_client_helpers(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    w = branch_with_commits(ghes, tmp_path, "helper", {"h.txt": "h\n"})
    n = admin.open_pr("acme", "app", head="helper")["number"]
    assert admin.create_label("acme", "app", "ship it", color="00ff00")["name"] == "ship it"
    assert [lb["name"] for lb in admin.add_labels("acme", "app", n, ["ship it", "x"])] == [
        "ship it", "x"]
    assert [lb["name"] for lb in admin.remove_label("acme", "app", n, "ship it")] == ["x"]
    sha = git("rev-parse", "HEAD", cwd=w).stdout.strip()
    assert [p["number"] for p in admin.commit_pulls("acme", "app", sha)] == [n]
    admin.commit_files("acme", "app", {"z.txt": "z\n"}, message="main moves")
    assert admin.update_branch("acme", "app", n, expected_head_sha=sha)["message"]
    assert admin.release_by_tag("acme", "app", "v8") is None
    assert admin.create_release("acme", "app", "v8", name="Eight")["name"] == "Eight"
    assert admin.release_by_tag("acme", "app", "v8")["tag_name"] == "v8"  # type: ignore[index]


def test_reset_clears_releases_labels_and_pending_branch_updates(
        ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "pending", {"p.txt": "p\n"})
    n = admin.open_pr("acme", "app", head="pending", title="Pending")["number"]
    admin.commit_files("acme", "app", {"moved.txt": "m\n"}, message="main moves")
    pulls = ghes.emulator.service.config.pulls
    with ghes.http() as http:
        http.post(f"{R}/releases", json={"tag_name": "v7.0.0"})
        http.post(f"{R}/issues/{n}/labels", json=["keep-me"])
        pulls.update_branch_delay = 0.3
        try:
            assert http.put(f"{R}/pulls/{n}/update-branch").status_code == 202
            admin.reset()
        finally:
            pulls.update_branch_delay = 0.0
        assert ghes.emulator.service.branch_updates._tasks == set()
        assert http.get(f"{R}/releases").json() == []
        assert http.get(f"{R}/labels/keep-me").status_code == 404
        assert http.get(f"{R}/git/ref/tags/v7.0.0").status_code == 404
