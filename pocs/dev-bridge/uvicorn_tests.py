"""uvicorn/FastAPI: inbound calls relayed from the cluster side, outbound calls made from request
handlers, under several launch styles; and inbound port discovery from the preload's listen reports."""
import hashlib
import http.client
import json
import os
import subprocess
import time

import lab

APPS = os.path.join(lab.HERE, "apps")
BIN = os.path.join(lab.OUT, "venv", "bin")


def call(port, method, path, body=None, timeout=30):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.request(method, path, body=body, headers={"Host": "my-service"})
    r = c.getresponse()
    d = r.read()
    c.close()
    return r.status, json.loads(d) if d.startswith(b"{") else d


def wait_http(port, timeout=30):
    t = time.time() + timeout
    while time.time() < t:
        try:
            if call(port, "GET", "/hello", timeout=2)[0] == 200:
                return
        except (OSError, http.client.HTTPException):
            time.sleep(0.2)
    raise RuntimeError(f"app on {port} not ready")


LAUNCHES = [
    # label, argv(app_port) , extra env
    ("uvicorn CLI, preload default (uvloop hidden)", lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p)], {}),
    ("uvicorn CLI, uvloop allowed (MOCKYARD_DEV_HIDE=)", lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p)],
     {"MOCKYARD_DEV_HIDE": ""}),
    ("uvicorn CLI, uvloop allowed + UVICORN_LOOP=asyncio",
     lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p)], {"MOCKYARD_DEV_HIDE": "", "UVICORN_LOOP": "asyncio"}),
    ("python main.py (uvicorn.run), preload default", lambda p: [f"{BIN}/python", "main.py", str(p)], {}),
    ("python main.py, uvloop allowed + UVICORN_LOOP=asyncio", lambda p: [f"{BIN}/python", "main.py", str(p)],
     {"MOCKYARD_DEV_HIDE": "", "UVICORN_LOOP": "asyncio"}),
    ("uvicorn CLI --reload, preload default",
     lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p), "--reload"], {}),
    ("uvicorn CLI --workers 2, preload default",
     lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p), "--workers", "2"], {}),
    ("gunicorn -k uvicorn_worker.UvicornWorker -w 2, preload default",
     lambda p: [f"{BIN}/gunicorn", "-k", "uvicorn_worker.UvicornWorker", "-w", "2", "-b", f"127.0.0.1:{p}",
                "webapp:app"], {}),
    ("uvicorn CLI, MOCKYARD_DEV_HIDE=uvloop,aiodns",
     lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p)], {"MOCKYARD_DEV_HIDE": "uvloop,aiodns"}),
    ("EVAL uvicorn CLI, uvloop + method wrappers",
     lambda p: [f"{BIN}/uvicorn", "webapp:app", "--port", str(p)],
     {"MOCKYARD_DEV_HIDE": "", "MOCKYARD_DEV_UVLOOP": "patch-eval"}),
]


def one_launch(fake, label, argv, extra, idx):
    app_port, = lab.ports(1)
    svc = app_port + 10000
    env = lab.Env(f"uv{idx}", inbound=[svc], maps=[f"{svc}={app_port}"], auto_map=True, fake=fake)
    proc = lab.start(f"app-uv{idx}", argv(app_port), env=env.dev_env(MOCKYARD_DEV_VERBOSE="0", **extra), cwd=APPS)
    res = {"launch": label}
    try:
        wait_http(app_port, 40)
        st, j = call(svc, "GET", "/hello")
        res["loop"] = j.get("loop")
        body = os.urandom(1 << 20)
        st2, j2 = call(svc, "POST", "/webhook", body)
        t = time.time()
        st3, j3 = call(svc, "GET", "/slow?s=3")
        res["inbound"] = {"hello": st == 200, "webhook 1 MiB": j2.get("sha256") == hashlib.sha256(body).hexdigest(),
                          "slow 3 s": st3 == 200 and time.time() - t >= 3}
        res["outbound from handler"] = {}
        for kind in ("httpx", "aiohttp", "raw", "dns"):
            st, j = call(svc, "GET", f"/out/{kind}")
            res["outbound from handler"][kind] = "ok" if j.get("ok") else j.get("error", j)
        pids = {call(svc, "GET", "/hello")[1]["pid"] for _ in range(8)}
        res["distinct worker pids answering"] = len(pids)
        if "--reload" in argv(app_port):
            # touch the module: uvicorn restarts the worker; the listener in the parent stays
            os.utime(os.path.join(APPS, "webapp.py"))
            ok = fail = 0
            t = time.time()
            while time.time() - t < 4:
                try:
                    if call(svc, "GET", "/hello", timeout=10)[0] == 200:
                        ok += 1
                except (OSError, http.client.HTTPException):
                    fail += 1
                time.sleep(0.1)
            res["calls during reload"] = {"ok": ok, "failed": fail}
        st = env.api("stats")
        res["listen reports"] = sorted({f"{x['port'] == app_port and 'app port' or x['port']} via {x['how']}"
                                        for x in st["listens"]})
        res["preload warnings"] = [e.get("msg", "")[:90] for e in st["events"]]
    except Exception as e:
        res["error"] = repr(e)
        res["app log tail"] = open(os.path.join(lab.OUT, "logs", f"app-uv{idx}.log"), "rb").read()[-600:].decode(
            "utf-8", "replace")
    finally:
        lab.stop(proc)
        lab.stop(env.agent)
        lab.stop(env.server)
    return res


def discovery(fake):
    """Port discovery from listen reports (no SOCKS BIND)."""
    out = {}
    # 1. Service targets a port the process does not use: the agent remaps from the listen report.
    app_port, wrong = lab.ports(2)
    svc = app_port + 10000
    env = lab.Env("disc1", inbound=[svc], maps=[f"{svc}={wrong}"], auto_map=True, fake=fake)
    proc = lab.start("app-disc1", [f"{BIN}/uvicorn", "webapp:app", "--port", str(app_port)], env=env.dev_env(),
                     cwd=APPS)
    try:
        wait_http(app_port)
        st, j = call(svc, "GET", "/hello")
        log = open(os.path.join(lab.OUT, "logs", "agent-disc1.log")).read()
        warn = [ln for ln in log.splitlines() if "WARNING" in ln]
        out["Service targets wrong port; agent remaps from listen report"] = {
            "ok": st == 200, "agent printed": warn[0].split("] ", 1)[1] if warn else None}
    finally:
        lab.stop(proc)
        lab.stop(env.agent)
        lab.stop(env.server)
    # 2. No Service config at all, port 0: the server is asked to listen on what the process got.
    env = lab.Env("disc2", auto_map=True, fake=fake, port_offset=-20000)
    proc = subprocess.Popen([lab.VENV_PY, os.path.join(APPS, "listen0.py")], env={**os.environ, **env.dev_env()},
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    proc.name = "listen0"
    lab.PROCS.append(proc)
    try:
        p = int(proc.stdout.readline())
        time.sleep(0.5)
        c = http.client.HTTPConnection("127.0.0.1", p - 20000, timeout=5)  # server's port p (offset -20000 in the PoC)
        ok = False
        try:
            c.request("GET", "/")
            ok = c.getresponse().read() == b"ok"
        except OSError as e:
            ok = repr(e)
        slog = open(os.path.join(lab.OUT, "logs", "server-disc2.log")).read()
        out["listen on port 0, no Service config"] = {
            "reported port": p, "server listens": f"(service port {p})" in slog, "inbound call ok": ok,
            "note": "the PoC server binds port-20000 because it shares the host with the app; a pod binds p"}
    finally:
        lab.stop(proc)
        lab.stop(env.agent)
        lab.stop(env.server)
    return out


def run_all(fake):
    results = []
    for i, (label, argv, extra) in enumerate(LAUNCHES):
        t = time.time()
        results.append(one_launch(fake, label, argv, extra, i))
        print(f"  uvicorn launch {i} done in {time.time() - t:.1f}s", flush=True)
    return results, discovery(fake)
