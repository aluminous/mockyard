"""Real Spinnaker 1.25.4 in plain containers, for captures that deploy nothing.

    uv run python pocs/golden/docker_stack.py up      # staged start, waits for health
    uv run python pocs/golden/docker_stack.py check   # exits 1 after an OOM kill, restart or exit
    uv run python pocs/golden/docker_stack.py down    # service logs to out/logs/, then remove all

Needs only Docker (or Podman: CONTAINER_CLI=podman) and about 7 GiB of memory; no Kubernetes,
Rosco or Gitea. The service configuration is the one recorded with the first capture
(fixtures/spinnaker/1.25.4/versions/spinnaker-config.yaml), unchanged. Its two Kubernetes accounts
have no cluster behind them here; they stay because their names are recorded in every execution
(authentication.allowedAccounts). A deploy stage cannot work. The scenario scripts reach it through GOLDEN_GATE_URL and GOLDEN_SINK_URL (lib.py).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
CLI = os.environ.get("CONTAINER_CLI", "docker")
RECORDED = REPO / "fixtures" / "spinnaker" / "1.25.4" / "versions" / "spinnaker-config.yaml"
OUT = HERE / "out" / "docker-stack"
LOGS = HERE / "out" / "logs"
NET = "golden-capture"
SVC = "spinnaker.svc.cluster.local"
REG = "ghcr.io/aluminous/cloud-backports/spinnaker-"
REDIS = "docker.io/library/redis:7.2.7-alpine"
PYTHON = "docker.io/library/python:3.12-alpine"
# Stands in for the MinIO of the earlier captures, whose official images and binaries are withdrawn.
RUSTFS = ("docker.io/rustfs/rustfs:1.1.0@sha256:"
          "2b7ab5b97481d4670de29826b09999ec809ad94e1825cec39642023477742620")
S3_KEY, S3_SECRET = "harness-minio", "harness-minio-password"  # throwaway, only inside the stack

# service -> (image, port, host port, memory, JAVA_OPTS); digests from published.yaml of release
# spinnaker-1.25.4 in aluminous/cloud-backports. orca, echo and front50 were OOM-killed at 896,
# 704 and 768 MiB. With OmitStackTraceInFastThrow (the default) a hot JVM drops exception messages
# that Orca puts into expression errors.
SERVICES = {
    "front50": ("front50:0.26.2-20210216140019@sha256:"
                "232ceccad4d556151749e48985ef549d782c1a1ade5081e547a8cc88db99425e",
                8080, 28080, "1g", "-Xms96m -Xmx384m -Xss512k -XX:MaxMetaspaceSize=160m"),
    "clouddriver": ("clouddriver:7.3.3-20210322155326@sha256:"
                    "33f0c306ce74ab06c1e61b2b6d37d494e53d737c7597ddc66adf8a6b28435bd5",
                    7002, 27002, "1280m", "-Xms192m -Xmx640m -XX:MaxMetaspaceSize=256m"),
    "orca": ("orca:2.19.0-20210209140018@sha256:"
             "a0aecabff105be04d9cd3344dc1b8ea018728c5151483810cff634448da92491",
             8083, 28083, "1280m", "-Xms128m -Xmx576m -Xss512k -XX:MaxMetaspaceSize=224m "
             "-XX:-OmitStackTraceInFastThrow"),
    "echo": ("echo:2.15.0-20201009170017@sha256:"
             "6765ce1cdaf16733cf61550d0f7067fb6bc2830e56c6decd90f6499a7f19bdcd",
             8089, 28089, "1280m", "-Xms128m -Xmx512m -Xss512k -XX:MaxMetaspaceSize=192m"),
    "gate": ("gate:1.21.0-20210215200018@sha256:"
             "a4f9ebe8234e23035e59305edb05f3447aa705dc590834ebd947428261b9e5da",
             8084, 28084, "768m", "-Xms96m -Xmx288m -Xss512k -XX:MaxMetaspaceSize=192m"),
}
STAGES = [("front50", "clouddriver"), ("orca", "echo", "gate")]
SINK_PORT, S3_PORT = 28090, 29000
CONTAINERS = ["golden-sink", "spin-redis", "spin-minio", *(f"spin-{s}" for s in SERVICES)]


def cli(*args: str, check: bool = True) -> str:
    res = subprocess.run([CLI, *args], capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{CLI} {' '.join(args[:4])} failed: {res.stderr.strip()}")
    return res.stdout


def start(name: str, image: str, memory: str, *args: str, alias: str | None = None,
          command: tuple[str, ...] = ()) -> None:
    print(f"starting {name}", flush=True)
    cli("run", "-d", "--name", name, "--hostname", name, "--platform", "linux/amd64",
        "--network", NET, "--network-alias", alias or f"{name}.{SVC}",
        "--memory", memory, "--memory-swap", memory, *args, image, *command)


def wait(name: str, port: int, path: str, timeout: float = 600) -> None:
    started = time.time()
    while time.time() - started < timeout:
        state = json.loads(cli("inspect", name))[0]["State"]
        if not state["Running"]:
            raise RuntimeError(f"{name} exited ({state['ExitCode']}, OOMKilled={state.get('OOMKilled')})")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                if resp.status == 200:
                    print(f"{name} ready after {time.time() - started:.0f} s", flush=True)
                    return
        except OSError:
            pass
        time.sleep(2)
    raise RuntimeError(f"{name} not ready after {timeout:.0f} s")


def wait_accounts(timeout: float = 180) -> None:
    """Gate refreshes the anonymous user's accounts once a minute; until the first refresh every
    execution is recorded with an empty authentication.allowedAccounts."""
    started = time.time()
    while time.time() - started < timeout:
        with urllib.request.urlopen(f"http://127.0.0.1:{SERVICES['gate'][2]}/auth/user", timeout=30) as resp:
            if len(json.load(resp)["allowedAccounts"]) == 2:
                print(f"accounts visible after {time.time() - started:.0f} s", flush=True)
                return
        time.sleep(2)
    raise RuntimeError("Gate never listed the two accounts")


def write_configs() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    data = yaml.safe_load(RECORDED.read_text())["data"]
    for name in [*(f"{service}-local.yml" for service in SERVICES), "kubeconfig"]:
        (OUT / name).write_text(data[name])
        (OUT / name).chmod(0o644)  # the images run as user spinnaker


def up() -> None:
    write_configs()
    try:
        cli("network", "create", NET)
        start("golden-sink", PYTHON, "512m", "-p", f"127.0.0.1:{SINK_PORT}:8080", "--tmpfs", "/data",
              "-v", f"{HERE / 'sink' / 'sink.py'}:/code/sink.py:ro",
              alias="golden-sink.golden.svc.cluster.local", command=("python", "-u", "/code/sink.py", "8080"))
        start("spin-redis", REDIS, "160m", command=("redis-server", "--save", "", "--appendonly", "no",
                                                    "--maxmemory", "128mb"))
        start("spin-minio", RUSTFS, "512m", "-p", f"127.0.0.1:{S3_PORT}:9000",
              "-e", f"RUSTFS_ACCESS_KEY={S3_KEY}", "-e", f"RUSTFS_SECRET_KEY={S3_SECRET}",
              "-e", "RUSTFS_CONSOLE_ENABLE=false",
              # a name that resolves and refuses connections: nothing listens on 8080 here
              "--network-alias", "golden-sink-down.golden.svc.cluster.local")
        wait("golden-sink", SINK_PORT, "/_requests")
        wait("spin-minio", S3_PORT, "/health")
        # Front50 would create its bucket with LocationConstraint us-east-1, which RustFS refuses.
        subprocess.run(["curl", "-sSf", "-X", "PUT", "--aws-sigv4", "aws:amz:us-east-1:s3", "--user",
                        f"{S3_KEY}:{S3_SECRET}", f"http://127.0.0.1:{S3_PORT}/spinnaker-front50"], check=True)
        if "PONG" not in cli("exec", "spin-redis", "redis-cli", "ping"):
            raise RuntimeError("redis does not answer")
        for stage in STAGES:
            for service in stage:
                image, port, host_port, memory, java_opts = SERVICES[service]
                extra = ["--add-host", "raw.githubusercontent.com:127.0.0.1"]
                if service == "echo":
                    extra += ["--add-host", "stats.spinnaker.io:127.0.0.1"]
                if service == "clouddriver":
                    extra += ["-v", f"{OUT / 'kubeconfig'}:/opt/spinnaker/kubeconfig/config:ro"]
                if service == "front50":
                    extra += ["-e", f"AWS_ACCESS_KEY_ID={S3_KEY}",
                              "-e", f"AWS_SECRET_ACCESS_KEY={S3_SECRET}"]
                start(f"spin-{service}", REG + image, memory, "-p", f"127.0.0.1:{host_port}:{port}",
                      "-e", f"JAVA_OPTS={java_opts}", *extra, "-v",
                      f"{OUT / f'{service}-local.yml'}:/opt/spinnaker/config/{service}-local.yml:ro")
            for service in stage:
                wait(f"spin-{service}", SERVICES[service][2], "/health")
        wait_accounts()
    except BaseException:
        down()
        raise
    print(f"export GOLDEN_GATE_URL=http://127.0.0.1:{SERVICES['gate'][2]} "
          f"GOLDEN_SINK_URL=http://127.0.0.1:{SINK_PORT}")


def check() -> None:
    bad = []
    for name in CONTAINERS:
        info = json.loads(cli("inspect", name))[0]
        state, restarts = info["State"], info["RestartCount"]
        out = subprocess.run([CLI, "logs", name], capture_output=True, text=True, errors="replace")
        heap = (out.stdout + out.stderr).count("java.lang.OutOfMemoryError")
        ok = state["Running"] and not state.get("OOMKilled") and not restarts and not heap
        print(f"{'ok ' if ok else 'BAD'} {name}: {state['Status']}, OOMKilled={state.get('OOMKilled')}, "
              f"restarts={restarts}, OutOfMemoryError lines={heap}")
        if not ok:
            bad.append(name)
    print(cli("stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", *CONTAINERS, check=False))
    if bad:
        sys.exit(f"discard this recording: {', '.join(bad)}")


def down() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    existing = cli("ps", "-a", "--format", "{{.Names}}").split()
    for name in CONTAINERS:
        if name in existing:
            with (LOGS / f"{name}.log").open("w") as fh:
                subprocess.run([CLI, "logs", name], stdout=fh, stderr=subprocess.STDOUT)
            cli("rm", "-f", "-v", name, check=False)
    cli("network", "rm", NET, check=False)


if __name__ == "__main__":
    {"up": up, "check": check, "down": down}[sys.argv[1]]()
