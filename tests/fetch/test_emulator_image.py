"""The emulator image under Podman: what runs inside it, and real git traffic against the GHES
emulator running in it. Opt in with MOCKYARD_NETWORK=1 (the image's inputs are downloaded
unless cached; `MOCKYARD_TEST_SEED_CACHE=<dir>` hard-links blobs from an existing cache).

`MOCKYARD_TEST_PLATFORM=linux/amd64` builds and checks the other platform under Podman's
emulation; `kubectl` (Go) is skipped there: it crashes under user-mode emulation
(`lfstack.push`), which is an emulator limitation, not an image defect. The git traffic test
also runs emulated with `MOCKYARD_TEST_EMULATED_GIT=1` (about 30 s).

The image is loaded under its own name (`localhost/mockyard/emulators:...`) and removed
afterwards; containers are named `mockyard-test-ghes-<pid>` and removed too.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.oci import RegistryClient
from mockyard.fetch.recipes import BuildContext, build_emulators, load_archive
from mockyard_emulators.ghes.client import GhesAdmin

from .fakeregistry import env_flag
from .test_network import _seeded_cache, host_platform

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(not env_flag("MOCKYARD_NETWORK"), reason="set MOCKYARD_NETWORK=1"),
    pytest.mark.timeout(1800),
]

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "fixtures" / "ghes" / "config"
ADMIN_TOKEN = "ghp_admin_token_0001"
ALICE_TOKEN = "ghp_alice_token_0002"
PLATFORM = os.environ.get("MOCKYARD_TEST_PLATFORM") or host_platform()
NATIVE = PLATFORM == host_platform()


@dataclass
class Image:
    name: str
    podman: str
    details: dict[str, Any]


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Image]:
    podman = shutil.which("podman")
    if not podman:
        pytest.skip("podman not available")
    client = RegistryClient(Fetcher(_seeded_cache(tmp_path_factory.mktemp("cache"))))
    ctx = BuildContext(client=client)
    t0 = time.monotonic()
    built = build_emulators(ctx, PLATFORM)
    t_cold = time.monotonic() - t0
    t1 = time.monotonic()
    again = build_emulators(ctx, PLATFORM)
    t_warm = time.monotonic() - t1
    assert again.manifest_digest == built.manifest_digest
    print(f"\n{built.name} {PLATFORM}: {built.size / 2**20:.1f} MiB compressed; build cold "
          f"{t_cold:.1f}s warm {t_warm:.2f}s")
    assert built.name in load_archive(built.archive, "podman")
    try:
        yield Image(built.name, podman, built.details)
    finally:
        subprocess.run([podman, "rmi", "-f", built.name], capture_output=True)


def _run(image: Image, script: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run([image.podman, "run", "--rm", "--platform", PLATFORM, image.name,
                           "sh", "-c", script], capture_output=True, text=True, timeout=timeout)


def test_imports_and_commands(image: Image) -> None:
    script = (
        'python -c "import mockyard_emulators.core, mockyard.mocks, mockyard_emulators.ghes, '
        'mockyard_emulators.spinnaker, mockyard.standin, starlette, uvicorn, '
        'pydantic, pydantic_core, yaml; '
        'from yaml import CLoader; print(\'imports ok\', pydantic.VERSION, '
        'yaml.__with_libyaml__)"'
        " && python -m mockyard_emulators ghes --help | head -1"
        " && git --version"
        ' && test -x "$(git --exec-path)/git-http-backend" && echo git-http-backend present'
        " && cd /tmp && git init -q --bare r.git"
        " && GIT_PROJECT_ROOT=/tmp GIT_HTTP_EXPORT_ALL=1 REQUEST_METHOD=GET PATH_INFO=/r.git/"
        "info/refs QUERY_STRING=service=git-upload-pack \"$(git --exec-path)/git-http-backend\""
        " | grep -a -q 'service=git-upload-pack' && echo http-backend ok"
        " && for f in /usr/bin/git \"$(git --exec-path)/git-http-backend\""
        " $(command -v sh) $(command -v cat) $(command -v mv); do ldd \"$f\"; done"
        " > /tmp/ldd.txt && ! grep 'not found' /tmp/ldd.txt && echo ldd ok"
        " && curl -sS --version | head -1 && less --version | head -1 && ps -e -o comm="
        " && top -b -n 1 | head -1 && free -m | head -1 && pgrep -l sh"
        " && for f in /usr/bin/curl /usr/bin/ps /usr/bin/top /usr/bin/less; do ldd \"$f\"; done"
        " > /tmp/ldd2.txt && ! grep 'not found' /tmp/ldd2.txt && echo tools ok"
        " && kustomize version"
        + (" && kubectl version --client" if NATIVE else "")
    )
    res = _run(image, script)
    print(res.stdout)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "imports ok" in res.stdout and "True" in res.stdout  # libyaml compiled ext
    m = re.search(r"git version (\d+)\.(\d+)", res.stdout)
    assert m and (int(m[1]), int(m[2])) >= (2, 38), res.stdout  # merge-tree --write-tree
    assert "git-http-backend present" in res.stdout and "http-backend ok" in res.stdout
    assert "ldd ok" in res.stdout and "v5.8.3" in res.stdout
    if NATIVE:
        assert "Client Version: v1.31.14" in res.stdout
    assert "tools ok" in res.stdout and "curl 7.88.1" in res.stdout
    # What the recipe proved at build time: every ELF need is in the base or the layers.
    needs = image.details["elf_needs"]
    assert {"usr/bin/git", "usr/lib/git-core/git-http-backend", "usr/bin/curl",
            "usr/bin/ps"} <= set(needs)


# ------------------------------------------------------------------------- git traffic


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


RECEIVER = """
import http.server as h
class H(h.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get('content-length') or 0))
        self.send_response(200); self.end_headers(); self.wfile.write(b'{}')
    def log_message(self, *a): pass
h.HTTPServer(('127.0.0.1', 9999), H).serve_forever()
"""


@dataclass
class Ghes:
    url: str
    port: int
    name: str

    def remote(self, repo: str = "acme/app", password: str = ALICE_TOKEN) -> str:
        return f"http://alice:{password}@127.0.0.1:{self.port}/{repo}.git"

    def http(self, token: str = ALICE_TOKEN) -> httpx.Client:
        return httpx.Client(base_url=self.url, timeout=30, headers={
            "Accept": "application/vnd.github+json", "Authorization": f"token {token}"})


@pytest.fixture(scope="module")
def ghes(image: Image) -> Iterator[Ghes]:
    if not NATIVE and not env_flag("MOCKYARD_TEST_EMULATED_GIT"):
        pytest.skip("git traffic under emulation: set MOCKYARD_TEST_EMULATED_GIT=1 (slow)")
    if shutil.which("git") is None:
        pytest.skip("git not installed on the host")
    name = f"mockyard-test-ghes-{os.getpid()}"
    port = _free_port()
    subprocess.run([image.podman, "rm", "-f", name], capture_output=True)
    subprocess.run(
        [image.podman, "run", "-d", "--rm", "--platform", PLATFORM, "--name", name,
         "-p", f"127.0.0.1:{port}:8088", "-v", f"{CONFIG}:/config:ro", image.name,
         "python", "-m", "mockyard_emulators", "ghes", "serve",
         "--config", "/config", "--data", "/tmp/ghes-data", "--host", "0.0.0.0",
         "--port", "8088"], check=True, capture_output=True, text=True)
    try:
        subprocess.run([image.podman, "exec", "-d", name, "python", "-c", RECEIVER],
                       check=True, capture_output=True)
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while True:
            try:
                if httpx.get(f"{url}/__admin/healthz", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                logs = subprocess.run([image.podman, "logs", name], capture_output=True,
                                      text=True)
                raise AssertionError(f"emulator did not start: {logs.stdout}{logs.stderr}")
            time.sleep(0.5)
        yield Ghes(url, port, name)
    finally:
        subprocess.run([image.podman, "rm", "-f", "-t", "0", name], capture_output=True)


def git(*args: str, cwd: Path | None = None, check: bool = True,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    base.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "Test Pusher",
                 "GIT_AUTHOR_EMAIL": "pusher@acme.test", "GIT_COMMITTER_NAME": "Test Pusher",
                 "GIT_COMMITTER_EMAIL": "pusher@acme.test", "LC_ALL": "C", **(env or {})})
    proc = subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "credential.helper=",
                           *args], cwd=cwd, env=base, capture_output=True, text=True,
                          timeout=120)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


def commit(work: Path, path: str, content: bytes, message: str) -> str:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_bytes(content)
    git("add", path, cwd=work)
    git("commit", "-q", "-m", message, cwd=work)
    return git("rev-parse", "HEAD", cwd=work).stdout.strip()


def parents(work: Path, rev: str) -> list[str]:
    return git("rev-list", "--parents", "-n", "1", rev, cwd=work).stdout.split()[1:]


def test_real_git_traffic_against_ghes_in_the_image(ghes: Ghes, tmp_path: Path) -> None:
    # ci-bot's webhook -> a receiver inside the container (App JWT, as an App would set it).
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as ga:
        ga.reset()
        ga.set_app_webhook(101, "http://127.0.0.1:9999/ok")
        after = max([d["id"] for d in ga.deliveries()] or [0])
    with ghes.http() as http:
        seq0 = http.get("/__admin/events").json()["last_seq"]

    pushes = 0
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(), str(work))  # Basic credentials
    assert (work / "README.md").exists()
    shallow = tmp_path / "shallow"
    git("clone", "-q", "--depth", "1", ghes.remote(), str(shallow))
    assert git("rev-list", "--count", "HEAD", cwd=shallow).stdout.strip() == "1"

    # protocol v0 and v2 (v2 proven by the packet trace)
    for version in ("0", "2"):
        dest = tmp_path / f"v{version}"
        res = git("-c", f"protocol.version={version}", "clone", str(ghes.remote()), str(dest),
                  env={"GIT_TRACE_PACKET": "1"})
        assert ("version 2" in res.stderr) == (version == "2")

    # new branch
    git("checkout", "-q", "-b", "feature", cwd=work)
    feature = commit(work, "feature.txt", b"feature\n", "feature")
    git("push", "-q", "origin", "feature", cwd=work)
    pushes += 1
    # a push over 1 MiB (incompressible, so the request body really is that large)
    git("checkout", "-q", "main", cwd=work)
    big = commit(work, "big.bin", os.urandom(3 * 2**20 // 2), "big blob")
    git("push", "-q", "origin", "main", cwd=work)
    pushes += 1
    assert git("ls-remote", ghes.remote(), "refs/heads/main", cwd=work).stdout.split()[0] == big

    # non-fast-forward rejected, then forced
    other = tmp_path / "other"
    git("clone", "-q", ghes.remote(), str(other))
    theirs = commit(other, "other.txt", b"other\n", "other")
    git("push", "-q", "origin", "main", cwd=other)
    pushes += 1
    mine = commit(work, "mine.txt", b"mine\n", "mine")
    res = git("push", "origin", "main", cwd=work, check=False)
    assert res.returncode != 0 and "rejected" in res.stderr, res.stderr
    assert git("ls-remote", ghes.remote(), "refs/heads/main").stdout.split()[0] == theirs
    git("push", "-q", "--force", "origin", "main", cwd=work)
    pushes += 1
    assert git("ls-remote", ghes.remote(), "refs/heads/main").stdout.split()[0] == mine

    # ref delete
    git("push", "-q", "origin", ":feature", cwd=work)
    pushes += 1
    assert git("ls-remote", ghes.remote(), "refs/heads/feature").stdout.strip() == ""

    # REST: pull requests merged with a merge commit and squashed (git merge-tree), contents
    with ghes.http() as http:
        for i, method in enumerate(("merge", "squash")):
            branch = f"topic-{method}"
            git("checkout", "-q", "-b", branch, "main", cwd=work)
            commit(work, f"{method}-1.txt", b"1\n", f"{method} 1")
            commit(work, f"{method}-2.txt", b"2\n", f"{method} 2")
            git("push", "-q", "origin", branch, cwd=work)
            pushes += 1
            # main moves on, so the merge needs a real three-way merge
            git("checkout", "-q", "main", cwd=work)
            git("pull", "-q", "--ff-only", "origin", "main", cwd=work)
            commit(work, f"main-{i}.txt", b"m\n", f"main {i}")
            git("push", "-q", "origin", "main", cwd=work)
            pushes += 1
            pr = http.post("/api/v3/repos/acme/app/pulls", json={
                "title": method, "head": branch, "base": "main"})
            assert pr.status_code == 201, pr.text
            number = pr.json()["number"]
            merged = http.put(f"/api/v3/repos/acme/app/pulls/{number}/merge",
                              json={"merge_method": method})
            assert merged.status_code == 200 and merged.json()["merged"], merged.text
            sha = merged.json()["sha"]
            git("fetch", "-q", "origin", cwd=work)
            assert git("rev-parse", "origin/main", cwd=work).stdout.strip() == sha
            assert len(parents(work, sha)) == (2 if method == "merge" else 1)
            git("checkout", "-q", "main", cwd=work)
            git("reset", "-q", "--hard", "origin/main", cwd=work)
            assert (work / f"{method}-2.txt").exists() and (work / f"main-{i}.txt").exists()
        put = http.put("/api/v3/repos/acme/app/contents/docs/added.md", json={
            "message": "add via contents", "branch": "main",
            "content": base64.b64encode(b"# added\n").decode()})
        assert put.status_code == 201, put.text
        created = put.json()["commit"]["sha"]
        git("fetch", "-q", "origin", cwd=work)
        assert git("rev-parse", "origin/main", cwd=work).stdout.strip() == created
        assert git("show", "origin/main:docs/added.md", cwd=work).stdout == "# added\n"
        assert parents(work, created)[0] == sha

        # The post-receive hook (sh, cat, mv in the image) reported every git push.
        events = http.get("/__admin/events", params={"after": seq0, "limit": 1000}).json()
        git_pushes = [e for e in events["events"] if e["kind"] == "ghes.push"
                      and e["data"]["origin"] == "git"]
        assert len(git_pushes) == pushes, [e["data"] for e in git_pushes]
        assert [u["ref"] for u in git_pushes[-1]["data"]["updates"]] == ["refs/heads/main"]
        updates = [u for e in git_pushes for u in e["data"]["updates"]]
        assert any(u["deleted"] and u["ref"] == "refs/heads/feature" for u in updates)
        assert any(u["forced"] and u["after"] == mine for u in updates)
        assert any(u["created"] and u["after"] == feature for u in updates)
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as ga:
        assert ga.drain_webhooks(30)
        push_hooks = ga.deliveries(event="push", app_id=101, after=after)
        assert len(push_hooks) >= pushes + 2  # + the merges and the contents write
        assert all(d["status_code"] == 200 for d in push_hooks), push_hooks
        assert ga.deliveries(event="pull_request", action="closed", app_id=101, after=after)
