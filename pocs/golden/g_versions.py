"""Scenario G: exact service versions, image identities and the configuration in effect.

Writes fixtures/spinnaker/1.25.4/versions/. Run: uv run python pocs/golden/g_versions.py
"""

from __future__ import annotations

import json
import os
import subprocess

from lib import FIXTURES, dump, kubectl

OUT = FIXTURES / os.environ.get("GOLDEN_VERSIONS_DIR", "versions")
NODE = "golden-capture-control-plane"
SERVICES = {"gate": "gate", "orca": "orca", "clouddriver": "clouddriver", "front50": "front50", "echo": "echo",
            **({"rosco": "rosco"} if os.environ.get("GOLDEN_VERSIONS_DIR") else {})}


def sh(*args: str) -> str:
    res = subprocess.run(list(args), capture_output=True, text=True)
    return res.stdout + (res.stderr if res.returncode else "")


def main() -> None:
    images = json.loads(sh("podman", "exec", NODE, "crictl", "images", "-o", "json"))
    dump(OUT / "node-images.json", {"note": "crictl images -o json inside the Kind node", **images})
    pods = json.loads(kubectl("-n", "spinnaker", "get", "pods", "-o", "json"))
    dump(OUT / "pods-image-ids.json", {
        "note": "status.containerStatuses[].image / imageID of the running pods",
        "pods": [{"pod": p["metadata"]["name"],
                  "containers": [{"name": c["name"], "image": c["image"], "imageID": c["imageID"]}
                                 for c in p["status"].get("containerStatuses", [])]}
                 for p in pods["items"]]})
    info = {}
    for app, svc in SERVICES.items():
        target = f"deploy/spin-{app}"
        lib = kubectl("-n", "spinnaker", "exec", target, "--", "sh", "-c",
                      f"ls /opt/{svc}/lib | grep -E '^({svc}|kork|fiat|keiko)' ; java -version 2>&1", check=False)
        info[app] = {"libAndJava": lib.splitlines()}
    info["clouddriver"]["kubectl"] = kubectl("-n", "spinnaker", "exec", "deploy/spin-clouddriver", "--",
                                             "kubectl", "version", "--client", check=False).splitlines()
    info["clouddriver"]["tools"] = kubectl("-n", "spinnaker", "exec", "deploy/spin-clouddriver", "--", "sh", "-c",
                                           "ls /usr/local/bin; cat /etc/os-release | head -3", check=False).splitlines()
    if "rosco" in info:
        info["rosco"]["kustomize"] = kubectl("-n", "spinnaker", "exec", "deploy/spin-rosco", "--", "sh", "-c",
                                             "which kustomize; kustomize version; helm version 2>&1 | head -2",
                                             check=False).splitlines()
    dump(OUT / "service-runtime-info.json", info)
    dump(OUT / "spinnaker-config.yaml", kubectl("-n", "spinnaker", "get", "configmap", "spinnaker-config", "-o", "yaml"))
    dump(OUT / "spinnaker-deployments.yaml", kubectl("-n", "spinnaker", "get", "deployments", "-o", "yaml"))
    dump(OUT / "kubernetes-version.json", json.loads(kubectl("version", "-o", "json")))


if __name__ == "__main__":
    main()
