"""bakeManifest (KUSTOMIZE): git/repo from the GHES emulator, the kustomize runner (fake and,
when available, real), the produced artifact consumed by deployManifest, failure shapes."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from mockyard_emulators.spinnaker.config import ArtifactAccount

from .ghes_helper import ghes_repo
from .harness import FIX, Harness, running
from .test_units import statuses

NEEDS_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
REAL_KUSTOMIZE = shutil.which("kustomize") or shutil.which("kubectl")


class FakeKustomize:
    """Concatenates the YAML files the kustomization lists (no transformations)."""

    def __init__(self) -> None:
        self.calls: list[Path] = []

    async def build(self, directory: Path) -> tuple[int, str, str]:
        self.calls.append(directory)
        kfile = directory / "kustomization.yaml"
        if not kfile.exists():
            return 1, "", f"Error: unable to find one of 'kustomization.yaml' in {directory}\n"
        docs = []
        for res in yaml.safe_load(kfile.read_text()).get("resources") or []:
            path = directory / res
            if not path.exists():
                return 1, "", f"Error: accumulating resources: missing {path}\n"
            docs.append(path.read_text())
        return 0, "---\n".join(docs), ""


def _pipeline(url: str, sha: str, path: str, *, deploy: bool = True) -> list[dict[str, Any]]:
    bake = {"refId": "1", "requisiteStageRefIds": [], "type": "bakeManifest", "name": "Bake",
            "templateRenderer": "KUSTOMIZE", "kustomizeFilePath": path, "outputName": "out",
            "inputArtifact": {"account": "repo", "artifact": {
                "type": "git/repo", "name": url, "reference": url, "version": sha,
                "artifactAccount": "repo"}},
            "expectedArtifacts": [{"id": "out-id", "displayName": "out",
                                   "matchArtifact": {"type": "embedded/base64", "name": "out"}}]}
    stages = [bake]
    if deploy:
        stages.append({"refId": "2", "requisiteStageRefIds": ["1"], "type": "deployManifest",
                       "name": "Deploy", "account": "target-a", "cloudProvider": "kubernetes",
                       "source": "artifact", "manifestArtifactId": "out-id",
                       "manifestArtifactAccount": "embedded-artifact",
                       "moniker": {"app": "refapp"}})
    return stages


def _run(h: Harness, name: str, stages: list[dict[str, Any]]) -> dict[str, Any]:
    h.ensure_app()
    h.save_pipeline({"application": "refapp", "name": name, "stages": stages})
    eid = h.trigger("refapp", name, {"type": "manual", "user": "u", "parameters": {}})
    return h.finish(eid)


FILES = {"k/kustomization.yaml": "resources:\n  - cm.yaml\n",
         "k/cm.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: baked\n"
                      "  namespace: ns\ndata:\n  a: b\n"}


@NEEDS_GIT
def test_bake_then_deploy_with_fake_kustomize(tmp_path: Path) -> None:
    with ghes_repo(tmp_path, FILES) as (_, url, sha), running(scale=0.01) as h:
        h.emu.config.accounts.artifacts.append(ArtifactAccount("repo", "gitrepo"))
        h.emu.config.git_cache = str(tmp_path / "cache")
        fake = h.emu.kustomize = FakeKustomize()
        ex = _run(h, "bake", _pipeline(url, sha, "k/kustomization.yaml"))
        assert ex["status"] == "SUCCEEDED", statuses(ex)
        bake, deploy = ex["stages"]
        art = bake["outputs"]["artifacts"][0]
        assert (art["type"], art["name"]) == ("embedded/base64", "out")
        assert "name: baked" in base64.b64decode(art["reference"]).decode()
        bound = bake["outputs"]["resolvedExpectedArtifacts"][0]
        assert bound["id"] == "out-id" and bound["boundArtifact"] == art
        assert deploy["context"]["manifests"][0]["metadata"]["name"] == "baked"
        assert ("ConfigMap", "ns", "baked-v000") in h.emu.deployer.objects["target-a"]
        # the clone is cached per repository and commit: a second bake does not clone again
        trees = list((tmp_path / "cache").iterdir())
        _run(h, "bake2", _pipeline(url, sha, "k/kustomization.yaml", deploy=False))
        assert list((tmp_path / "cache").iterdir()) == trees
        assert len(fake.calls) == 2 and fake.calls[0] == fake.calls[1]


@NEEDS_GIT
def test_bake_failure_shape(tmp_path: Path) -> None:
    with ghes_repo(tmp_path, FILES) as (_, url, sha), running(scale=0.01) as h:
        h.emu.config.accounts.artifacts.append(ArtifactAccount("repo", "gitrepo"))
        h.emu.config.git_cache = str(tmp_path / "cache")
        h.emu.kustomize = FakeKustomize()
        ex = _run(h, "bad", _pipeline(url, sha, "nope/kustomization.yaml"))
        assert statuses(ex) == {"1": "TERMINAL", "2": "NOT_STARTED"}
        exc = ex["stages"][0]["context"]["exception"]
        assert exc["exceptionType"] == "RetrofitError" and exc["operation"] == "createBake"
        assert exc["details"]["status"] == 500 and exc["details"]["kind"] == "HTTP"
        msg = exc["details"]["errors"][0]
        assert msg.startswith("Bake failed: Error: ") and "/tmp/rosco-" in msg
        assert str(tmp_path) not in msg
        assert exc["details"]["url"].endswith("/api/v2/manifest/bake/KUSTOMIZE")
        # an unknown commit fails the fetch the same way
        ex = _run(h, "bad2", _pipeline(url, "0" * 40, "k/kustomization.yaml", deploy=False))
        assert "Bake failed: " in ex["stages"][0]["context"]["exception"]["details"][
            "errors"][0]


@NEEDS_GIT
@pytest.mark.skipif(REAL_KUSTOMIZE is None, reason="kustomize or kubectl needed")
def test_bake_overlay_with_patch(tmp_path: Path) -> None:
    """overlay-first-bake-timeout's tree (a strategic-merge patch): baked normally; the
    recorded NETWORK timeout only when the bake time exceeds Orca's read timeout."""
    case = FIX / "stages/bake-manifest/overlay-first-bake-timeout"
    files = json.loads((case / "repository-files-at-commit.json").read_text())["files"]
    with ghes_repo(tmp_path, files) as (_, url, sha), running(scale=0.01) as h:
        h.emu.config.accounts.artifacts.append(ArtifactAccount("repo", "gitrepo"))
        h.emu.config.git_cache = str(tmp_path / "cache")
        ex = _run(h, "overlay", _pipeline(url, sha, "kustomize/overlays/test/kustomization.yaml"))
        assert ex["status"] == "SUCCEEDED", statuses(ex)
        text = base64.b64decode(ex["stages"][0]["outputs"]["artifacts"][0]["reference"]).decode()
        assert "greeting: overlay" in text
        h.emu.config.timing.bake = 25.0
        ex = _run(h, "slow", _pipeline(url, sha, "kustomize/overlays/test/kustomization.yaml"))
        assert ex["stages"][0]["context"]["exception"]["details"] == {
            "kind": "NETWORK", "error": "timeout", "errors": []}


@NEEDS_GIT
def test_production_hosts_map_to_the_ghes_emulator(tmp_path: Path) -> None:
    """shipwatch bug 4 / shipit F5: a pipeline names the production host
    (``https://ghe.example.com/...``) or a host-side forward of GHES; ``artifacts.yaml``
    ``hosts`` (and ``PUT /__spinnaker/hosts``, which the test facade uses) send it to the
    environment's GHES emulator."""
    with ghes_repo(tmp_path, FILES) as (base, url, sha), running(scale=0.01) as h:
        h.emu.config.accounts.artifacts.append(ArtifactAccount("repo", "gitrepo"))
        h.emu.config.git_cache = str(tmp_path / "cache")
        h.emu.kustomize = FakeKustomize()
        h.emu.config.accounts.hosts = {"ghe.example.com": "ghes"}
        assert h.gate.put("/__spinnaker/hosts", json={"ghes": base}).json()["ghes"] == base
        prod = url.replace(base, "https://ghe.example.com")
        ex = _run(h, "prod", _pipeline(prod, sha, "k/kustomization.yaml", deploy=False))
        assert ex["status"] == "SUCCEEDED", ex["stages"][0]["context"].get("exception")
        # a host-side forward URL (another address and port) mapped at run time
        h.gate.put("/__spinnaker/hosts", json={"127.0.0.9:54688": "ghes"})
        forward = url.replace(base, "http://127.0.0.9:54688")
        ex = _run(h, "fwd", _pipeline(forward, "main", "k/kustomization.yaml", deploy=False))
        assert ex["status"] == "SUCCEEDED", ex["stages"][0]["context"].get("exception")
        listed = h.gate.get("/__spinnaker/hosts").json()["hosts"]
        assert listed["127.0.0.9:54688"] == "ghes" and listed["ghe.example.com"] == "ghes"
        # an unmapped host: the JVM's text and the fix, not Python's errno
        h.emu.config.accounts.hosts = {}
        ex = _run(h, "unmapped", _pipeline(prod, sha, "k/kustomization.yaml", deploy=False))
        msg = ex["stages"][0]["context"]["exception"]["details"]["errors"][0]
        assert "Could not resolve host" in msg and "hosts:" in msg
        # a private repository without a token: say so (shipwatch 5)
        ex = _run(h, "private", _pipeline(f"{base}/acme/secret.git", "main",
                                          "k/kustomization.yaml", deploy=False))
        msg = ex["stages"][0]["context"]["exception"]["details"]["errors"][0]
        assert "no token configured for artifact account repo" in msg, msg


def test_map_url_and_fetch_messages() -> None:
    import asyncio

    import httpx

    from mockyard_emulators.spinnaker.artifacts import ArtifactError, ArtifactFetcher, map_url
    from mockyard_emulators.spinnaker.config import Accounts

    hosts = {"ghe.example.com": "ghes", "raw.example.com:8443": "http://127.0.0.1:7601/x"}
    assert map_url("https://ghe.example.com/api/v3/repos/a/b/contents/f?ref=1", hosts,
                   "http://127.0.0.1:7301") == \
        "http://127.0.0.1:7301/api/v3/repos/a/b/contents/f?ref=1"
    assert map_url("https://raw.example.com:8443/a.yaml", hosts, None) == \
        "http://127.0.0.1:7601/x/a.yaml"
    assert map_url("https://raw.example.com/a.yaml", hosts, None) == \
        "https://raw.example.com/a.yaml"  # host:port entries need the port

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "nowhere.invalid":
            raise httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
        return httpx.Response(404, json={"message": "Not Found"})

    async def fetch(artifact: dict[str, Any]) -> str:
        accounts = Accounts(artifacts=[ArtifactAccount("gh", "github", None, True)])
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            try:
                return await ArtifactFetcher(accounts, client).fetch(artifact)
            except ArtifactError as exc:
                return str(exc)

    gh = {"type": "github/file", "artifactAccount": "gh",
          "reference": "http://ghes.test/api/v3/repos/acme/secret/contents/SECRET.md"}
    text = asyncio.run(fetch(gh))
    assert "Received 404 status code from ghes.test" in text
    assert "no token configured for artifact account gh" in text
    text = asyncio.run(fetch({**gh, "reference": "http://nowhere.invalid/f"}))
    assert "java.net.UnknownHostException: nowhere.invalid" in text
    assert "nodename" not in text and "Errno" not in text
