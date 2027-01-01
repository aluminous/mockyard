"""Scenario H (optional): `github/file` artifacts served by Mockyard's GHES emulator.

Starts the emulator on the host (port 18088) behind a recording proxy (port 18089),
pushes the reference manifests to acme/empty, and runs a pipeline with two deploy
stages: artifact account `ghes` (contents metadata -> download_url) and `ghes-raw`
(useContentAPI: raw media type). Pods reach the host as host.containers.internal.
Requires the Clouddriver github artifact accounts to carry the fixture token
ghp_alice_token_0002 (see the worktree manifest).

Writes fixtures/spinnaker/1.25.4/github-artifact/. Run: uv run python pocs/golden/h_github_artifact.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import common
import httpx
from common import APP, ensure_namespace, manual_trigger, plain_pipeline
from lib import REPO as MOCKYARD
from lib import deploy_stage, objects_yaml, session

HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
TOKEN = "ghp_alice_token_0002"
API = "http://host.containers.internal:18089/api/v3"


def main() -> None:
    data = OUT / "ghes-data"
    shutil.rmtree(data, ignore_errors=True)
    data.mkdir(parents=True)
    journal = OUT / "ghproxy-journal.json"
    journal.unlink(missing_ok=True)
    ghes = subprocess.Popen([sys.executable, "-m", "mockyard_emulators", "ghes", "serve", "--config", "fixtures/ghes/config",
                             "--data", str(data), "--port", "18088", "--host", "127.0.0.1"], cwd=MOCKYARD,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proxy = subprocess.Popen([sys.executable, str(HERE / "ghproxy.py"), "18089", "http://127.0.0.1:18088",
                              str(journal)])
    try:
        for _ in range(60):
            try:
                if httpx.get("http://127.0.0.1:18088/api/v3/repos/acme/empty").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        work = Path(tempfile.mkdtemp())
        (work / "manifests").mkdir()
        (work / "manifests/rollout.yaml").write_text(common.manifest("rollout.yaml", "golden-gh", REVISION="gh-1"))
        git = ["git", "-c", "user.email=golden@example.invalid", "-c", "user.name=golden"]
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
        subprocess.run([*git, "add", "."], cwd=work, check=True)
        subprocess.run([*git, "commit", "-qm", "gh manifests"], cwd=work, check=True)
        subprocess.run(["git", "push", "-q", f"http://alice:{TOKEN}@127.0.0.1:18088/acme/empty.git", "main"],
                       cwd=work, check=True)
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True,
                                check=True).stdout.strip()
        ensure_namespace("golden-gh", "golden-gh-raw")
        with session("github-artifact") as cap:
            common.ensure_app(cap)
            stages = []
            for i, (account, ns) in enumerate((("ghes", "golden-gh"), ("ghes-raw", "golden-gh-raw"))):
                art = {"type": "github/file", "name": "manifests/rollout.yaml",
                       "reference": f"{API}/repos/acme/empty/contents/manifests/rollout.yaml",
                       "version": commit, "artifactAccount": account}
                stages.append(deploy_stage(str(i + 1), f"Deploy via {account}", "target-a", art,
                                           namespaceOverride=ns, skipExpressionEvaluation=True))
            pipe = plain_pipeline("github-artifact", stages)
            cap.save("pipeline.json", pipe)
            common.save_and_wait(cap, pipe, record="save-pipeline")
            ex = cap.trigger(APP, "github-artifact", manual_trigger(), record="trigger")
            final = cap.poll(ex, name="run")
            for ns in ("golden-gh", "golden-gh-raw"):
                cap.save(f"run-objects-{ns}.yaml", objects_yaml(ns))
            time.sleep(1)
            cap.save("ghes-requests.json", {
                "note": "requests Clouddriver sent to the GHES emulator, recorded by ghproxy.py (host side)",
                "commit": commit, "requests": json.loads(journal.read_text()) if journal.exists() else []})
            cap.finish(extra={"execution": ex, "status": final.get("status"), "commit": commit})
    finally:
        proxy.terminate()
        ghes.terminate()


if __name__ == "__main__":
    main()
