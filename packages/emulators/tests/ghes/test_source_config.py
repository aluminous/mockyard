"""`source:` / `refs:` in ghes.yaml: validation and source location rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from mockyard_emulators.ghes.config import (
    is_remote_source,
    parse_config,
    resolve_source,
    source_bundle_rel,
)


def cfg(**repo: object) -> dict:
    return {"organizations": [{"login": "acme"}],
            "repositories": [{"owner": "acme", "name": "t", **repo}]}


REFS = {"branches": ["main", "release/.*"], "tags": [r"v\d+"]}


def test_valid_source_repository() -> None:
    c = parse_config(cfg(source="git@git.example.com:acme/t.git",
                         refs={**REFS, "unpinned": ["release/.*"]}))
    r = c.repositories[0]
    assert r.refs is not None and r.refs.branch("release/1.x") and not r.refs.branch("main2")
    assert r.refs.tag("v12") and not r.refs.tag("v1.0") and r.refs.is_unpinned("release/2.x")
    assert source_bundle_rel("acme", "t") == "source-bundles/acme/t.bundle"


@pytest.mark.parametrize(("repo", "message"), [
    ({"source": "x", "seed": "repos/x", "refs": REFS}, "cannot be combined with seed"),
    ({"source": "x", "seed_bundle": "x.bundle", "refs": REFS}, "cannot be combined"),
    ({"source": "x", "branches": ["dev"], "refs": REFS}, "branches cannot be used with source"),
    ({"refs": REFS}, "refs needs source"),
    ({"source": "x"}, "source needs refs"),
    ({"source": "x", "refs": {"branches": []}}, "at least 1 item"),
    ({"source": "x", "refs": {"branches": ["release/.*"]}},
     "default_branch 'main' is not matched"),
    ({"source": "x", "refs": {"branches": ["main", "rel(ease"]}},
     r"invalid regular expression 'rel\(ease' in refs.branches"),
    ({"source": "x", "refs": {"branches": ["main"], "tags": ["*"]}},
     "invalid regular expression '\\*' in refs.tags"),
    ({"source": "https://bob:hunter2@git.example.com/acme/t.git", "refs": REFS},
     "must not embed a password"),
    ({"source": "--upload-pack=evil", "refs": REFS}, "invalid source"),
])
def test_invalid_source_repositories(repo: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_config(cfg(**repo))


def test_user_without_password_is_fine() -> None:
    for src in ("https://bob@git.example.com/acme/t.git", "ssh://git@git.example.com/acme/t",
                "git@git.example.com:acme/t.git"):
        assert parse_config(cfg(source=src, refs=REFS)).repositories[0].source == src


def test_source_locations(tmp_path: Path) -> None:
    assert is_remote_source("git@host:a/b.git") and is_remote_source("https://h/x")
    assert is_remote_source("file:///srv/x.git") and is_remote_source("host:path")
    assert not is_remote_source("../upstream") and not is_remote_source("./a:b")
    assert not is_remote_source("/srv/repo")
    assert resolve_source("../up", tmp_path / "config") == str((tmp_path / "up").resolve())
    assert resolve_source("/abs/repo", tmp_path) == "/abs/repo"
    assert resolve_source("git@h:a.git", tmp_path) == "git@h:a.git"
