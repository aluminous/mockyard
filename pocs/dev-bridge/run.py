"""dev-bridge PoC entry point.

  python3 pocs/dev-bridge/run.py [--short-stall]

Builds the PoC venv under out/ (pinned requirements.txt, PyPI only), proves the laptop cannot resolve
the cluster names, starts a fake cluster + bridge server + agent as local processes, then runs:
relay tests (TCP/UDP/SOCKS/HTTP proxy/inbound, 100 MB, half-close, refusals, restarts, 120 s stall,
latency), the Python client matrix, uvicorn/FastAPI launch styles and inbound port discovery.
Writes out/results.json; exits 0 when every expectation holds. Kills everything it started.
"""
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lab  # noqa: E402

NAMES = ["catalog.corp.test", "gate", "ghes.acme.test", "target-a-control-plane", "echo.default.svc.cluster.local",
         "grpc.corp.test"]

# Expected outcomes of the matrix. Default: ok under every bridge config, fail under "no bridge".
EXPECT_FAIL = {
    # (config prefix, case) -> reason (asserted to fail)
    ("preload (socket layer only)", "grpcio"): "C core",
    ("preload (socket layer only)", "aiohttp_default"): "aiodns/c-ares",
    ("preload (socket layer only)", "aiodns_lib"): "c-ares",
    ("preload (socket layer only)", "dnspython_short_name"): "laptop search list",
    ("preload (socket layer only)", "dnspython_async_short_name"): "laptop search list",
    ("preload, MOCKYARD_DEV_HIDE=uvloop,aiodns", "aiodns_lib"): "hidden",
    ("HTTP(S)_PROXY only", "aiohttp_default"): "trust_env off",
    ("ALL_PROXY=socks5h", "requests_lib"): "no socks extra",
    ("ALL_PROXY=socks5h", "httpx_sync"): "no socks extra",
}
EXPECT_ALL_FAIL = ["preload, explicit uvloop loop, uvloop hidden", "preload, uvloop allowed"]
EXPECT_OK_ANYWAY = {("no bridge", "getaddrinfo_nxdomain")}
REPORT_ONLY = ["EVAL"]


def expected_ok(r):
    c, k = r["config"], r["case"]
    if any(c.startswith(p) for p in REPORT_ONLY):
        return None
    if (c, k) in EXPECT_OK_ANYWAY:
        return True
    if c == "no bridge":
        return False
    if any(c.startswith(p) for p in EXPECT_ALL_FAIL):
        return False
    if any(c.startswith(p) and k == case for p, case in EXPECT_FAIL):
        return False
    return True


def ensure_venv():
    py = lab.VENV_PY
    if not os.path.exists(py):
        subprocess.run(["uv", "venv", "-q", os.path.join(lab.OUT, "venv"), "--python", "3.13"], check=True)
    subprocess.run(["uv", "pip", "install", "-q", "--python", py, "-r", os.path.join(HERE, "requirements.txt")],
                   check=True)
    return subprocess.run([py, "--version"], capture_output=True, text=True).stdout.strip()


def main():
    short = "--short-stall" in sys.argv
    os.makedirs(os.path.join(lab.OUT, "logs"), exist_ok=True)
    for f in os.listdir(os.path.join(lab.OUT, "logs")):
        os.unlink(os.path.join(lab.OUT, "logs", f))
    failures = []
    R = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "python": ensure_venv()}
    print(f"venv ready: {R['python']}")

    # 0. the laptop's own resolver does not know the cluster names
    local = {}
    for n in NAMES:
        try:
            socket.getaddrinfo(n, 80)
            local[n] = "RESOLVED (unexpected)"
            failures.append(f"laptop resolves {n}")
        except socket.gaierror as e:
            local[n] = f"gaierror {e.errno}"
    R["laptop_resolver"] = local
    print(f"[ok] laptop resolver does not know {len(NAMES)} cluster names" if not failures else local)

    # 1. relay tests (+ matrix and uvicorn tests while the 120 s stall runs)
    import matrix
    import relay_tests
    import uvicorn_tests

    def during(relay_env):
        t = time.time()
        menv = lab.Env("mx", fake=relay_env)
        R["matrix"] = matrix.run_matrix(menv)
        lab.stop(menv.agent)
        lab.stop(menv.server)
        print(f"  matrix done in {time.time() - t:.0f}s ({len(R['matrix'])} runs)", flush=True)
        t = time.time()
        R["uvicorn"], R["port_discovery"] = uvicorn_tests.run_all(relay_env)
        print(f"  uvicorn tests done in {time.time() - t:.0f}s", flush=True)

    R["relay"], _ = relay_tests.run_all(10 if short else 120, during=during)

    # ---- verdicts ----
    for name, v in R["relay"].items():
        print(f"[{'ok' if v.get('ok') else 'FAIL'}] relay {name}")
        if not v.get("ok"):
            failures.append(f"relay {name}: {v}")
    for r in R["matrix"]:
        exp = expected_ok(r)
        mark = "info" if exp is None else ("ok" if r["ok"] == exp else "UNEXPECTED")
        if mark == "UNEXPECTED":
            failures.append(f"matrix {r['config']} / {r['case']} / {r['loop']}: {r}")
        print(f"[{mark}] {r['config'][:44]:44} {r['case'][:30]:30} {r['loop']:7} "
              f"{'works' if r['ok'] else 'fails'}: {(r.get('detail') or r.get('error') or '')[:90]}")
    for u in R["uvicorn"]:
        inbound_ok = "error" not in u and all(u["inbound"].values())
        print(f"[{'ok' if inbound_ok else 'FAIL'}] {u['launch'][:60]:60} loop={u.get('loop')} "
              f"out={u.get('outbound from handler')}")
        if not inbound_ok:
            failures.append(f"uvicorn {u['launch']}: {u}")
        exp_out_ok = "uvloop allowed (MOCKYARD_DEV_HIDE=)" not in u["launch"] and "main.py, uvloop allowed" not in u[
            "launch"] and not u["launch"].startswith("EVAL")
        if exp_out_ok and "error" not in u:
            bad = [k for k, v in u["outbound from handler"].items() if v != "ok" and not (
                k == "aiohttp" and "aiodns" not in u["launch"])]
            if bad:
                failures.append(f"uvicorn outbound {u['launch']}: {bad}")
    for k, v in R["port_discovery"].items():
        good = v.get("ok") is True or v.get("inbound call ok") is True
        print(f"[{'ok' if good else 'FAIL'}] port discovery: {k}: {v}")
        if not good:
            failures.append(f"port discovery {k}")
    R["failures"] = failures
    json.dump(R, open(os.path.join(lab.OUT, "results.json"), "w"), indent=1, default=str)
    return failures


if __name__ == "__main__":
    rc = 1
    try:
        failures = main()
        rc = 0 if not failures else 1
        print("\nPASS: all expectations held" if rc == 0 else "\nFAIL:\n  " + "\n  ".join(failures))
    finally:
        lab.stop_all()
        time.sleep(0.5)
        leftovers = subprocess.run(
            ["pgrep", "-f", r"dev-bridge/out/venv|bridge_server\.py|bridge_agent\.py|fakecluster\.py|grpc_target\.py"],
            capture_output=True, text=True).stdout
        mine = [p for p in leftovers.split() if p and int(p) != os.getpid()]
        if mine:
            print(f"leftover processes: {mine}; killing")
            subprocess.run(["kill", "-9", *mine])
            rc = 1
        else:
            print("cleanup: no PoC processes left running")
    sys.exit(rc)
