"""Real client programs (``gh``) and the ``GhesAdmin`` helper client."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mockyard_emulators.ghes.client import GhesAdmin, GhesError, GitFile
from parity.openapi import validate

from .conftest import ALICE_TOKEN, Server, git

GH = shutil.which("gh")


def test_admin_commit_ignores_proxy_for_loopback(admin: GhesAdmin,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # discard port: nothing answers
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    admin.create_repo("acme", "proxied", files={"a.txt": "x"})  # first commit: a git push
    assert admin.branch_sha("acme", "proxied", "main") is not None


def gh(ghes: Server, tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    host = f"127.0.0.1:{ghes.port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GH_", "GITHUB_"))}
    env.update(
        {
            "GH_CONFIG_DIR": str(tmp_path / "gh-config"),
            "GH_HOST": host,
            "GH_ENTERPRISE_TOKEN": ALICE_TOKEN,
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
            "NO_COLOR": "1",
        }
    )
    return subprocess.run([GH or "gh", *args], env=env, capture_output=True, text=True,
                          timeout=60)


@pytest.mark.skipif(GH is None, reason="gh not installed")
def test_gh_api_over_plain_http(ghes: Server, tmp_path: Path) -> None:
    """``gh api`` with an absolute ``http://`` URL; GH_HOST matches so the token is sent."""
    seq = ghes.last_seq()
    res = gh(ghes, tmp_path, "api", ghes.api("/repos/acme/app"))
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["full_name"] == "acme/app"
    req = [e.data for e in ghes.events("ghes.api.request", after=seq)]
    assert req[-1]["identity"]["login"] == "alice" and req[-1]["identity"]["matched"] == "token"
    res = gh(ghes, tmp_path, "api", "--method", "PUT", ghes.api("/repos/acme/app/contents/gh.txt"),
             "-f", "message=via gh", "-f", "content=aGVsbG8K")
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["commit"]["message"] == "via gh"
    assert ghes.domain_events("push")[-1].actor.login == "alice"


@pytest.mark.skipif(GH is None, reason="gh not installed")
def test_gh_api_paginate_follows_link_headers(ghes: Server, tmp_path: Path, admin) -> None:  # noqa: ANN001
    for i in range(4):
        admin.create_repo("acme", f"pg-{i}")
    res = gh(ghes, tmp_path, "api", "--paginate",
             ghes.api("/orgs/acme/repos?per_page=2&sort=full_name"), "--jq", ".[].name")
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["app", "empty", "pg-0", "pg-1", "pg-2", "pg-3", "secret"]


def test_admin_client_keeps_the_executable_bit(ghes: Server, admin: GhesAdmin,
                                               tmp_path: Path) -> None:
    """prgate: `ci/build.sh` lost +x (create_repo/commit_files wrote every file 100644)."""
    tree = tmp_path / "tree"
    (tree / "ci").mkdir(parents=True)
    (tree / "ci" / "build.sh").write_text("#!/bin/sh\necho ok\n")
    (tree / "ci" / "build.sh").chmod(0o755)
    (tree / "README.md").write_text("# x\n")
    admin.create_repo("acme", "modes", files=tree)  # first commit: git push
    admin.commit_files("acme", "modes", {"ci/test.sh": GitFile("#!/bin/sh\n"),
                                         "ci/plain.sh": "#!/bin/sh\n"})  # git database API
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote("acme/modes"), str(work))
    modes = {line.split()[3]: line.split()[0]
             for line in git("ls-tree", "-r", "HEAD", cwd=work).stdout.splitlines()}
    assert modes == {"README.md": "100644", "ci/build.sh": "100755", "ci/plain.sh": "100644",
                     "ci/test.sh": "100755"}
    with pytest.raises(ValueError, match="100644 or 100755"):
        GitFile("x", mode="100777")


def test_commit_files_starts_a_missing_branch_from_the_default_branch(
        ghes: Server, admin: GhesAdmin) -> None:
    main = admin.branch_sha("acme", "app", "main")
    result = admin.commit_files("acme", "app", {"new.txt": "n\n"}, branch="topic")
    commit = admin.api("GET", f"/repos/acme/app/git/commits/{result.sha}")
    assert [p["sha"] for p in commit["parents"]] == [main]
    pr = admin.open_pr("acme", "app", head="topic", title="Topic")
    files = admin.api("GET", f"/repos/acme/app/pulls/{pr['number']}/files")
    assert [f["filename"] for f in files] == ["new.txt"]
    assert admin.branch_sha("acme", "app", "main") == main


def test_admin_client_repo_lifecycle(ghes: Server, admin: GhesAdmin, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "k8s").mkdir(parents=True)
    (tree / "k8s" / "deploy.yaml").write_text("kind: Deployment\n")
    (tree / "README.md").write_text("# svc\n")
    repo = admin.create_repo("acme", "svc", files=tree, description="from a tree")
    assert repo["full_name"] == "acme/svc"
    first = admin.branch_sha("acme", "svc", "main")
    assert first is not None
    result = admin.commit_files("acme", "svc", {"k8s/deploy.yaml": "kind: Rollout\n",
                                                "README.md": None}, message="switch")
    assert admin.branch_sha("acme", "svc", "main") == result.sha
    sha = admin.create_branch("acme", "svc", "release", from_ref="main")
    assert sha == result.sha
    admin.commit_files("acme", "svc", {"new.txt": b"\x00bin"}, branch="topic")
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote("acme/svc"), str(work))
    assert (work / "k8s" / "deploy.yaml").read_text() == "kind: Rollout\n"
    assert not (work / "README.md").exists()
    git("fetch", "-q", "origin", "topic", cwd=work)
    assert git("show", "origin/topic:new.txt", cwd=work).stdout == "\x00bin"
    with pytest.raises(GhesError) as err:
        admin.create_repo("acme", "svc")
    assert err.value.status == 422
    names = [r["full_name"] for r in admin.repos()]
    assert "acme/svc" in names and admin.healthz()["ok"]
    pushes = [p for p in ghes.domain_events("push") if p.repo.name == "svc"]
    assert [p.ref for p in pushes] == [
        "refs/heads/main", "refs/heads/main", "refs/heads/release", "refs/heads/topic"
    ]
    admin.delete_repo("acme", "svc")
    with ghes.http() as http:
        validate(http.get("/api/v3/repos/acme/svc"), "repos/get")
