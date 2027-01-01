"""Real ``git`` against the emulator's smart HTTP transport."""

from __future__ import annotations

import gzip
import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from mockyard_emulators.ghes import Push, RefCreated, RefDeleted

from .conftest import BOB_TOKEN, Server, git

ZERO = "0" * 40


def clone(ghes: Server, tmp_path: Path, name: str = "w", **kw: str) -> Path:
    dest = tmp_path / name
    git("clone", "-q", ghes.remote(**kw), str(dest))
    return dest


def commit(work: Path, path: str, content: str | bytes, message: str) -> str:
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)
    git("add", path, cwd=work)
    git("commit", "-q", "-m", message, cwd=work)
    return git("rev-parse", "HEAD", cwd=work).stdout.strip()


def head(work: Path, rev: str = "HEAD") -> str:
    return git("rev-parse", rev, cwd=work).stdout.strip()


def test_clone_matches_seed(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    assert (work / "README.md").read_text().startswith("# app")
    assert os.access(work / "scripts" / "run.sh", os.X_OK)
    seeded = ghes.emulator.service.seeded_shas["acme/app"]
    assert head(work) == seeded["refs/heads/main"]
    remote_heads = git("ls-remote", "--heads", ghes.remote(), cwd=work).stdout
    assert "refs/heads/develop" in remote_heads
    assert git("log", "--format=%an <%ae> %at", "-1", cwd=work).stdout.strip() == (
        "Mockyard Seed <seed@mockyard.invalid> 1767225600"
    )


def test_clone_without_dot_git_suffix(ghes: Server, tmp_path: Path) -> None:
    dest = tmp_path / "nogit"
    git("clone", "-q", ghes.remote(suffix=""), str(dest))
    assert (dest / "README.md").exists()


def test_shallow_clone_and_fetch(ghes: Server, tmp_path: Path) -> None:
    src = clone(ghes, tmp_path, "src")
    for i in range(3):
        commit(src, f"f{i}.txt", f"{i}\n", f"commit {i}")
    git("push", "-q", "origin", "main", cwd=src)
    shallow = tmp_path / "shallow"
    git("clone", "-q", "--depth", "1", ghes.remote(), str(shallow))
    assert git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "1"
    assert (shallow / ".git" / "shallow").exists()
    new = commit(src, "later.txt", "x\n", "later")
    git("push", "-q", "origin", "main", cwd=src)
    git("fetch", "-q", "origin", cwd=shallow)
    assert head(shallow, "origin/main") == new


@pytest.mark.parametrize("version", ["0", "2"])
def test_protocol_versions(ghes: Server, tmp_path: Path, version: str) -> None:
    dest = tmp_path / f"v{version}"
    git("-c", f"protocol.version={version}", "clone", "-q", ghes.remote(), str(dest))
    git("-c", f"protocol.version={version}", "fetch", "-q", "origin", cwd=dest)
    reqs = [e.data for e in ghes.events("ghes.git.request") if e.data["service"] == "upload-pack"]
    assert reqs and all(r["protocol"] == f"v{version}" for r in reqs[-2:])


def test_push_new_branch_events(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    base = head(work)
    git("checkout", "-q", "-b", "feature/x", cwd=work)
    c1 = commit(work, "a.txt", "a\n", "add a")
    c2 = commit(work, "b.txt", "b\n", "add b")
    seq = ghes.last_seq()
    git("push", "-q", "origin", "feature/x", cwd=work)
    pushes = ghes.domain_events("push")
    assert len(pushes) == 1
    p = pushes[0]
    assert isinstance(p, Push)
    assert (p.ref, p.before, p.after, p.created, p.deleted, p.forced) == (
        "refs/heads/feature/x", ZERO, c2, True, False, False
    )
    assert [c.sha for c in p.commits] == [c1, c2]
    assert p.commits[0].added == ("a.txt",)
    assert p.actor.login == "alice" and p.origin == "git"
    created = ghes.domain_events("ref.created")
    assert isinstance(created[0], RefCreated) and created[0].sha == c2
    journal = ghes.events("ghes.push", after=seq)
    assert len(journal) == 1
    update = journal[0].data["updates"][0]
    assert update["before"] == ZERO and update["after"] == c2 and update["created"]
    assert journal[0].data["pusher"]["login"] == "alice"
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None
    assert state["branches"]["feature/x"] == {"sha": c2, "subject": "add b"}
    assert state["refs"]["refs/heads/main"] == base


def test_push_identity_from_basic_username(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    commit(work, "bob.txt", "bob\n", "by bob")
    git("push", "-q", ghes.remote(user="bob", password="anything-goes"), "HEAD:refs/heads/b",
        cwd=work)
    p = ghes.domain_events("push")[0]
    assert p.actor.login == "bob" and p.actor.matched == "login"
    work2 = clone(ghes, tmp_path, "w2")
    commit(work2, "t.txt", "t\n", "by token")
    git("push", "-q", ghes.remote(user="x-access-token", password=BOB_TOKEN), "HEAD:refs/heads/t",
        cwd=work2)
    assert ghes.domain_events("push")[-1].actor.login == "bob"
    assert ghes.domain_events("push")[-1].actor.matched == "token"


def test_push_needs_credentials_challenge(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path, user=None)
    commit(work, "anon.txt", "x\n", "anon")
    res = git("push", ghes.remote(user=None), "HEAD:refs/heads/anon", cwd=work, check=False)
    assert res.returncode != 0
    denied = [e.data for e in ghes.events("ghes.git.request") if e.data["status"] == 401]
    assert denied and denied[-1]["service"] == "receive-pack"
    assert not ghes.domain_events("push")


def test_anonymous_clone_public_but_not_private(ghes: Server, tmp_path: Path) -> None:
    clone(ghes, tmp_path, "pub", user=None)
    res = git("clone", "-q", ghes.remote("acme/secret", user=None), str(tmp_path / "priv"),
              check=False)
    assert res.returncode != 0
    clone(ghes, tmp_path, "priv2", repo="acme/secret")
    assert (tmp_path / "priv2" / "SECRET.md").exists()


def test_large_push_over_one_mib(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    blob = os.urandom(3 * 1024 * 1024)
    sha = commit(work, "big.bin", blob, "big file")
    git("-c", "http.postBuffer=65536", "push", "-q", "origin", "HEAD:refs/heads/big", cwd=work)
    p = ghes.domain_events("push")[0]
    assert p.after == sha and p.commits[0].added == ("big.bin",)
    req = [e.data for e in ghes.events("ghes.git.request") if e.data["service"] == "receive-pack"
           and e.data["method"] == "POST"][-1]
    assert req["bytes_in"] > 3 * 1024 * 1024
    check = tmp_path / "check"
    git("clone", "-q", "--branch", "big", ghes.remote(), str(check))
    assert (check / "big.bin").read_bytes() == blob


def test_non_fast_forward_rejected_then_forced(ghes: Server, tmp_path: Path) -> None:
    a = clone(ghes, tmp_path, "a")
    b = clone(ghes, tmp_path, "b")
    base = head(a)
    first = commit(a, "a.txt", "a\n", "from a")
    git("push", "-q", "origin", "main", cwd=a)
    second = commit(b, "b.txt", "b\n", "from b")
    res = git("push", "origin", "main", cwd=b, check=False)
    assert res.returncode != 0 and "rejected" in res.stderr
    assert len(ghes.domain_events("push")) == 1
    git("push", "-q", "--force", "origin", "main", cwd=b)
    pushes = ghes.domain_events("push")
    assert len(pushes) == 2
    forced = pushes[1]
    assert (forced.before, forced.after, forced.forced) == (first, second, True)
    assert [c.sha for c in forced.commits] == [second]
    del base


def test_delete_ref(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    develop = ghes.emulator.service.seeded_shas["acme/app"]["refs/heads/develop"]
    git("push", "-q", "origin", "--delete", "develop", cwd=work)
    deleted = ghes.domain_events("ref.deleted")
    assert isinstance(deleted[0], RefDeleted) and deleted[0].sha == develop
    p = ghes.domain_events("push")[0]
    assert (p.before, p.after, p.deleted, p.commits) == (develop, ZERO, True, ())
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None and "develop" not in state["branches"]


def test_push_tag_and_multiple_refs(ghes: Server, tmp_path: Path) -> None:
    work = clone(ghes, tmp_path)
    c = commit(work, "x.txt", "x\n", "x")
    git("tag", "-a", "v1.0.0", "-m", "release", cwd=work)
    tag_obj = head(work, "v1.0.0")
    git("push", "-q", "origin", "main", "v1.0.0", cwd=work)
    refs = {p.ref: p for p in ghes.domain_events("push")}
    assert refs["refs/heads/main"].after == c
    assert refs["refs/tags/v1.0.0"].after == tag_obj and refs["refs/tags/v1.0.0"].created
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None and state["tags"]["v1.0.0"] == {"sha": tag_obj, "commit": c}


def test_concurrent_pushes_to_different_refs(ghes: Server, tmp_path: Path) -> None:
    works = [clone(ghes, tmp_path, f"c{i}") for i in range(2)]
    shas = [commit(w, f"c{i}.txt", f"{i}\n", f"concurrent {i}") for i, w in enumerate(works)]
    errors: list[BaseException] = []

    def push(i: int) -> None:
        try:
            git("push", "-q", "origin", f"HEAD:refs/heads/par-{i}", cwd=works[i])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=push, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    by_ref = {p.ref: p for p in ghes.domain_events("push")}
    for i in range(2):
        p = by_ref[f"refs/heads/par-{i}"]
        assert (p.before, p.after, p.created) == (ZERO, shas[i], True)
        assert [c.sha for c in p.commits] == [shas[i]]
    state = ghes.entity("ghes/repos/acme/app")
    assert state is not None and {"par-0", "par-1"} <= set(state["branches"])


def pkt(line: str) -> bytes:
    data = line.encode()
    return f"{len(data) + 4:04x}".encode() + data


def test_gzip_chunked_upload_pack_request(ghes: Server) -> None:
    """A gzip-encoded, chunked (no Content-Length) upload-pack request: the bridge passes the
    encoding to http-backend (which inflates) and streams the body until EOF."""
    sha = ghes.emulator.service.seeded_shas["acme/app"]["refs/heads/main"]
    body = gzip.compress(pkt(f"want {sha} no-progress\n") + b"0000" + pkt("done\n"))

    def chunks() -> Iterator[bytes]:
        for i in range(0, len(body), 7):
            yield body[i : i + 7]

    with ghes.http(token=None) as http:
        resp = http.post(
            "/acme/app.git/git-upload-pack",
            content=chunks(),
            headers={
                "Content-Type": "application/x-git-upload-pack-request",
                "Content-Encoding": "gzip",
                "Accept": "application/x-git-upload-pack-result",
            },
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/x-git-upload-pack-result"
    assert resp.content.startswith(b"0008NAK\n")
    assert b"PACK" in resp.content


def test_unknown_repository(ghes: Server, tmp_path: Path) -> None:
    res = git("clone", ghes.remote("acme/nope"), str(tmp_path / "nope"), check=False)
    assert res.returncode != 0 and "not found" in res.stderr.lower()
