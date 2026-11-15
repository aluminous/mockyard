"""Read the target clusters' API servers with the pod's kubeconfig, unchanged (a `mockyard dev`
command in tests/live/test_live_dev_bridge_three.py):

    python tests/live/kube_check.py <variable naming the kubeconfig path> <namespace>

For every context: GET /version and the namespace's Rollouts, with the context's own server
name, CA data and credentials. Prints `KUBE-RESULT {json}`.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import sys
import tempfile
import urllib.request

import yaml


def main() -> int:
    path = os.environ[sys.argv[1]]
    namespace = sys.argv[2]
    kc = yaml.safe_load(open(path).read())
    clusters = {c["name"]: c["cluster"] for c in kc["clusters"]}
    users = {u["name"]: u["user"] for u in kc["users"]}
    out = {"kubeconfig": path, "contexts": {}}
    for ctx in kc["contexts"]:
        cl, user = clusters[ctx["context"]["cluster"]], users[ctx["context"]["user"]]
        sslctx = ssl.create_default_context(
            cadata=base64.b64decode(cl["certificate-authority-data"]).decode())
        headers = {}
        if user.get("token"):
            headers["Authorization"] = f"Bearer {user['token']}"
        if user.get("client-certificate-data"):
            with tempfile.NamedTemporaryFile("w", delete=False) as cert, \
                    tempfile.NamedTemporaryFile("w", delete=False) as key:
                cert.write(base64.b64decode(user["client-certificate-data"]).decode())
                key.write(base64.b64decode(user["client-key-data"]).decode())
            sslctx.load_cert_chain(cert.name, key.name)
        got = {"server": cl["server"]}
        for what, url in (("version", "/version"),
                          ("rollouts", f"/apis/argoproj.io/v1alpha1/namespaces/{namespace}/"
                                       "rollouts")):
            req = urllib.request.Request(cl["server"] + url, headers=headers)
            with urllib.request.urlopen(req, context=sslctx, timeout=20) as resp:
                body = json.loads(resp.read())
            got[what] = (body.get("gitVersion") if what == "version"
                         else [i["metadata"]["name"] for i in body.get("items", [])])
        out["contexts"][ctx["name"]] = got
    print("KUBE-RESULT " + json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
