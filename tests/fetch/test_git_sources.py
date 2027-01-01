"""Git sources (GHES `source:` repositories): resolution, lock, fetch into the cache, bundles."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mockyard.fetch.bundle import export_bundle, import_bundle
from mockyard.fetch.cache import Cache
from mockyard.fetch.errors import FetchError
from mockyard.fetch.gitsource import (
    LockedGitRepo,
    cached_bundle,
    changes,
    ensure_bundle,
    mirror_path,
    resolve,
    verify_entry,
    wanted,
)
from mockyard.fetch.lock import Lock, dump_lock, load_lock, lock_blobs, save_lock, verify_lock
from mockyard_emulators.ghes.repos import read_bundle_header


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_SSH_COMMAND"):
        monkeypatch.delenv(k, raising=False)


def git(*args: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@x.test",
           "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@x.test"}
    res = subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, env=env,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def commit(work: Path, name: str, text: str) -> str:
    (work / name).write_text(text)
    git("add", name, cwd=work)
    git("commit", "-q", "-m", f"{name}: {text.strip()}", cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def make_source(root: Path) -> Path:
    """main (3 commits), release/1.x (main~1), release/2.x (release/1.x + 1), feature/x (not
    matched), tags v1.0.0 (annotated, main~1), v1.1.0 (lightweight, main), nightly (not
    matched, main)."""
    work = root / "upstream"
    work.mkdir(parents=True)
    git("init", "-q", cwd=work)
    commit(work, "a.txt", "1\n")
    commit(work, "a.txt", "2\n")
    git("tag", "-a", "v1.0.0", "-m", "one", cwd=work)
    git("branch", "release/1.x", cwd=work)
    commit(work, "a.txt", "3\n")
    git("tag", "v1.1.0", cwd=work)
    git("tag", "nightly", cwd=work)
    git("checkout", "-q", "-b", "release/2.x", "release/1.x", cwd=work)
    commit(work, "b.txt", "r2\n")
    git("checkout", "-q", "-b", "feature/x", cwd=work)
    commit(work, "c.txt", "f\n")
    git("checkout", "-q", "main", cwd=work)
    return work


def request(source: str = "src", unpinned: tuple[str, ...] = ()) -> LockedGitRepo:
    return wanted("acme/templates", source, ["main", "release/.*"], [r"v\d+\.\d+\.\d+"],
                  list(unpinned))


def rev(work: Path, ref: str) -> str:
    return git("rev-parse", ref, cwd=work)


def test_resolve_matches_whole_names_and_records_tags(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(), str(src), default_branch="main")
    assert entry.branches == {"main": rev(src, "main"), "release/1.x": rev(src, "release/1.x"),
                              "release/2.x": rev(src, "release/2.x")}
    assert set(entry.tags) == {"v1.0.0", "v1.1.0"}
    annotated = entry.tags["v1.0.0"]
    assert annotated.object == rev(src, "refs/tags/v1.0.0")
    assert annotated.commit == rev(src, "v1.0.0^{commit}") != annotated.object
    assert entry.tags["v1.1.0"].object == rev(src, "main") and entry.tags["v1.1.0"].commit is None
    assert entry.unpinned == []
    # `rel.*` would also match `release/...` with search(); full match does not.
    assert resolve(wanted("a/b", "s", ["main", "rel"], [], []), str(src),
                   default_branch="main").branches == {"main": rev(src, "main")}
    with pytest.raises(FetchError, match="default_branch 'develop' is not a branch"):
        resolve(request(), str(src), default_branch="develop")


def test_lock_round_trip(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(unpinned=("release/2.x",)), str(src), default_branch="main")
    assert entry.unpinned == ["release/2.x"]
    lock = Lock(git=[entry])
    save_lock(lock, tmp_path / "l.yaml")
    back = load_lock(tmp_path / "l.yaml")
    assert back.git == [entry] and back.git_repo("ACME/templates") == entry
    assert "git:" in dump_lock(back) and "git:" not in dump_lock(Lock())
    assert entry.state_key() == back.git[0].state_key()
    # An unpinned branch's id is informational: it is not part of the state key.
    moved = entry.model_copy(update={"branches": {**entry.branches, "release/2.x": "0" * 40}})
    assert moved.state_key() == entry.state_key()
    assert "refs/heads/release/2.x" not in entry.pinned_refs()


def test_fetch_bundles_exactly_the_locked_refs_with_history(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    cache = Cache(tmp_path / "cache")
    entry = resolve(request(), str(src), default_branch="main")
    res = ensure_bundle(entry, str(src), cache)
    assert res.fetched
    header = read_bundle_header(res.path)
    assert header.refs == entry.all_refs()
    assert "refs/heads/feature/x" not in header.refs and "refs/tags/nightly" not in header.refs
    # The bundle carries the history: clone it and count.
    clone = tmp_path / "clone"
    git("clone", "-q", "--mirror", str(res.path), str(clone), cwd=tmp_path)
    assert git("rev-list", "--count", "main", cwd=clone) == "3"
    assert git("cat-file", "-t", "refs/tags/v1.0.0", cwd=clone) == "tag"
    assert git("cat-file", "-t", "refs/tags/v1.1.0", cwd=clone) == "commit"
    # The feature branch's commit was never fetched into the cache's mirror.
    feature = rev(src, "feature/x")
    mirror = mirror_path(cache, str(src))
    assert subprocess.run(["git", "--git-dir", str(mirror), "cat-file", "-e", feature],
                          capture_output=True).returncode != 0
    assert verify_entry(entry, cache) is None
    assert cached_bundle(entry, cache) == res.digest
    report = verify_lock(Lock(git=[entry]), cache, platforms=[])
    assert not report.problems and "git acme/templates bundle" in report.ok


def force_push_main(src: Path) -> tuple[str, str]:
    """Rewrite main (the old commit becomes unreachable and is pruned from the source)."""
    old = rev(src, "main")
    git("tag", "-d", "v1.1.0", cwd=src)  # it pointed at the old main
    git("tag", "-d", "nightly", cwd=src)
    git("reset", "-q", "--hard", "HEAD~1", cwd=src)
    new = commit(src, "a.txt", "rewritten\n")
    git("reflog", "expire", "--expire=now", "--all", cwd=src)
    git("gc", "-q", "--prune=now", cwd=src)
    return old, new


def test_moved_branch_still_served_is_fetched_by_id(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(), str(src), default_branch="main")
    locked = entry.branches["release/1.x"]
    git("branch", "-f", "release/1.x", "release/2.x", cwd=src)  # moved; old id still reachable
    res = ensure_bundle(entry, str(src), Cache(tmp_path / "c"))
    assert res.refs["refs/heads/release/1.x"] == locked


def test_moved_pinned_branch_cold_cache_fails_warm_cache_works(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(), str(src), default_branch="main")
    warm = Cache(tmp_path / "warm")
    first = ensure_bundle(entry, str(src), warm)
    old, new = force_push_main(src)
    cold = Cache(tmp_path / "cold")
    with pytest.raises(FetchError) as exc:
        ensure_bundle(entry, str(src), cold, lock_hint="mockyard lock update -f t.yaml")
    msg = exc.value.message
    assert "repository acme/templates" in msg
    assert f"refs/heads/main is locked at {old}, the source has {new}" in msg
    assert "refs/tags/v1.1.0 is locked at" in msg and "no such ref" in msg
    assert "mockyard lock update -f t.yaml" in (exc.value.hint or "")
    assert cached_bundle(entry, cold) is None
    # Warm cache: no fetch is needed, the locked state comes back unchanged.
    again = ensure_bundle(entry, str(src), warm)
    assert not again.fetched and again.digest == first.digest
    assert again.refs["refs/heads/main"] == old
    # The warm cache's mirror also rebuilds the bundle without the source.
    warm.path(first.digest).unlink()
    (src.parent / "gone").mkdir()
    src.rename(src.parent / "gone" / "upstream")
    rebuilt = ensure_bundle(entry, str(src), warm)
    assert rebuilt.fetched and rebuilt.refs["refs/heads/main"] == old


def test_lock_update_picks_up_new_refs(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    before = resolve(request(), str(src), default_branch="main")
    git("checkout", "-q", "main", cwd=src)
    new_main = commit(src, "a.txt", "4\n")
    git("tag", "v1.2.0", cwd=src)
    git("branch", "release/3.x", cwd=src)
    after = resolve(request(), str(src), default_branch="main")
    diff = changes(before, after)
    assert any("+ refs/tags/v1.2.0" in d for d in diff)
    assert any("+ refs/heads/release/3.x" in d for d in diff)
    assert any(f"refs/heads/main {before.branches['main']} -> {new_main}" in d for d in diff)
    assert before.state_key() != after.state_key()
    cache = Cache(tmp_path / "cache")
    a = ensure_bundle(before, str(src), cache)
    b = ensure_bundle(after, str(src), cache)
    assert a.digest != b.digest and "refs/tags/v1.2.0" in b.refs
    assert "refs/tags/v1.2.0" not in a.refs


def test_unpinned_branch_follows_the_tip(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(unpinned=("release/2.x",)), str(src), default_branch="main")
    cache = Cache(tmp_path / "cache")
    first = ensure_bundle(entry, str(src), cache)
    assert first.refs["refs/heads/release/2.x"] == entry.branches["release/2.x"]
    # A refresh with the tip unchanged keeps the bundle's bytes (no new baseline).
    assert ensure_bundle(entry, str(src), cache, refresh=True).digest == first.digest
    git("checkout", "-q", "release/2.x", cwd=src)
    tip = commit(src, "b.txt", "r2 next\n")
    # Without refresh (what `up` does with a warm cache): the cached state.
    assert ensure_bundle(entry, str(src), cache).digest == first.digest
    # `mockyard fetch` refreshes: the new tip, reported; pinned refs stay.
    res = ensure_bundle(entry, str(src), cache, refresh=True)
    assert res.fetched and res.refs["refs/heads/release/2.x"] == tip
    assert res.refs["refs/heads/main"] == entry.branches["main"]
    assert any("follows the source" in n and tip in n for n in res.notes)
    # Offline: the latest cached state, no git process.
    off = ensure_bundle(entry, "/nonexistent", cache, offline=True, refresh=True)
    assert off.digest == res.digest and not off.fetched


def test_offline_miss_and_bundle_export_import(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(), str(src), default_branch="main")
    online = Cache(tmp_path / "online")
    with pytest.raises(FetchError, match="offline: git acme/templates"):
        ensure_bundle(entry, str(src), online, offline=True)
    lock = Lock(git=[entry])
    with pytest.raises(FetchError, match="missing 1 artifact"):
        lock_blobs(lock, online, platforms=[])
    res = ensure_bundle(entry, str(src), online)
    tar = tmp_path / "b.tar"
    report = export_bundle(lock, online, tar, platforms=["linux/arm64"])
    assert report.blobs == 1
    offline = Cache(tmp_path / "offline")
    imported = import_bundle(tar, offline)
    assert imported.git_index == {entry.state_key(): res.digest}
    got = ensure_bundle(entry, "/nonexistent", offline, offline=True)
    assert got.digest == res.digest and not got.fetched
    assert verify_lock(lock, offline, platforms=[]).problems == []


def test_url_source_with_file_scheme_and_no_prompt(tmp_path: Path) -> None:
    src = make_source(tmp_path)
    entry = resolve(request(source=f"file://{src}"), f"file://{src}", default_branch="main")
    res = ensure_bundle(entry, f"file://{src}", Cache(tmp_path / "c"))
    assert res.refs == entry.all_refs()
    with pytest.raises(FetchError, match="cannot list the refs"):
        resolve(request(), str(tmp_path / "missing"), default_branch="main")
