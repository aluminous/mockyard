"""Bring up / tear down the real Spinnaker 1.25.4 stack used for the golden capture.

Usage (from the mockyard repo root):
    uv run python pocs/golden/stack.py up
    uv run python pocs/golden/stack.py status
    uv run python pocs/golden/stack.py down

The stack itself is the old harness (a private repository) in a worktree, GOLDEN_WORKTREE
(profile `golden`, Kind cluster `golden-capture`). This script adds what the
capture needs around it: checksum-verified image archives (the 1.25.4 tags are
gone from the public registry), the Rollout + VirtualService CRDs, and the
recording sink.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent


def required_path(name: str, what: str) -> Path:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"{name} is not set: {what} (pocs/golden/README.md)")
    return Path(value)


WORKTREE = required_path("GOLDEN_WORKTREE", "the old harness worktree that runs the stack")
CLUSTER = "golden-capture"
CONTEXT = f"kind-{CLUSTER}"

BUNDLE = required_path("GOLDEN_BUNDLE", "the folder with the Spinnaker 1.25.4 image archives")
ECHO_ARCHIVE = Path(
    os.environ.get("GOLDEN_ECHO_ARCHIVE", str(HERE / "out" / "images" / "echo-2.15.0-20201009170017.tar"))
)
REG = "us-docker.pkg.dev/spinnaker-community/docker"
# image reference -> (archive, sha256 of the archive file)
ARCHIVES = {
    f"{REG}/gate:1.21.0-20210215200018": (
        BUNDLE / "us-docker.pkg.dev-spinnaker-community-docker-gate-1.21.0-20210215200018--amd64.tar",
        "8054ea1ad133abe32d9af54728cb3e52ecc7162d087cc36d746a54ceff335825",
    ),
    f"{REG}/front50:0.26.2-20210216140019": (
        BUNDLE / "us-docker.pkg.dev-spinnaker-community-docker-front50-0.26.2-20210216140019--amd64.tar",
        "654972c79255d38889d6016295e7b9514c521c5da0f097c3793fa22f029e2950",
    ),
    f"{REG}/orca:2.19.0-20210209140018": (
        BUNDLE / "us-docker.pkg.dev-spinnaker-community-docker-orca-2.19.0-20210209140018--amd64.tar",
        "0ba1e1a8d61cba6e506ac24c6c2ed0cd4c5c887827609cab7ca7148504731ff7",
    ),
    f"{REG}/clouddriver:7.3.3-20210322155326": (
        BUNDLE / "us-docker.pkg.dev-spinnaker-community-docker-clouddriver-7.3.3-20210322155326--amd64.tar",
        "39914318659b483fc30e53c51bf8b6865ec051ac4ab01f0bfe418ebff101f0ea",
    ),
    f"{REG}/rosco:0.24.0-20210210110018": (
        BUNDLE / "us-docker.pkg.dev-spinnaker-community-docker-rosco-0.24.0-20210210110018--amd64.tar",
        "3f51c52e0022e4ffa5534921923db3c9d6eda2d80ccd2dbec3c276673ea8ea09",
    ),
    "gcr.io/spinnaker-marketplace/echo:2.15.0-20201009170017": (
        ECHO_ARCHIVE,
        "bd94d46a63095c5aab6a232db7b018f2c9a52b55635fc83cd287f6e4191039c4",
    ),
}


def run(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None, check: bool = True,
        input: str | None = None) -> subprocess.CompletedProcess:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    full_env = os.environ.copy()
    full_env.update(env or {})
    return subprocess.run(cmd, cwd=cwd, env=full_env, check=check, text=True, input=input)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def crds() -> str:
    docs = []
    rollouts = WORKTREE / "vendor/argo-rollouts/1.8.3/install.yaml"
    for doc in yaml.safe_load_all(rollouts.read_text()):
        if doc and doc.get("kind") == "CustomResourceDefinition" and doc["metadata"]["name"] == "rollouts.argoproj.io":
            docs.append(doc)
    istio = WORKTREE / "vendor/istio/1.25.5/base/files/crd-all.gen.yaml"
    for doc in yaml.safe_load_all(istio.read_text()):
        if doc and doc.get("kind") == "CustomResourceDefinition" and doc["metadata"]["name"] in {
            "virtualservices.networking.istio.io",
        }:
            docs.append(doc)
    assert len(docs) == 2, [d["metadata"]["name"] for d in docs]
    return yaml.safe_dump_all(docs, sort_keys=False)


def kubectl(*args: str, **kw) -> subprocess.CompletedProcess:
    return run(["kubectl", "--context", CONTEXT, *args], **kw)


def harness(*args: str, env: dict | None = None) -> None:
    run(["uv", "run", "cicd-harness", "--log-level", "INFO", *args], cwd=WORKTREE, env=env)


def up() -> None:
    images = {}
    for image, (archive, digest) in ARCHIVES.items():
        actual = sha256(archive)
        if actual != digest:
            sys.exit(f"checksum mismatch for {archive}: {actual}")
        images[image] = str(archive)
        print(f"verified {archive.name}")
    harness("cluster-up", "golden")
    kubectl("apply", "--server-side", "-f", "-", input=crds())
    kubectl("apply", "-f", str(HERE / "k8s" / "sink.yaml"))
    sink_cm = subprocess.run(
        ["kubectl", "--context", CONTEXT, "-n", "golden", "create", "configmap", "golden-sink-code",
         f"--from-file=sink.py={HERE / 'sink' / 'sink.py'}", "--dry-run=client", "-o", "yaml"],
        check=True, capture_output=True, text=True,
    ).stdout
    kubectl("apply", "-f", "-", input=sink_cm)
    kubectl("-n", "golden", "rollout", "restart", "deployment/golden-sink")
    # docker.io/minio/minio:RELEASE.2024-10-29T16-01-48Z no longer pulls from Docker Hub
    # (pull access denied); load the checksum-verified arm64 archive instead.
    minio = BUNDLE / "docker.io-minio-minio-RELEASE.2024-10-29T16-01-48Z--arm64.tar"
    if sha256(minio) != "db5134b5dcda574d3c15a32091b5359811923a361ad850be84c480dcf18af16e":
        sys.exit("checksum mismatch for the MinIO archive")
    run([str(WORKTREE / ".tools/bin/kind-v0.31.0"), "load", "image-archive", str(minio), "--name", CLUSTER],
        env={"KIND_EXPERIMENTAL_PROVIDER": "podman"})
    harness("stack-up", "golden", "--components", "gitea,spinnaker",
            env={"CICD_IMAGE_ARCHIVES": json.dumps(images)})
    kubectl("-n", "golden", "rollout", "status", "deployment/golden-sink", "--timeout=300s")
    free_blobs()
    status()


def free_blobs() -> None:
    """Delete the content-store layer blobs of the large preloaded images.

    containerd keeps both the imported layer tarballs and the unpacked snapshots; on this
    Podman VM the copy pushed the disk to 100%. Snapshots (what containers run from) stay.
    """
    node = f"{CLUSTER}-control-plane"

    def ctr(*args: str) -> str:
        return subprocess.run(["podman", "exec", node, "ctr", "-n", "k8s.io", *args],
                              capture_output=True, text=True, check=True).stdout

    for line in ctr("images", "ls").splitlines()[1:]:
        name, _, digest = line.split()[:3]
        if "spinnaker" not in name and "minio" not in name:
            continue
        manifest = json.loads(ctr("content", "get", digest))
        for layer in manifest.get("layers", []):
            subprocess.run(["podman", "exec", node, "ctr", "-n", "k8s.io", "content", "rm", layer["digest"]],
                           capture_output=True, text=True)
    run(["podman", "exec", node, "df", "-h", "/var/lib/containerd"], check=False)


def status() -> None:
    kubectl("get", "pods", "-A", "-o", "wide", check=False)


def reset() -> None:
    """Wipe Spinnaker state (Front50 objects in MinIO, Redis) for a clean capture."""
    kubectl("-n", "spinnaker", "exec", "deploy/spin-redis", "--", "redis-cli", "FLUSHALL")
    kubectl("-n", "spinnaker", "delete", "pod", "-l", "app=spin-minio", "--wait=true")
    kubectl("-n", "spinnaker", "rollout", "status", "deployment/spin-minio", "--timeout=300s")
    for name in ("spin-front50", "spin-orca", "spin-clouddriver", "spin-gate", "spin-echo"):
        kubectl("-n", "spinnaker", "rollout", "restart", f"deployment/{name}")
    for name in ("spin-front50", "spin-orca", "spin-clouddriver", "spin-gate", "spin-echo"):
        kubectl("-n", "spinnaker", "rollout", "status", f"deployment/{name}", "--timeout=900s")
    kubectl("-n", "golden", "rollout", "restart", "deployment/golden-sink")
    kubectl("-n", "golden", "rollout", "status", "deployment/golden-sink", "--timeout=300s")


def down() -> None:
    harness("cluster-down", "golden")
    run(["podman", "ps", "-a"], check=False)


if __name__ == "__main__":
    {"up": up, "down": down, "status": status, "reset": reset, "free-blobs": free_blobs}[sys.argv[1]]()
