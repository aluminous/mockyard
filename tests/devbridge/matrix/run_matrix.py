"""Opt-in dev-bridge matrix against real libraries (not part of ``pytest``).

    uv run python tests/devbridge/matrix/run_matrix.py [--skip-install]

Builds its own venv under ``.tools/devbridge-matrix/venv`` from the pinned ``requirements.txt``
(PyPI; Python 3.13 via uv), starts the dev-bridge test lab (fake cluster in this process, the
product server and agent as processes), then runs:

* every client case in ``cases.py`` under several environments (product default, hide-switch
  variants, proxy-variable-only setups, no bridge);
* a FastAPI application under uvicorn/gunicorn launch styles, started through
  ``python -m mockyard.devbridge.run`` exactly as a developer would, with inbound calls through
  the server and outbound calls from its handlers;
* inbound port discovery (Service port mismatch, port 0 with ``--expose-observed``).

Prints a Markdown table, writes ``.tools/devbridge-matrix/results.json`` and exits 0 when every
outcome matches the expectation encoded below. Makes no request beyond 127.0.0.1 except where a
case deliberately runs without the bridge (it then asks the laptop's own resolver).
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from devbridge.conftest import (  # noqa: E402
    PY,
    FakeCluster,
    Lab,
    Proc,
    free_port,
    make_certs,
    wait_for,
)

from mockyard.devbridge.run import bridge_env  # noqa: E402

OUT = ROOT / ".tools" / "devbridge-matrix"
VENV = OUT / "venv"
VPY = VENV / "bin" / "python"
VBIN = VENV / "bin"

SYNC = ["getaddrinfo_fqdn", "getaddrinfo_short_name", "gethostbyname", "getaddrinfo_nxdomain",
        "socket_create_connection", "urllib_request", "requests_lib", "urllib3_lib",
        "httpx_sync", "kubernetes_client", "grpcio", "dnspython_resolver",
        "dnspython_short_name", "dnspython_query_explicit_server",
        "dnspython_query_laptop_resolver", "udp_socket"]
ASYNC = ["asyncio_open_connection", "loop_getaddrinfo", "httpx_async", "aiohttp_default",
         "aiohttp_threaded_resolver", "aiodns_lib", "dnspython_async",
         "dnspython_async_short_name", "dnspython_async_query_explicit", "asyncio_datagram"]

# (label, environment kind, extra variables, cases or None for all, loops)
CONFIGS: list[tuple[str, str, dict[str, str], list[str] | None, list[str]]] = [
    ("no bridge", "none", {}, None, ["asyncio"]),
    ("product default (preload, hide uvloop, proxy variables)", "bridge", {}, None, ["asyncio"]),
    ("preload without grpc_proxy", "bridge",  # gRPC also reads the lowercase ones
     {"grpc_proxy": None, "http_proxy": None, "https_proxy": None}, ["grpcio"], ["asyncio"]),
    ("explicit uvloop loop, uvloop hidden (default)", "bridge", {}, ASYNC, ["uvloop"]),
    ("explicit uvloop loop, MOCKYARD_DEV_HIDE=", "bridge", {"MOCKYARD_DEV_HIDE": ""}, ASYNC,
     ["uvloop"]),
    ("MOCKYARD_DEV_HIDE=uvloop,aiodns", "bridge", {"MOCKYARD_DEV_HIDE": "uvloop,aiodns"},
     ["aiohttp_default", "aiodns_lib"], ["asyncio"]),
    ("grpc_proxy only (no preload)", "none", {"grpc_proxy": "{proxy}"}, ["grpcio"],
     ["asyncio"]),
    ("HTTP(S)_PROXY only (no preload)", "none",
     {"HTTP_PROXY": "{proxy}", "HTTPS_PROXY": "{proxy}", "NO_PROXY": "localhost,127.0.0.1"},
     ["urllib_request", "requests_lib", "httpx_sync", "httpx_async", "aiohttp_default",
      "kubernetes_client"], ["asyncio"]),
    ("ALL_PROXY=socks5h only (no preload)", "none", {"ALL_PROXY": "socks5h://{proxy_hostport}"},
     ["requests_lib", "httpx_sync"], ["asyncio"]),
]

PRODUCT = "product default"
EXPECT_FAIL = {
    (PRODUCT, "aiohttp_default"): "aiodns installed: c-ares bypasses the bridge",
    (PRODUCT, "aiodns_lib"): "c-ares",
    (PRODUCT, "dnspython_short_name"): "dnspython applies the laptop's search list",
    (PRODUCT, "dnspython_async_short_name"): "dnspython applies the laptop's search list",
    ("preload without grpc_proxy", "grpcio"): "gRPC C core",
    ("MOCKYARD_DEV_HIDE=uvloop,aiodns", "aiodns_lib"): "hidden",
    ("HTTP(S)_PROXY only", "aiohttp_default"): "aiohttp ignores proxy variables (trust_env)",
    ("ALL_PROXY=socks5h", "requests_lib"): "no SOCKS extra installed",
    ("ALL_PROXY=socks5h", "httpx_sync"): "no SOCKS extra installed",
}
EXPECT_ALL_FAIL = ("explicit uvloop loop", "no bridge")
EXPECT_OK_ANYWAY = {("no bridge", "getaddrinfo_nxdomain")}


def expected_ok(config: str, case: str) -> bool:
    if (config, case) in EXPECT_OK_ANYWAY:
        return True
    if config.startswith(EXPECT_ALL_FAIL):
        return False
    return not any(config.startswith(c) and case == k for c, k in EXPECT_FAIL)


# ----------------------------------------------------------------------------- setup


def ensure_venv(skip_install: bool) -> str:
    if not VPY.exists():
        subprocess.run(["uv", "venv", "-q", str(VENV), "--python", "3.13"], check=True)
    if not skip_install:
        subprocess.run(["uv", "pip", "install", "-q", "--python", str(VPY), "-r",
                        str(HERE / "requirements.txt")], check=True)
    return subprocess.run([str(VPY), "--version"], capture_output=True, text=True,
                          check=True).stdout.strip()


def write_kubeconfig(certdir: Path) -> Path:
    ca = base64.b64encode((certdir / "ca.crt").read_bytes()).decode()
    path = OUT / "kubeconfig-from-pod.yaml"
    path.write_text(f"""apiVersion: v1
kind: Config
clusters:
- name: kind-target-a
  cluster:
    server: https://target-a-control-plane:6443
    certificate-authority-data: {ca}
contexts:
- name: kind-target-a
  context: {{cluster: kind-target-a, user: kind-target-a}}
current-context: kind-target-a
users:
- name: kind-target-a
  user: {{token: test-token}}
""")
    return path


def base_env(certdir: Path, kubeconfig: Path) -> dict[str, str]:
    drop = ("MOCKYARD_DEV", "PYTHONPATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "GRPC_PROXY", "VIRTUAL_ENV", "UVICORN_")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    env.update({"SSL_CERT_FILE": str(certdir / "ca.crt"),
                "REQUESTS_CA_BUNDLE": str(certdir / "ca.crt"), "KUBECONFIG": str(kubeconfig)})
    return env


# ----------------------------------------------------------------------------- client cases


def run_case(lab: Lab, base: dict[str, str], label: str, kind: str, extra: dict[str, Any],
             case: str, loop: str) -> dict[str, Any]:
    env = dict(base)
    if kind == "bridge":
        env.update(bridge_env(lab.control, lab.proxy_port()))
    proxy_port = lab.proxy_port()
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v.format(proxy=f"http://127.0.0.1:{proxy_port}",
                              proxy_hostport=f"127.0.0.1:{proxy_port}")
    try:
        p = subprocess.run([str(VPY), str(HERE / "cases.py"), case, loop], env=env,
                           capture_output=True, text=True, timeout=45)
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
        res = json.loads(lines[-1]) if lines else {
            "ok": False, "error": f"no output; exit {p.returncode}; {p.stderr[-300:]}"}
        notes = [ln for ln in p.stderr.splitlines() if ln.startswith("[mockyard-dev]")]
        if notes:
            res["notice"] = notes[0][:160]
    except subprocess.TimeoutExpired:
        res = {"ok": False, "error": "timeout after 45s (hang)"}
    return {"config": label, "case": case, "loop": loop, **res}


def run_cases(lab: Lab, base: dict[str, str]) -> list[dict[str, Any]]:
    jobs = []
    for label, kind, extra, cases, loops in CONFIGS:
        for c in cases or (SYNC + ASYNC):
            for lp in (loops if c in ASYNC else ["-"]):
                jobs.append((label, kind, extra, c, lp))
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        return list(ex.map(lambda j: run_case(lab, base, *j), jobs))


# ----------------------------------------------------------------------------- uvicorn


def call(port: int, method: str, path: str, body: bytes | None = None, timeout: float = 30,
         host: str = "127.0.0.1") -> tuple[int, Any]:
    c = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        c.request(method, path, body=body, headers={"Host": "my-service"})
        r = c.getresponse()
        d = r.read()
    finally:
        c.close()
    return r.status, json.loads(d) if d.startswith(b"{") else d


LAUNCHES: list[tuple[str, Any, dict[str, str], str]] = [
    # label, argv(app_port), extra env for `run`, --hide
    ("uvicorn CLI (default: uvloop hidden)",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p)], {}, "uvloop"),
    ("uvicorn CLI, uvloop allowed (--hide '')",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p)], {}, ""),
    ("uvicorn CLI, uvloop allowed + UVICORN_LOOP=asyncio",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p)],
     {"UVICORN_LOOP": "asyncio"}, ""),
    ("python main.py (uvicorn.run), default",
     lambda p: [str(VPY), "main.py", str(p)], {}, "uvloop"),
    ("python main.py, uvloop allowed + UVICORN_LOOP=asyncio",
     lambda p: [str(VPY), "main.py", str(p)], {"UVICORN_LOOP": "asyncio"}, ""),
    ("uvicorn CLI --reload, default",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p), "--reload"], {},
     "uvloop"),
    ("uvicorn CLI --workers 2, default",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p), "--workers", "2"], {},
     "uvloop"),
    ("gunicorn -k uvicorn_worker.UvicornWorker -w 2, default",
     lambda p: [str(VBIN / "gunicorn"), "-k", "uvicorn_worker.UvicornWorker", "-w", "2", "-b",
                f"127.0.0.1:{p}", "webapp:app"], {}, "uvloop"),
    ("uvicorn CLI, --hide uvloop,aiodns",
     lambda p: [str(VBIN / "uvicorn"), "webapp:app", "--port", str(p)], {}, "uvloop,aiodns"),
]


def start_run(lab: Lab, base: dict[str, str], argv: list[str], extra_env: dict[str, str],
              hide: str, agent_extra: list[str], cwd: Path, name: str) -> Proc:
    env = {**base, **extra_env}
    run_argv = [PY, "-m", "mockyard.devbridge.run", *lab.agent_argv(agent_extra),
                "--hide", hide, "--connect-timeout", "15", "--", *argv]
    proc = Proc(name, run_argv, lab._log(name), env=env, cwd=cwd)
    lab.procs.append(proc)
    return proc


def one_launch(cluster: FakeCluster, base: dict[str, str], apps: Path, label: str, argv: Any,
               extra: dict[str, str], hide: str, idx: int) -> dict[str, Any]:
    app_port, svc = free_port(), free_port()
    lab = Lab(cluster, _labdir(f"uv{idx}"), ports={svc: app_port}, laptop_dns=[])
    res: dict[str, Any] = {"launch": label}
    try:
        lab.start_server()
        run = start_run(lab, base, argv(app_port), extra, hide, [], apps, "run")
        wait_for(lambda: _ready(svc, run), 60, f"{label} ready")
        st, j = call(svc, "GET", "/hello")
        res["loop"] = j.get("loop")
        body = os.urandom(1 << 20)
        _, j2 = call(svc, "POST", "/webhook", body)
        t = time.monotonic()
        st3, _ = call(svc, "GET", "/slow?s=3")
        res["inbound"] = {"hello": st == 200,
                          "webhook 1 MiB": j2.get("sha256") == hashlib.sha256(body).hexdigest(),
                          "slow 3 s": st3 == 200 and time.monotonic() - t >= 3}
        res["outbound"] = {}
        for kind in ("httpx", "aiohttp", "raw", "dns"):
            _, j = call(svc, "GET", f"/out/{kind}")
            res["outbound"][kind] = "ok" if j.get("ok") else j.get("error", j)
        res["worker pids answering"] = len({call(svc, "GET", "/hello")[1]["pid"]
                                            for _ in range(8)})
        if "--reload" in argv(app_port):
            os.utime(apps / "webapp.py")  # uvicorn restarts its worker; the parent keeps the port
            ok = fail = 0
            t = time.monotonic()
            while time.monotonic() - t < 4:
                try:
                    ok += call(svc, "GET", "/hello", timeout=10)[0] == 200
                except (OSError, http.client.HTTPException):
                    fail += 1
                time.sleep(0.1)
            res["calls during reload"] = {"ok": ok, "failed": fail}
        status = lab.status()
        res["listen reported"] = any(x["port"] == app_port for x in status["listens"])
        res["notices"] = sorted({ln.split("] ", 1)[1].split(":")[0] for ln in
                                 run.text().splitlines() if ln.startswith("[mockyard-dev] ")
                                 and (" is imported" in ln or " is hidden" in ln)})
    except Exception as e:  # noqa: BLE001 - report and continue with the next launch
        res["error"] = repr(e)[:300]
        if lab.procs:
            res["log tail"] = lab.procs[-1].text()[-800:]
    finally:
        for p in reversed(lab.procs):
            if p.name == "run" and p.alive():
                os.kill(p.popen.pid, signal.SIGTERM)  # the run process only, as a terminal would
                try:
                    res["run exit on SIGTERM"] = p.popen.wait(20)
                except subprocess.TimeoutExpired:
                    res["run exit on SIGTERM"] = "did not exit in 20s"
        lab.close()
    return res


def _ready(svc: int, run: Proc) -> bool:
    if not run.alive():
        raise RuntimeError(f"run exited {run.popen.returncode}: {run.text()[-600:]}")
    try:
        return call(svc, "GET", "/hello", timeout=2)[0] == 200
    except (OSError, http.client.HTTPException):
        return False


def discovery(cluster: FakeCluster, base: dict[str, str], apps: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    # 1. The Service targets a port the process does not use: remapped from the listen report.
    app_port, wrong, svc = free_port(), free_port(), free_port()
    lab = Lab(cluster, _labdir("disc1"), ports={svc: wrong}, laptop_dns=[])
    try:
        lab.start_server()
        run = start_run(lab, base, [str(VBIN / "uvicorn"), "webapp:app", "--port",
                                    str(app_port)], {}, "uvloop", [], apps, "run")
        wait_for(lambda: _ready(svc, run), 60, "remapped app")
        warn = [ln for ln in run.text().splitlines() if "WARNING: the Service targets" in ln]
        out["Service targets the wrong port"] = {"inbound ok": True,
                                                 "agent printed": warn[0] if warn else None}
    except Exception as e:  # noqa: BLE001
        out["Service targets the wrong port"] = {"error": repr(e)[:300]}
    finally:
        lab.close()
    # 2. No Service ports at all and the process listens on port 0: --expose-observed asks the
    #    server to listen on the reported port. Server and app share this host, so the server's
    #    inbound listener binds ::1 while the app holds 127.0.0.1 (a pod binds the same number).
    lab = Lab(cluster, _labdir("disc2"), laptop_dns=[])
    lab.server_args += ["--listen-host", "::1"]
    try:
        lab.start_server()
        run = start_run(lab, base, [str(VPY), "-u", "listen0.py"], {}, "uvloop",
                        ["--expose-observed"], apps, "run")
        port = int(wait_for(lambda: [ln for ln in run.text().splitlines() if ln.isdigit()],
                            30, "listen0 port")[0])
        wait_for(lambda: any(e["data"]["port"] == port for e in lab.server_events("listening")),
                 15, "server listener")
        st, body = call(port, "GET", "/", host="::1")
        out["port 0, no Service ports, --expose-observed"] = {
            "reported port": port, "inbound ok": st == 200 and body == b"ok"}
    except Exception as e:  # noqa: BLE001
        out["port 0, no Service ports, --expose-observed"] = {"error": repr(e)[:300]}
    finally:
        lab.close()
    return out


def _labdir(name: str) -> Path:
    d = OUT / "labs" / name
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


# ----------------------------------------------------------------------------- main


def main() -> int:
    skip = "--skip-install" in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    results: dict[str, Any] = {"python": ensure_venv(skip)}
    print(f"venv: {results['python']}", flush=True)
    certdir = make_certs(OUT / "certs")
    assert certdir is not None, "openssl is needed for the matrix"
    cluster = FakeCluster(certdir)
    cluster.start()
    grpc_port = free_port()
    lab = Lab(cluster, _labdir("cases"), laptop_dns=[])
    apps = OUT / "apps"
    shutil.rmtree(apps, ignore_errors=True)
    shutil.copytree(HERE / "apps", apps)
    failures: list[str] = []
    try:
        grpc = Proc("grpc", [str(VPY), "-u", str(apps / "grpc_target.py"), str(grpc_port)],
                    lab._log("grpc"))
        lab.procs.append(grpc)
        wait_for(lambda: "grpc ready" in grpc.text(), 20, "grpc target")
        lab.server_args += ["--map-address", f"10.96.0.16:50051=127.0.0.1:{grpc_port}"]
        lab.start_server()
        lab.start_agent()
        base = base_env(certdir, write_kubeconfig(certdir))
        t = time.monotonic()
        results["cases"] = run_cases(lab, base)
        print(f"client cases: {len(results['cases'])} runs in {time.monotonic() - t:.0f}s",
              flush=True)
        lab.close()
        t = time.monotonic()
        results["uvicorn"] = [one_launch(cluster, base, apps, *launch, idx)
                              for idx, launch in enumerate(LAUNCHES)]
        print(f"launch styles: {time.monotonic() - t:.0f}s", flush=True)
        results["discovery"] = discovery(cluster, base, apps)
    finally:
        lab.close()
        cluster.stop()

    print("\n| Environment | Case | Loop | Outcome | Detail |\n|---|---|---|---|---|")
    for r in results["cases"]:
        exp = expected_ok(r["config"], r["case"])
        if r["ok"] != exp:
            failures.append(f"{r['config']} / {r['case']} / {r['loop']}: {r}")
        mark = "works" if r["ok"] else "fails"
        if r["ok"] != exp:
            mark += " (UNEXPECTED)"
        detail = (r.get("detail") or r.get("error") or "").replace("|", "/")[:90]
        print(f"| {r['config']} | {r['case']} | {r['loop']} | {mark} | {detail} |")
    print("\n| Launch | Loop | Inbound | Outbound httpx/raw/dns | aiohttp | listen seen | "
          "notices | run exit |\n|---|---|---|---|---|---|---|---|")
    for u in results["uvicorn"]:
        if "error" in u:
            failures.append(f"launch {u['launch']}: {u['error']}")
            print(f"| {u['launch']} | ERROR {u['error'][:80]} |||||||")
            continue
        inbound = all(u["inbound"].values())
        core = {k: v for k, v in u["outbound"].items() if k != "aiohttp"}
        core_ok = all(v == "ok" for v in core.values())
        bypass = "allowed" in u["launch"] and u["loop"].startswith("uvloop")
        if not inbound or core_ok == bypass:
            failures.append(f"launch {u['launch']}: {u}")
        aio_expected = "aiodns" in u["launch"] and not bypass
        if (u["outbound"]["aiohttp"] == "ok") != aio_expected:
            failures.append(f"launch {u['launch']}: aiohttp {u['outbound']['aiohttp']}")
        reload = f" reload {u['calls during reload']}" if "calls during reload" in u else ""
        print(f"| {u['launch']} | {u['loop']} | {'ok' if inbound else 'FAIL'}{reload} | "
              f"{'ok' if core_ok else 'fail: ' + str(core)[:60]} | "
              f"{'ok' if u['outbound']['aiohttp'] == 'ok' else 'fails'} | "
              f"{u['listen reported']} | {', '.join(u['notices'])} | "
              f"{u.get('run exit on SIGTERM')} |")
    print()
    for k, v in results["discovery"].items():
        print(f"port discovery: {k}: {v}")
        if "error" in v or not v.get("inbound ok"):
            failures.append(f"discovery {k}: {v}")
    results["failures"] = failures
    results["seconds"] = round(time.monotonic() - started)
    (OUT / "results.json").write_text(json.dumps(results, indent=1, default=str))
    print(f"\n{'PASS: every outcome as expected' if not failures else 'FAIL:'} "
          f"({results['seconds']}s, results in {OUT / 'results.json'})")
    for f in failures:
        print("  " + f[:400])
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
