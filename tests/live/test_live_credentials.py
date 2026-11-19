"""Least-privilege `kubeconfigs` entries, live: `examples/topologies/least-privilege.yaml` (a
modern hub, a modern target and a legacy 1.21 target, no components), environment
`creds-lp` (MOCKYARD_CREDS_ENV).

Per cluster: a PVC binds and a pod writes to it (Kind's storage helper, whose layer blobs the
node-image prune keeps). Per target, with the token, CA and server files: the allowed verb
works from the hub (files Secret mounted in a pod) and from this machine (host files); other
verbs and namespaces are 403; `can-i` lists the rule; the role your manifests define is bound;
rotation makes the old token 401 (within the API server's 10 s token cache) and the
rewritten files work.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from live_support import EXAMPLES, PY_IMAGE, REPO, leftovers, pvc_write_read, run_pod

from mockyard.cluster import Environment
from mockyard.core.readiness import wait_until

pytestmark = [pytest.mark.live, pytest.mark.timeout(1200)]
NAME = os.environ.get("MOCKYARD_CREDS_ENV", "creds-lp")
READER = "tool/reader-kubeconfig"
CONTEXTS = {"prod-a": "target-a", "prod-b": "target-b"}


@pytest.fixture(scope="module")
def env() -> Iterator[Environment]:
    e = Environment.load(EXAMPLES / "least-privilege.yaml", workspace=REPO, name=NAME)
    e.down(purge=True)
    try:
        result = e.up()
        print(f"\nleast-privilege up: {result.seconds:.1f}s")
        for key in CONTEXTS.values():  # in the namespace the rules are bound in
            e.cluster(key).kubectl.apply([{
                "apiVersion": "v1", "kind": "ConfigMap",
                "metadata": {"name": "settings", "namespace": "demo"}, "data": {"k": key}}])
        yield e
    finally:
        e.down(purge=True)
        assert leftovers(f"my-{NAME}-", f"mockyard-{NAME}") == ([], False)


def call(folder: Path, ctx: str, path: str, token: str | None = None) -> int:
    """GET `path` with the files of `ctx`, TLS verified against its CA; the HTTP status."""
    ctx_ssl = ssl.create_default_context(cafile=str(folder / f"{ctx}.ca.crt"))
    server = (folder / f"{ctx}.server").read_text()
    req = urllib.request.Request(server + path, headers={
        "Authorization": f"Bearer {token or (folder / f'{ctx}.token').read_text()}"})
    try:
        with urllib.request.urlopen(req, context=ctx_ssl, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_pvc_binds_in_every_cluster(env: Environment) -> None:
    for h in env.clusters.values():
        assert pvc_write_read(h.kubectl) == "written", h.key


def test_files_from_the_hub_allow_only_the_rules(env: Environment) -> None:
    code = (
        "import json,ssl,urllib.request,urllib.error\n"
        "out={}\n"
        "for ctx in ('prod-a','prod-b'):\n"
        "  d='/creds/'+ctx\n"
        "  c=ssl.create_default_context(cafile=d+'.ca.crt')\n"
        "  s=open(d+'.server').read(); t=open(d+'.token').read()\n"
        "  for p in ('/api/v1/namespaces/demo/configmaps','/api/v1/namespaces/demo/secrets',"
        "'/api/v1/namespaces/default/configmaps'):\n"
        "    r=urllib.request.Request(s+p,headers={'Authorization':'Bearer '+t})\n"
        "    try: out[ctx+p]=urllib.request.urlopen(r,context=c,timeout=20).status\n"
        "    except urllib.error.HTTPError as e: out[ctx+p]=e.code\n"
        "print(json.dumps(out))\n")
    logs = run_pod(env.hub.kubectl, "tool", {
        "image": PY_IMAGE, "command": ["python3", "-c", code],
        "volumeMounts": [{"name": "c", "mountPath": "/creds", "readOnly": True}]},
        volumes=[{"name": "c", "secret": {"secretName": "reader-clusters"}}], prefix="creds")
    got = json.loads(logs.strip().splitlines()[-1])
    for ctx in CONTEXTS:
        assert got[f"{ctx}/api/v1/namespaces/demo/configmaps"] == 200, got
        assert got[f"{ctx}/api/v1/namespaces/demo/secrets"] == 403, got
        assert got[f"{ctx}/api/v1/namespaces/default/configmaps"] == 403, got


def test_host_files_can_i_and_user_role(env: Environment) -> None:
    folder = env.host_credential_files(READER)
    for ctx in CONTEXTS:
        assert call(folder, ctx, "/api/v1/namespaces/demo/configmaps") == 200
        assert call(folder, ctx, "/api/v1/namespaces/demo/secrets") == 403
    listing = env.can_i(READER, namespace="demo")
    assert set(listing) == set(CONTEXTS)
    for text in listing.values():
        assert any(line.startswith("configmaps ") and "[get list]" in line
                   for line in text.splitlines()), text
    # The auditor entry is bound to tool-auditor, which target_setup defines.
    audit = env.host_credential_files("tool/auditor-kubeconfig")
    for ctx in CONTEXTS:
        assert call(audit, ctx, "/api/v1/namespaces") == 200
        assert call(audit, ctx, "/api/v1/namespaces/demo/configmaps") == 403


def test_rotation_invalidates_the_old_token(env: Environment) -> None:
    folder = env.host_credential_files(READER)
    old = {ctx: (folder / f"{ctx}.token").read_text() for ctx in CONTEXTS}
    res = env.rotate_credentials(READER)
    assert sorted(res["rotated"]) == ["target-a", "target-b"]
    assert str(folder) in res["host_files"]
    for ctx in CONTEXTS:
        new = (folder / f"{ctx}.token").read_text()
        assert new != old[ctx]
        t0 = time.monotonic()  # the API server caches a token's authentication for 10 s
        wait_until(lambda c=ctx: call(folder, c, "/api/v1/namespaces/demo/configmaps",
                                      token=old[c]) == 401 or None, timeout=40, interval=1,
                   what=f"old token rejected in {ctx}")
        print(f"\n{ctx}: old token rejected {time.monotonic() - t0:.1f}s after rotation")
        assert call(folder, ctx, "/api/v1/namespaces/demo/configmaps") == 200
    secret = env.hub.kubectl.get_json("secret", "reader-clusters", namespace="tool")
    assert base64.b64decode(secret["data"]["prod-a.token"]).decode() == \
        (folder / "prod-a.token").read_text()
    env.rotate_credentials(READER, revoke=True)
    wait_until(lambda: call(folder, "prod-b", "/api/v1/namespaces/demo/configmaps") == 401
               or None, timeout=40, interval=1, what="revoked token rejected")
    env.wire()  # wire issues a token again
    folder = env.host_credential_files(READER)
    assert call(folder, "prod-b", "/api/v1/namespaces/demo/configmaps") == 200
