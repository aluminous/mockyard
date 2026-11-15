"""Python client matrix: every case in clients/pycases.py under several launch settings."""
import base64
import concurrent.futures
import json
import os
import subprocess

import lab

SYNC = ["getaddrinfo_fqdn", "getaddrinfo_short_name", "gethostbyname", "getaddrinfo_nxdomain",
        "socket_create_connection", "urllib_request", "requests_lib", "urllib3_lib", "httpx_sync",
        "kubernetes_client", "grpcio", "dnspython_resolver", "dnspython_short_name",
        "dnspython_query_explicit_server", "dnspython_query_laptop_resolver", "udp_socket"]
ASYNC = ["asyncio_open_connection", "loop_getaddrinfo", "httpx_async", "aiohttp_default",
         "aiohttp_threaded_resolver", "aiodns_lib", "dnspython_async", "dnspython_async_short_name", "dnspython_async_query_explicit",
         "asyncio_datagram"]
# (label, extra env, cases or None for all, loops)
CONFIGS = [
    ("no bridge", "none", {}, None, ["asyncio"]),
    ("preload (socket layer only)", "preload", {}, None, ["asyncio"]),
    ("preload, explicit uvloop loop, uvloop hidden (default)", "preload", {}, ASYNC, ["uvloop"]),
    ("preload, uvloop allowed (MOCKYARD_DEV_HIDE=)", "preload", {"MOCKYARD_DEV_HIDE": ""}, ASYNC, ["uvloop"]),
    ("EVAL preload + uvloop method wrappers", "preload", {"MOCKYARD_DEV_HIDE": "", "MOCKYARD_DEV_UVLOOP": "patch-eval"},
     ASYNC, ["uvloop"]),
    ("preload, MOCKYARD_DEV_HIDE=uvloop,aiodns", "preload", {"MOCKYARD_DEV_HIDE": "uvloop,aiodns"},
     ["aiohttp_default", "aiodns_lib"], ["asyncio"]),
    ("grpc_proxy only (no preload)", "none", {"grpc_proxy": "http://127.0.0.1:{agent}"}, ["grpcio"], ["asyncio"]),
    ("preload + grpc_proxy", "preload", {"grpc_proxy": "http://127.0.0.1:{agent}"}, ["grpcio"], ["asyncio"]),
    ("HTTP(S)_PROXY only (no preload)", "none",
     {"HTTP_PROXY": "http://127.0.0.1:{agent}", "HTTPS_PROXY": "http://127.0.0.1:{agent}",
      "NO_PROXY": "localhost,127.0.0.1"},
     ["urllib_request", "requests_lib", "httpx_sync", "httpx_async", "aiohttp_default", "kubernetes_client"],
     ["asyncio"]),
    ("ALL_PROXY=socks5h only (no preload)", "none", {"ALL_PROXY": "socks5h://127.0.0.1:{agent}"},
     ["requests_lib", "httpx_sync"], ["asyncio"]),
]


def write_kubeconfig(env):
    ca = base64.b64encode(open(os.path.join(env.certdir, "ca.crt"), "rb").read()).decode()
    path = os.path.join(lab.OUT, "kubeconfig-from-pod.yaml")
    # Exactly what the pod would carry: cluster-internal server name, CA data, token.
    open(path, "w").write(f"""apiVersion: v1
kind: Config
clusters:
- name: kind-target-a
  cluster:
    server: https://target-a-control-plane:6443
    certificate-authority-data: {ca}
contexts:
- name: kind-target-a
  context:
    cluster: kind-target-a
    user: kind-target-a
current-context: kind-target-a
users:
- name: kind-target-a
  user:
    token: test-token
""")
    return path


def run_case(env, kubeconfig, label, kind, extra, case, loop):
    base = env.dev_env() if kind == "preload" else env.base_env()
    e = dict(os.environ)
    e.pop("MOCKYARD_DEV_AGENT", None)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "grpc_proxy"):
        e.pop(k, None)
    e.update(base)
    e["KUBECONFIG"] = kubeconfig
    e.update({k: v.format(agent=env.agent_port) for k, v in extra.items()})
    try:
        p = subprocess.run([lab.VENV_PY, os.path.join(lab.HERE, "clients", "pycases.py"), case, loop], env=e,
                           capture_output=True, text=True, timeout=40)
        line = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
        res = json.loads(line[-1]) if line else {"ok": False, "error": f"no output; rc {p.returncode}; "
                                                                     f"{p.stderr[-300:]}"}
        warns = [ln for ln in p.stderr.splitlines() if "[mockyard-dev] WARNING" in ln]
        if warns:
            res["warning"] = warns[0][:200]
    except subprocess.TimeoutExpired:
        res = {"ok": False, "error": "timeout after 40s (hang)"}
    return {"config": label, "case": case, "loop": loop, **res}


def run_matrix(env):
    kc = write_kubeconfig(env)
    jobs = []
    for label, kind, extra, cases, loops in CONFIGS:
        for c in cases or (SYNC + ASYNC):
            for lp in (loops if c in ASYNC else ["-"]):
                jobs.append((label, kind, extra, c, lp))
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda j: run_case(env, kc, *j), jobs))
    return results
