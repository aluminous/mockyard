#!/usr/bin/env python3
"""Jenkins image = stock jenkins/jenkins + one appended layer of pinned plugin files (PoC).

    jenkins_plugins.py PLUGINS_TXT NEW_NAME --out ARCHIVE

PLUGINS_TXT holds `name:version` lines that are already the full dependency closure (no
resolution is done here). Checksums come from updates.jenkins.io/current/plugin-versions.json
(sha256, base64, per version). Each file is downloaded with the system curl from
updates.jenkins.io/download/plugins/<name>/<version>/<name>.hpi (redirects to a mirror; no
credentials involved, so plain `curl -L` is fine), verified, cached content-addressed, and
written as /usr/share/jenkins/ref/plugins/<name>.jpi owned 1000:0 (jenkins.sh copies ref/ into
JENKINS_HOME on start, which is what jenkins-plugin-cli output relies on too).
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import append_layer as al  # noqa: E402
import oci_pull as oci  # noqa: E402

BASE = ("docker.io/jenkins/jenkins:2.426.1-lts-jdk17"
        "@sha256:c2323612c5da6a2d37f2cd6147b004a4ccceca223a85c07c70bb7ae1f663666a")
UC = "https://updates.jenkins.io"


def curl_get(url: str, out: Path):
    subprocess.run(["curl", "-sS", "-f", "-L", "--retry", "3", "-o", str(out), url], check=True)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("plugins_txt", type=Path)
    ap.add_argument("new_name")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--platform", default="linux/arm64")
    a = ap.parse_args(argv)
    cache = oci.Cache()
    pv_path = cache.root / "jenkins-plugin-versions.json"
    if not pv_path.exists():
        curl_get(f"{UC}/current/plugin-versions.json", pv_path)
    pv = json.loads(pv_path.read_text())["plugins"]
    entries = []
    for line in a.plugins_txt.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, version = line.split(":", 1)
        meta = pv.get(name, {}).get(version)
        if not meta or not meta.get("sha256"):
            raise SystemExit(f"{name}:{version}: no sha256 in plugin-versions.json")
        digest = "sha256:" + base64.b64decode(meta["sha256"]).hex()
        if not cache.has(digest):
            tmp = cache.tmp / f"{name}-{version}.hpi"
            curl_get(meta["url"], tmp)
            cache.put_file(tmp, digest)          # raises on checksum mismatch
        entries.append((f"usr/share/jenkins/ref/plugins/{name}.jpi", cache.read(digest), 0o644))
    base = oci.pull(BASE, a.platform, cache)
    md = al.derive(base, cache, entries, uid=1000, gid=0,
                   comment=f"mockyard: {len(entries)} plugins from {a.plugins_txt.name}")
    oci.write_archive(a.out, cache, md, [a.new_name], "both")
    print(json.dumps({"plugins": len(entries), "layer_bytes": sum(len(e[1]) for e in entries),
                      "manifest": md, "archive": str(a.out)}))


if __name__ == "__main__":
    main()
