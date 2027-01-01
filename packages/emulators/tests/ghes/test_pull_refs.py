"""Pull-request refs (``refs/pull/<n>/head`` and ``/merge``) over git smart HTTP and REST."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate

from .conftest import ADMIN_TOKEN, ALICE_TOKEN, Server, git
from .test_pulls import branch_with_commits, head

R = "/api/v3/repos/acme/app"


def remote_refs(ghes: Server, *args: str, repo: str = "acme/app") -> dict[str, str]:
    out = git(*args, "ls-remote", ghes.remote(repo)).stdout
    return {name: sha for sha, name in (line.split("\t") for line in out.splitlines())}


def pull_refs(ghes: Server, *args: str) -> dict[str, str]:
    return {k: v for k, v in remote_refs(ghes, *args).items() if k.startswith("refs/pull/")}


def merge_parents(work: Path, number: int = 1) -> list[str]:
    git("fetch", "-q", "origin", f"pull/{number}/merge", cwd=work)
    return git("log", "-1", "--format=%P", "FETCH_HEAD", cwd=work).stdout.split()


def test_head_and_merge_refs_advertised(ghes: Server, tmp_path: Path,
                                        admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "feature", {"a.txt": "a\n"})
    base = admin.branch_sha("acme", "app", "main")
    with ghes.http() as http:  # alice: the test merge's author
        pr = http.post(f"{R}/pulls", json={"title": "Add a", "head": "feature",
                                           "base": "main"}).json()
    assert pr["mergeable"] is True
    merge = pr["merge_commit_sha"]
    assert merge and merge not in (base, head(work))
    for version in ("0", "1", "2"):
        refs = pull_refs(ghes, "-c", f"protocol.version={version}")
        assert refs == {"refs/pull/1/head": head(work), "refs/pull/1/merge": merge}, version
    git("fetch", "-q", "origin", "pull/1/merge", cwd=work)
    shape = git("log", "-1", "--format=%P|%an <%ae>|%cn <%ce>|%B", "FETCH_HEAD",
                cwd=work).stdout.strip()
    assert shape == (f"{base} {head(work)}|Alice Liddell <alice@acme.test>"
                     f"|GitHub Enterprise <noreply@ghes.acme.test>"
                     f"|Merge {head(work)} into {base}")
    with ghes.http() as http:
        got = validate(http.get(f"{R}/git/ref/pull/1/head"), "git/get-ref")
        assert got["ref"] == "refs/pull/1/head" and got["object"]["sha"] == head(work)
        got = validate(http.get(f"{R}/git/ref/pull/1/merge"), "git/get-ref")
        assert got["object"]["sha"] == merge and got["object"]["type"] == "commit"
        listed = validate(http.get(f"{R}/git/matching-refs/pull/"), "git/list-matching-refs")
        assert [r["ref"] for r in listed] == ["refs/pull/1/head", "refs/pull/1/merge"]
        assert validate(http.get(f"{R}/pulls/1"), "pulls/get")["merge_commit_sha"] == merge
    # the repository entity lists branches and tags, not pull refs (derivable from the PR)
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None and not any(r.startswith("refs/pull/") for r in state["refs"])


def test_clone_skips_pull_refs_fetch_refspec_gets_them(ghes: Server, tmp_path: Path,
                                                      admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "f1", {"one.txt": "1\n"})
    branch_with_commits(ghes, tmp_path, "f2", {"two.txt": "2\n"})
    admin.open_pr("acme", "app", head="f1")
    admin.open_pr("acme", "app", head="f2")
    tips = {b: admin.branch_sha("acme", "app", b) for b in ("f1", "f2")}
    for version in ("0", "2"):
        clone = tmp_path / f"clone-v{version}"
        git("-c", f"protocol.version={version}", "clone", "-q", ghes.remote(), str(clone))
        names = git("for-each-ref", "--format=%(refname)", cwd=clone).stdout.split()
        assert not [n for n in names if "pull" in n], names
        git("-c", f"protocol.version={version}", "fetch", "-q", "origin",
            "+refs/pull/*/head:refs/remotes/origin/pr/*", cwd=clone)
        got = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin/pr",
                  cwd=clone).stdout.splitlines()
        assert got == [f"refs/remotes/origin/pr/1 {tips['f1']}",
                       f"refs/remotes/origin/pr/2 {tips['f2']}"]
    git("fetch", "-q", "origin", "pull/2/head", cwd=work)
    assert head(work, "FETCH_HEAD") == tips["f2"]


def test_pull_refs_are_read_only(ghes: Server, tmp_path: Path, admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "ro", {"ro.txt": "r\n"})
    admin.open_pr("acme", "app", head="ro")
    before = pull_refs(ghes)
    git("commit", "-q", "--allow-empty", "-m", "sneaky", cwd=work)
    push = git("push", "origin", "HEAD:refs/pull/1/head", cwd=work, check=False)
    assert push.returncode != 0
    assert "! [remote rejected] HEAD -> refs/pull/1/head (deny updating a hidden ref)" in (
        push.stderr)
    new = git("push", "origin", "HEAD:refs/pull/9/head", cwd=work, check=False)
    assert "(deny updating a hidden ref)" in new.stderr
    gone = git("push", "origin", ":refs/pull/1/merge", cwd=work, check=False)
    assert "(deny deleting a hidden ref)" in gone.stderr
    assert pull_refs(ghes) == before
    sha = before["refs/pull/1/head"]
    with ghes.http() as http:
        r = http.post(f"{R}/git/refs", json={"ref": "refs/pull/7/head", "sha": sha})
        assert validate(r, "git/create-ref")["message"] == "Reference update failed"
        r = http.patch(f"{R}/git/refs/pull/1/head", json={"sha": sha, "force": True})
        assert validate(r, "git/update-ref")["message"] == "Reference update failed"
        r = http.delete(f"{R}/git/refs/pull/1/merge")
        assert validate(r, "git/delete-ref")["message"] == "Reference update failed"
    assert pull_refs(ghes) == before
    assert not ghes.events("ghes.push")[-1:] or all(
        not u["ref"].startswith("refs/pull/")
        for e in ghes.events("ghes.push") for u in e.data["updates"])


def test_refs_follow_pushes_force_pushes_and_conflicts(ghes: Server, tmp_path: Path,
                                                      admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "track", {"t.txt": "1\n"})
    admin.open_pr("acme", "app", head="track")
    first = pull_refs(ghes)
    # a push to the head moves refs/pull/1/head at once (no fetch or PR read in between)
    (work / "t.txt").write_text("2\n")
    git("commit", "-q", "-am", "two", cwd=work)
    git("push", "-q", "origin", "track", cwd=work)
    with ghes.http() as http:
        assert http.get(f"{R}/git/ref/pull/1/head").json()["object"]["sha"] == head(work)
    refs = pull_refs(ghes)
    assert refs["refs/pull/1/head"] == head(work)
    assert refs["refs/pull/1/merge"] not in (first["refs/pull/1/merge"], None)
    # force-push the head to an unrelated commit
    git("reset", "-q", "--hard", "origin/main", cwd=work)
    (work / "t.txt").write_text("forced\n")
    git("add", "t.txt", cwd=work)
    git("commit", "-q", "-m", "forced", cwd=work)
    git("push", "-q", "-f", "origin", "track", cwd=work)
    refs = pull_refs(ghes)
    assert refs["refs/pull/1/head"] == head(work)
    assert merge_parents(work) == [admin.branch_sha("acme", "app", "main"), head(work)]
    # a conflicting push to the base: no test merge, merge_commit_sha null
    other = tmp_path / "other"
    git("clone", "-q", ghes.remote(), str(other))
    (other / "t.txt").write_text("base side\n")
    git("add", "t.txt", cwd=other)
    git("commit", "-q", "-m", "conflict", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)
    assert set(pull_refs(ghes)) == {"refs/pull/1/head"}
    with ghes.http() as http:
        pr = validate(http.get(f"{R}/pulls/1"), "pulls/get")
        assert pr["mergeable"] is False and pr["merge_commit_sha"] is None
        assert http.get(f"{R}/git/ref/pull/1/merge").status_code == 404
    # resolving the conflict brings the merge ref back, read through the API first
    git("fetch", "-q", "origin", cwd=work)
    git("merge", "-q", "-X", "ours", "-m", "resolve", "origin/main", cwd=work)
    git("push", "-q", "origin", "track", cwd=work)
    with ghes.http() as http:
        pr = http.get(f"{R}/pulls/1").json()
        assert pr["mergeable"] is True
        ref = http.get(f"{R}/git/ref/pull/1/merge").json()
        assert ref["object"]["sha"] == pr["merge_commit_sha"]
    assert pull_refs(ghes)["refs/pull/1/merge"] == pr["merge_commit_sha"]


def test_refs_kept_after_close_merge_and_branch_deletion(ghes: Server, tmp_path: Path,
                                                        admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "keep", {"k.txt": "k\n"})
    branch_with_commits(ghes, tmp_path, "done", {"d.txt": "d\n"})
    admin.open_pr("acme", "app", head="keep")
    admin.open_pr("acme", "app", head="done")
    keep_head = admin.branch_sha("acme", "app", "keep")
    done_head = admin.branch_sha("acme", "app", "done")
    before = pull_refs(ghes)
    with ghes.http() as http:
        http.patch(f"{R}/pulls/1", json={"state": "closed"})
        merged = http.put(f"{R}/pulls/2/merge", json={}).json()["sha"]
        assert http.get(f"{R}/pulls/2").json()["merge_commit_sha"] == merged
    git("push", "-q", "origin", "--delete", "keep", "done", cwd=work)
    # closed PRs do not follow their head branch: a re-created branch leaves the ref alone
    git("commit", "-q", "--allow-empty", "-m", "after close", cwd=work)
    git("push", "-q", "origin", "HEAD:refs/heads/keep", cwd=work)
    after = pull_refs(ghes)
    assert after == before  # merge refs stop updating; head refs stay at the last head
    assert after["refs/pull/1/head"] == keep_head and after["refs/pull/2/head"] == done_head
    assert after["refs/pull/2/merge"] != merged


def test_open_pr_head_deleted_then_restored(ghes: Server, tmp_path: Path,
                                            admin: GhesAdmin) -> None:
    work = branch_with_commits(ghes, tmp_path, "comeback", {"c.txt": "c\n"})
    admin.open_pr("acme", "app", head="comeback")
    old = head(work)
    git("push", "-q", "origin", "--delete", "comeback", cwd=work)
    assert pull_refs(ghes)["refs/pull/1/head"] == old
    git("commit", "-q", "--allow-empty", "-m", "back", cwd=work)
    git("push", "-q", "origin", "comeback", cwd=work)
    refs = pull_refs(ghes)
    assert refs["refs/pull/1/head"] == head(work) != old
    assert merge_parents(work)[1] == head(work)


def test_reset_and_repository_delete_drop_pull_refs(ghes: Server, tmp_path: Path,
                                                    admin: GhesAdmin) -> None:
    branch_with_commits(ghes, tmp_path, "temp", {"x.txt": "x\n"})
    admin.open_pr("acme", "app", head="temp")
    assert set(pull_refs(ghes)) == {"refs/pull/1/head", "refs/pull/1/merge"}
    admin.reset()
    assert pull_refs(ghes) == {}
    # numbering starts again at 1 and the new PR's refs replace nothing old
    branch_with_commits(ghes, tmp_path, "temp2", {"y.txt": "y\n"}, name="w2")
    assert admin.open_pr("acme", "app", head="temp2")["number"] == 1
    assert pull_refs(ghes)["refs/pull/1/head"] == admin.branch_sha("acme", "app", "temp2")
    with ghes.http(token=ADMIN_TOKEN) as http:
        assert http.delete(R).status_code == 204
        r = http.post("/api/v3/orgs/acme/repos", json={"name": "app", "auto_init": True})
        assert r.status_code == 201
    assert pull_refs(ghes) == {}


@pytest.fixture
def bundle_server(tmp_path: Path) -> Iterator[Server]:
    """A repository seeded from a bundle that itself carries ``refs/pull/*``."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    src = tmp_path / "src"
    git("init", "-q", "-b", "main", str(src))
    git("commit", "-q", "--allow-empty", "-m", "root", cwd=src)
    git("branch", "feature", cwd=src)
    git("commit", "-q", "--allow-empty", "-m", "on main", cwd=src)
    git("checkout", "-q", "feature", cwd=src)
    git("commit", "-q", "--allow-empty", "-m", "on feature", cwd=src)
    git("update-ref", "refs/pull/5/head", "feature", cwd=src)
    git("update-ref", "refs/pull/1/merge", "main", cwd=src)
    config = tmp_path / "config"
    (config / "ghes").mkdir(parents=True)
    git("bundle", "create", "-q", str(config / "ghes" / "src.bundle"), "--all", cwd=src)
    (config / "ghes.yaml").write_text(yaml.safe_dump({
        "users": [{"login": "admin", "site_admin": True, "tokens": [ADMIN_TOKEN]},
                  {"login": "alice", "tokens": [ALICE_TOKEN]}],
        "organizations": [{"login": "acme"}],
        "repositories": [{"owner": "acme", "name": "app", "seed_bundle": "src.bundle"}],
    }))
    runtime = ControlRuntime.create()
    data = tmp_path / "data"
    emulator = GhesEmulator(data_dir=data, sink=runtime.sink("ghes"), config_dir=config)
    srv = BackgroundGhes(build_local_app(runtime, emulator))
    with srv:
        yield Server(srv.url, srv.port, runtime, emulator, data)


def test_bundle_pull_refs_are_ignored(bundle_server: Server) -> None:
    ghes = bundle_server
    assert pull_refs(ghes) == {}
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        pr = admin.open_pr("acme", "app", head="feature")
        assert pr["number"] == 1
        assert set(pull_refs(ghes)) == {"refs/pull/1/head", "refs/pull/1/merge"}
        assert pull_refs(ghes)["refs/pull/1/head"] == pr["head"]["sha"]
        admin.reset()
    assert pull_refs(ghes) == {}
