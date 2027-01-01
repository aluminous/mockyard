"""Seeding from a git bundle, and the shared-object-store reset (alternates)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
from mockyard_emulators.ghes.client import GhesAdmin
from mockyard_emulators.ghes.config import parse_config
from mockyard_emulators.ghes.gitexec import isolated_env

from .conftest import ADMIN_TOKEN, ALICE_TOKEN, CONFIG, Server, git


def write_commit(work: Path, path: str, content: str, message: str) -> str:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(content)
    git("add", path, cwd=work)
    git("commit", "-q", "-m", message, cwd=work)
    return git("rev-parse", "HEAD", cwd=work).stdout.strip()


def make_source(work: Path) -> dict[str, str]:
    """main: 3 commits; dev: main~1 + 2 commits; v1 (lightweight) at main~2; v2 (annotated)
    at dev; plus refs the import must ignore. Returns the expected refs."""
    git("init", "-q", "-b", "main", str(work))
    write_commit(work, "README.md", "# hist\n", "first")
    write_commit(work, "src/a.txt", "a1\n", "second")
    write_commit(work, "src/a.txt", "a2\n", "third")
    git("tag", "v1", "HEAD~2", cwd=work)
    git("checkout", "-q", "-b", "dev", "HEAD~1", cwd=work)
    write_commit(work, "src/b.txt", "b1\n", "dev one")
    write_commit(work, "src/b.txt", "b2\n", "dev two")
    git("tag", "-a", "v2", "-m", "release two", cwd=work)
    git("update-ref", "refs/remotes/origin/stale", "main", cwd=work)
    git("update-ref", "refs/notes/commits", "main", cwd=work)
    git("checkout", "-q", "main", cwd=work)
    out = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags",
              cwd=work).stdout
    return dict(line.split(" ") for line in out.splitlines())


def bundle(work: Path, dest: Path, *refs: str) -> None:
    git("bundle", "create", "-q", str(dest), *(refs or ("--all",)), cwd=work)


def write_config(config: Path, extra: list[dict] | None = None) -> None:
    raw = {
        "users": [
            {"login": "admin", "site_admin": True, "tokens": [ADMIN_TOKEN]},
            {"login": "alice", "tokens": [ALICE_TOKEN]},
        ],
        "organizations": [{"login": "acme"}],
        "repositories": [
            {"owner": "acme", "name": "hist", "seed_bundle": "bundles/hist.bundle"},
            {"owner": "acme", "name": "app", "seed": "repos/acme/app", "branches": ["develop"]},
            *(extra or []),
        ],
    }
    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))


class Env:
    def __init__(self, server: Server, config: Path, source: Path, refs: dict[str, str]):
        self.server = server
        self.config = config
        self.source = source
        self.refs = refs

    @property
    def data(self) -> Path:
        return self.server.data_dir

    def live(self, name: str = "hist") -> Path:
        return self.data / "repos" / "acme" / f"{name}.git"

    def baseline(self) -> Path:
        dirs = list((self.data / "pristine").iterdir())
        assert len(dirs) == 1, dirs
        return dirs[0]


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Env]:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    base = tmp_path_factory.mktemp("bundle")
    source = base / "source"
    refs = make_source(source)
    config = base / "config"
    (config / "ghes" / "bundles").mkdir(parents=True)
    shutil.copytree(CONFIG / "ghes" / "repos" / "acme" / "app",
                    config / "ghes" / "repos" / "acme" / "app")
    bundle(source, config / "ghes" / "bundles" / "hist.bundle")
    write_config(config)
    data = base / "data"
    runtime = ControlRuntime.create()
    emulator = GhesEmulator(data_dir=data, sink=runtime.sink("ghes"), config_dir=config)
    srv = BackgroundGhes(build_local_app(runtime, emulator))
    handle = Server(srv.url, srv.port, runtime, emulator, data)
    emulator.events.subscribe(lambda e: handle.domain.append(e))
    with srv:
        yield Env(handle, config, source, refs)


@pytest.fixture
def benv(env: Env) -> Env:
    with GhesAdmin(env.server.url, token=ADMIN_TOKEN) as admin:
        admin.reset()
    env.server.domain.clear()
    return env


def remote_refs(server: Server, repo: str = "acme/hist") -> dict[str, str]:
    out = git("ls-remote", server.remote(repo)).stdout
    return {name: sha for sha, name in (line.split("\t") for line in out.splitlines())}


def tree_digest(root: Path) -> dict[str, tuple[str, int]]:
    """Every file under ``root``: sha256 and mtime (ns)."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = (hashlib.sha256(p.read_bytes()).hexdigest(),
                                             p.stat().st_mtime_ns)
    return out


def fresh_clone_objects(server: Server, dest: Path, repo: str = "acme/hist") -> set[str]:
    git("clone", "-q", "--mirror", server.remote(repo), str(dest))
    git("fsck", "--strict", "--no-dangling", cwd=dest)
    out = git("rev-list", "--all", "--objects", cwd=dest).stdout
    return {line.split(" ")[0] for line in out.splitlines()}


# ------------------------------------------------------------------------------- seeding


def test_bundle_seeds_branches_and_tags(benv: Env) -> None:
    svc = benv.server.emulator.service
    assert svc.seeded_shas["acme/hist"] == benv.refs
    assert set(benv.refs) == {"refs/heads/main", "refs/heads/dev", "refs/tags/v1",
                              "refs/tags/v2"}
    assert benv.refs["refs/heads/main"] != benv.refs["refs/heads/dev"]
    assert remote_refs(benv.server) == {"HEAD": benv.refs["refs/heads/main"], **benv.refs,
                                        "refs/tags/v2^{}": benv.refs["refs/heads/dev"]}
    state = benv.server.entity("ghes/repos/acme/hist")
    assert state is not None
    assert state["refs"] == benv.refs and state["default_branch"] == "main"
    assert state["branches"]["dev"] == {"sha": benv.refs["refs/heads/dev"], "subject": "dev two"}
    assert state["tags"]["v2"] == {"sha": benv.refs["refs/tags/v2"],
                                   "commit": benv.refs["refs/heads/dev"]}
    assert state["tags"]["v1"]["sha"] == state["tags"]["v1"]["commit"]


def test_bundle_clone_has_history(benv: Env, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", benv.server.remote("acme/hist"), str(work))
    assert git("log", "--oneline", cwd=work).stdout.count("\n") == 3
    assert git("log", "--oneline", "origin/dev", cwd=work).stdout.count("\n") == 4
    assert git("tag", cwd=work).stdout.split() == ["v1", "v2"]
    assert git("cat-file", "-t", "v2", cwd=work).stdout.strip() == "tag"
    assert (work / "src" / "a.txt").read_text() == "a2\n"
    for version in ("0", "2"):
        shallow = tmp_path / f"shallow{version}"
        git("-c", f"protocol.version={version}", "clone", "-q", "--depth", "1",
            "--branch", "dev", benv.server.remote("acme/hist"), str(shallow))
        assert git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "1"
        git("-c", f"protocol.version={version}", "fetch", "-q", "--unshallow", cwd=shallow)
        assert git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "4"


def test_bundle_rest_views(benv: Env) -> None:
    refs = benv.refs
    with benv.server.http() as http:
        R = "/api/v3/repos/acme/hist"
        assert sorted(b["name"] for b in http.get(f"{R}/branches").json()) == ["dev", "main"]
        tags = {t["name"]: t["commit"]["sha"] for t in http.get(f"{R}/tags").json()}
        assert tags == {"v1": refs["refs/tags/v1"], "v2": refs["refs/heads/dev"]}
        tag_ref = http.get(f"{R}/git/ref/tags/v2").json()
        assert tag_ref["object"] == {**tag_ref["object"], "type": "tag",
                                     "sha": refs["refs/tags/v2"]}
        tag = http.get(f"{R}/git/tags/{refs['refs/tags/v2']}").json()
        assert tag["tag"] == "v2" and tag["object"]["sha"] == refs["refs/heads/dev"]
        commits = http.get(f"{R}/commits", params={"sha": "dev"}).json()
        assert [c["commit"]["message"] for c in commits] == ["dev two", "dev one", "second",
                                                             "first"]
        content = http.get(f"{R}/contents/src/a.txt", params={"ref": "v1"})
        assert content.status_code == 404  # v1 is the first commit: no src/ yet
        content = http.get(f"{R}/contents/src/a.txt", params={"ref": "main"},
                           headers={"Accept": "application/vnd.github.raw"})
        assert content.text == "a2\n"
        raw = http.get("/raw/acme/hist/v2/src/b.txt")
        assert raw.status_code == 200 and raw.text == "b2\n"
        compare = http.get(f"{R}/compare/main...dev").json()
        assert compare["ahead_by"] == 2 and compare["behind_by"] == 1
        pr = http.post(f"{R}/pulls", json={"title": "dev", "head": "dev", "base": "main"})
        assert pr.status_code == 201, pr.text
        number = pr.json()["number"]
        assert http.get(f"{R}/pulls/{number}").json()["mergeable"] is True
        merged = http.put(f"{R}/pulls/{number}/merge", json={})
        assert merged.status_code == 200, merged.text


def test_push_to_bundle_repo_reports(benv: Env, tmp_path: Path) -> None:
    work = tmp_path / "w"
    git("clone", "-q", benv.server.remote("acme/hist"), str(work))
    sha = write_commit(work, "new.txt", "new\n", "pushed")
    git("push", "-q", "origin", "main", cwd=work)
    pushes = [e for e in benv.server.domain_events("push") if e.repo.name == "hist"]
    assert pushes and pushes[-1].after == sha and pushes[-1].before == benv.refs[
        "refs/heads/main"]
    assert [c.sha for c in pushes[-1].commits] == [sha]


# ---------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "repo, message",
    [
        ({"seed": "a", "seed_bundle": "b.bundle"}, "mutually exclusive"),
        ({"seed_bundle": "b.bundle", "seed_message": "x"}, "seed_message cannot be used"),
        ({"seed_bundle": "b.bundle", "branches": ["dev"]}, "branches cannot be used"),
        ({"seed_bundle": "../b.bundle"}, "seed_bundle must be a relative path"),
        ({"seed_bundle": "/abs/b.bundle"}, "seed_bundle must be a relative path"),
    ],
)
def test_seed_bundle_config_rules(repo: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_config({"repositories": [{"owner": "admin", "name": "r", **repo}]})


def run_reconcile(env: Env) -> dict:
    with GhesAdmin(env.server.url, token=ADMIN_TOKEN) as admin:
        return admin.reconcile()


def test_bad_bundles_are_rejected_and_keep_last_good(benv: Env, tmp_path: Path) -> None:
    env = benv
    ghes_dir = env.config / "ghes" / "bundles"
    before = dict(env.server.emulator.service.seeded_shas)
    baseline = env.baseline()
    cases = [
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles/missing.bundle"},
         "does not exist"),
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles/garbage.bundle"},
         "is not a git bundle"),
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles"}, "is not a file"),
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles/hist.bundle",
          "default_branch": "trunk"},
         r"default_branch 'trunk' is not a branch of seed bundle .*\(its branches: dev, main\)"),
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles/thin.bundle"},
         "prerequisite commits"),
        ({"owner": "acme", "name": "x", "seed_bundle": "bundles/corrupt.bundle"},
         "could not be imported"),
    ]
    (ghes_dir / "garbage.bundle").write_text("not a bundle\n")
    bundle(env.source, ghes_dir / "thin.bundle", "main~1..main")
    good = (ghes_dir / "hist.bundle").read_bytes()
    (ghes_dir / "corrupt.bundle").write_bytes(good[: len(good) - 40] + b"\0" * 40)
    try:
        for repo, message in cases:
            write_config(env.config, [repo])
            status = run_reconcile(env)["sections"]
            rejected = [s for s in status.values() if s["status"] == "rejected"]
            assert rejected, status
            assert "repository acme/x" in rejected[0]["error"]
            assert re.search(message, rejected[0]["error"]), rejected[0]["error"]
            assert env.server.emulator.service.seeded_shas == before
            assert env.server.emulator.service.store.get("acme", "x") is None
            assert env.baseline() == baseline  # the failed build left nothing behind
        rec = env.server.entity("config-status/ghes")
        assert rec is not None and "rejected" in str(rec["sections"])
    finally:
        for name in ("garbage", "thin", "corrupt"):
            (ghes_dir / f"{name}.bundle").unlink()
        write_config(env.config)
        status = run_reconcile(env)["sections"]
        assert all(s["status"] == "applied" for s in status.values()), status
    assert remote_refs(env.server)["refs/heads/main"] == env.refs["refs/heads/main"]


def test_changed_bundle_is_a_new_baseline(env: Env) -> None:
    old_baseline = env.baseline()
    path = env.config / "ghes" / "bundles" / "hist.bundle"
    original = path.read_bytes()
    git("checkout", "-q", "dev", cwd=env.source)
    new_dev = write_commit(env.source, "src/c.txt", "c\n", "dev three")
    git("checkout", "-q", "main", cwd=env.source)
    try:
        bundle(env.source, path, "main", "dev", "v2")  # named refs; v1 left out
        status = run_reconcile(env)["sections"]
        assert all(s["status"] == "applied" for s in status.values()), status
        seeded = env.server.emulator.service.seeded_shas["acme/hist"]
        assert seeded == {"refs/heads/main": env.refs["refs/heads/main"],
                          "refs/heads/dev": new_dev, "refs/tags/v2": env.refs["refs/tags/v2"]}
        state = env.server.entity("ghes/repos/acme/hist")
        assert state is not None and state["refs"] == seeded
        assert env.baseline() != old_baseline and not old_baseline.exists()
        assert {k: v for k, v in remote_refs(env.server).items() if k != "HEAD"} == {
            **seeded, "refs/tags/v2^{}": env.refs["refs/heads/dev"]}
    finally:
        path.write_bytes(original)
        git("checkout", "-q", "dev", cwd=env.source)
        git("reset", "-q", "--hard", "HEAD~1", cwd=env.source)
        git("checkout", "-q", "main", cwd=env.source)
        run_reconcile(env)
    assert env.server.emulator.service.seeded_shas["acme/hist"] == env.refs


def test_bundle_seed_function(tmp_path: Path, env: Env) -> None:
    """The entry point for other seed sources: any bundle path, any empty bare repository."""
    from mockyard_emulators.ghes.gitexec import GitBinary
    from mockyard_emulators.ghes.repos import seed_from_bundle

    target = tmp_path / "t.git"
    git("init", "-q", "--bare", "-b", "dev", str(target))
    refs = asyncio.run(seed_from_bundle(GitBinary.locate(), target,
                                        env.config / "ghes" / "bundles" / "hist.bundle",
                                        default_branch="dev"))
    assert refs == env.refs
    assert git("symbolic-ref", "HEAD", cwd=target).stdout.strip() == "refs/heads/dev"
    assert not (target / "FETCH_HEAD").exists()


# --------------------------------------------------------------------------------- reset


def live_git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", f"--git-dir={path}", *args], env=isolated_env(),
                          capture_output=True, text=True, timeout=120)


def test_reset_restores_baseline_after_everything(benv: Env, tmp_path: Path) -> None:
    server = benv.server
    baseline = benv.baseline()
    pristine_before = tree_digest(baseline)
    baseline_objects = fresh_clone_objects(server, tmp_path / "m0")
    app_before = remote_refs(server, "acme/app")
    work = tmp_path / "w"
    git("clone", "-q", server.remote("acme/hist"), str(work))
    pushed = write_commit(work, "p.txt", "pushed\n", "pushed")
    git("push", "-q", "origin", "main", "main:refs/heads/newbranch", cwd=work)
    git("push", "-q", "origin", ":dev", ":refs/tags/v1", cwd=work)
    git("reset", "-q", "--hard", "HEAD~2", cwd=work)
    forced = write_commit(work, "f.txt", "forced\n", "forced")
    git("push", "-q", "--force", "origin", "main", cwd=work)
    git("tag", "-f", "v2", "HEAD", cwd=work)
    git("push", "-q", "--force", "origin", "v2", cwd=work)
    with GhesAdmin(server.url, token=ADMIN_TOKEN) as admin:
        admin.delete_repo("acme", "app")
        admin.create_repo("acme", "made", files={"x.txt": "x"})
        admin.api("PATCH", "/repos/acme/hist", json={"default_branch": "newbranch",
                                                      "description": "changed"})
        assert live_git(benv.live(), "cat-file", "-e", forced).returncode == 0
        admin.api("PATCH", "/repos/acme/hist", json={"name": "renamed"})
        # The alternates path is relative: the renamed repository still has its history.
        renamed = tmp_path / "renamed"
        git("clone", "-q", "--mirror", server.remote("acme/renamed"), str(renamed))
        git("fsck", "--connectivity-only", cwd=renamed)
        assert git("rev-parse", "main", cwd=renamed).stdout.strip() == forced
        assert git("rev-list", "--count", "main", cwd=renamed).stdout.strip() == "3"
        admin.reset()
    assert remote_refs(server) == remote_refs_baseline(benv)
    assert remote_refs(server, "acme/app") == app_before
    with server.http() as http:
        assert http.get("/api/v3/repos/acme/made").status_code == 404
        repo = http.get("/api/v3/repos/acme/hist").json()
        assert repo["default_branch"] == "main" and repo["description"] is None
        assert repo["id"] == 1
    assert fresh_clone_objects(server, tmp_path / "m1") == baseline_objects
    for sha in (pushed, forced):
        assert live_git(benv.live(), "cat-file", "-e", sha).returncode != 0
        probe = tmp_path / f"probe-{sha[:7]}"
        git("init", "-q", str(probe))
        fetched = git("fetch", "-q", server.remote("acme/hist"), sha, cwd=probe, check=False)
        assert fetched.returncode != 0
    assert tree_digest(baseline) == pristine_before
    assert benv.baseline() == baseline


def remote_refs_baseline(env: Env) -> dict[str, str]:
    return {"HEAD": env.refs["refs/heads/main"], **env.refs,
            "refs/tags/v2^{}": env.refs["refs/heads/dev"]}


def test_live_repository_borrows_objects(benv: Env) -> None:
    live = benv.live()
    alternates = (live / "objects" / "info" / "alternates").read_text().strip()
    assert not Path(alternates).is_absolute()
    assert (live / "objects" / alternates).resolve() == (
        benv.baseline() / "store" / "acme" / "hist.git" / "objects").resolve()
    local = [p for p in (live / "objects").rglob("*") if p.is_file()]
    assert [p.name for p in local] == ["alternates"]
    assert live_git(live, "config", "gc.auto").stdout.strip() == "0"
    assert live_git(live, "config", "receive.autogc").stdout.strip() == "false"
    assert live_git(live, "config", "maintenance.auto").stdout.strip() == "false"
    store = benv.baseline() / "store" / "acme" / "hist.git"
    pristine = tree_digest(benv.baseline())
    for args in (["prune", "--expire=now"], ["repack", "-a", "-d"]):
        refused = live_git(store, *args)
        assert refused.returncode != 0 and "precious" in refused.stderr, refused
    assert tree_digest(benv.baseline()) == pristine


def test_housekeeping_in_live_repo_then_reset(benv: Env, tmp_path: Path) -> None:
    server = benv.server
    baseline = benv.baseline()
    pristine_before = tree_digest(baseline)
    work = tmp_path / "w"
    git("clone", "-q", server.remote("acme/hist"), str(work))
    for i in range(150):  # > receive.unpackLimit: the push arrives as a kept pack
        (work / "bulk" / f"f{i}.txt").parent.mkdir(exist_ok=True)
        (work / "bulk" / f"f{i}.txt").write_text(f"{i}\n" * 50)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "bulk", cwd=work)
    bulk = git("rev-parse", "HEAD", cwd=work).stdout.strip()
    git("push", "-q", "origin", "main", ":dev", cwd=work)
    live = benv.live()
    # Forced housekeeping, as a person or tool might run it inside the live repository.
    for args in (["gc", "--prune=now", "--quiet"], ["repack", "-a", "-d", "-q"],
                 ["prune", "--expire=now"]):
        done = live_git(live, *args)
        assert done.returncode == 0, done.stderr
    assert live_git(live, "fsck", "--connectivity-only").returncode == 0
    assert tree_digest(baseline) == pristine_before
    with GhesAdmin(server.url, token=ADMIN_TOKEN) as admin:
        admin.reset()
    assert remote_refs(server) == remote_refs_baseline(benv)
    assert live_git(live, "cat-file", "-e", bulk).returncode != 0
    assert fresh_clone_objects(server, tmp_path / "m") >= {benv.refs["refs/heads/dev"]}
    assert tree_digest(baseline) == pristine_before


def test_folder_seed_shas_unchanged(tmp_path: Path) -> None:
    """Folder seeds go through the same baseline store and keep their SHAs (computed with the
    copy-based implementation before the shared store)."""
    async def run() -> dict[str, dict[str, str]]:
        runtime = ControlRuntime.create()
        emu = GhesEmulator(data_dir=tmp_path / "d", sink=runtime.sink("ghes"), config_dir=CONFIG)
        await emu.start()
        await emu.reset()
        meta = emu.service.store.get("acme", "app")
        assert meta is not None
        assert (emu.service.store.path(meta) / "objects" / "info" / "alternates").exists()
        return emu.service.seeded_shas

    shas = asyncio.run(run())
    assert shas == {
        "acme/app": {"refs/heads/develop": "669d0833c61179abe694b5d9697dc7b07e02c696",
                     "refs/heads/main": "669d0833c61179abe694b5d9697dc7b07e02c696"},
        "acme/empty": {},
        "acme/secret": {"refs/heads/main": "6e4bb566b4a56ab5365ac393017d4319fe19d6ae"},
        "alice/notes": {"refs/heads/trunk": "3716b44b0bc409cece81896645fe35d2fb997ea2"},
    }
