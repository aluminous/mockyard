"""bakeManifest (KUSTOMIZE): git/repo from the GHES emulator, the kustomize runner (fake and,
when available, real), the produced artifact consumed by deployManifest, failure shapes."""

from __future__ import annotations

import base64
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from mockyard.spinnaker.config import ArtifactAccount

from . import scenarios as S
from .ghes_helper import ghes_repo
from .harness import Harness, running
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
    _, files = S.repository_files("stages/bake-manifest/overlay-first-bake-timeout")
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
