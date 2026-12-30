"""`mockyard dev <workload> -- <command>`: run one Deployment's process on the laptop.

The Deployment is taken over (`mockyard.cluster.devtakeover`): a bridge Pod with the pod
template's labels receives every call for the application's Services, the Deployment is scaled
to 0, and a supervised `kubectl port-forward` connects the laptop's dev-bridge agent to the
bridge. The command runs with the dev-bridge preload, the pod's environment and copies of its
mounted files (`mockyard.cluster.devenv`). On exit (any exit: the command ends, Ctrl-C,
SIGTERM, SIGHUP, an error here) the Deployment is restored. A separate janitor process restores
it when `mockyard dev` itself dies (SIGKILL, a crash); after a reboot `mockyard up`/`wire`, the
next `mockyard dev` and `mockyard dev <workload> --stop` do. docs/dev-bridge.md.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mockyard import __version__
from mockyard.cluster import devbridge_env as de
from mockyard.cluster import devenv
from mockyard.cluster import devtakeover as dt
from mockyard.core.errors import CommandError, MockyardError
from mockyard.core.naming import CA_NAME

READY_TIMEOUT = 120.0


def say(msg: str) -> None:
    print(f"[mockyard dev] {msg}", file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------- arguments


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("workload", nargs="?",
                   help="the Deployment: <name> or deployment/<name> (optional with --status)")
    p.add_argument("-n", "--namespace", default="default", help="namespace (default: default)")
    p.add_argument("--cluster", default=None, help="cluster key (default: the hub)")
    p.add_argument("--container", default=None,
                   help="the container whose process runs here (default: the one that serves "
                   "the Services' target ports)")
    p.add_argument("--port", action="append", default=[], metavar="SVC:LOCAL",
                   help="relay the Service port (or target port number or name) SVC to "
                   "127.0.0.1:LOCAL (repeatable; default: the target port's own number)")
    p.add_argument("--env-file", type=Path, default=None,
                   help="write the process environment there (KEY=VALUE, mode 0600) for an IDE "
                   "run configuration; removed again on restore")
    p.add_argument("--no-env", action="store_true",
                   help="do not copy the pod's variables and files (only the bridge's)")
    p.add_argument("--hide", default=os.environ.get("MOCKYARD_DEV_HIDE", "uvloop"),
                   help="modules the process cannot import (default uvloop; '' hides nothing)")
    p.add_argument("--direct", default=os.environ.get("MOCKYARD_DEV_DIRECT", ""),
                   help="names (exact, *.suffix) and CIDRs that stay on the laptop")
    p.add_argument("--no-proxy-env", dest="proxy_env", action="store_false",
                   help="do not set HTTP_PROXY/HTTPS_PROXY/NO_PROXY, which take the programs the "
                   "process starts (git, kubectl, curl) to the cluster")
    p.add_argument("--block-unknown-hosts", action="store_true",
                   default=os.environ.get("MOCKYARD_DEV_BLOCK") == "1",
                   help="match the cluster: refuse connections that are neither for the cluster, "
                   "local nor in --direct, instead of making them from this machine")
    p.add_argument("--service-account-token", action="store_true",
                   help="also write a short-lived token (TokenRequest, 1 h) for the pod's "
                   "service account into the local copy of its service-account folder")
    p.add_argument("--bridge-image", default=None,
                   help="image of the bridge pod (default: the emulator image, else the "
                   "workload's own image); it needs python3 >= 3.11")
    p.add_argument("--keep", action="store_true",
                   help="leave the takeover in place on exit (the next `mockyard dev` resumes "
                   "it at once; `--stop` restores it)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--stop", action="store_true",
                      help="restore the workload (from any shell; stops a running mockyard dev "
                      "for it first)")
    mode.add_argument("--status", action="store_true",
                      help="show the takeovers of the environment (or of this workload)")
    p.add_argument("--json", action="store_true",
                   help="machine-readable output (--status, --stop)")


def split_command(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """`dev ... -- cmd args` -> (mockyard arguments, command)."""
    argv = list(argv)
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, []


def port_maps(items: Sequence[str], plan: dt.TakeoverPlan) -> dict[int, int]:
    """`--port SVC:LOCAL` (SVC: a Service port, a target port number, or a target port name)
    -> {target port: local port}; every target port defaults to its own number."""
    out = {p: p for p in plan.listen}
    for item in items:
        left, sep, right = item.partition(":")
        if not sep or not right.isdigit() or not 0 < int(right) < 65536:
            raise MockyardError(f"invalid --port {item!r}: expected SERVICE_PORT:LOCAL_PORT")
        targets = {sp.target for sp in plan.ports
                   if str(sp.port) == left or str(sp.target) == left or sp.target_name == left}
        if not targets:
            known = ", ".join(sorted({f"{sp.service}:{sp.port}" for sp in plan.ports})) or "none"
            raise MockyardError(f"--port {item}: no Service port or target port {left!r} "
                                f"(Service ports: {known})")
        for t in targets:
            out[t] = int(right)
    return out


# ----------------------------------------------------------------------------- the command


def cmd_dev(args: argparse.Namespace) -> int:
    from mockyard.cli.app import _environment

    env = _environment(args)
    if args.status:
        return _status(env, args)
    if not args.workload:
        raise MockyardError("name the Deployment: mockyard dev <name> [-n <namespace>] -- "
                            "<command>", hint="`mockyard dev --status` lists the takeovers")
    if args.json and not args.stop:
        raise MockyardError("--json goes with --status or --stop")
    if args.stop:
        return _stop(env, args)
    return Session(env, args, list(getattr(args, "dev_command", []) or [])).run()


def _status(env: Any, args: argparse.Namespace) -> int:
    found = env.dev_takeovers(cluster=args.cluster)
    if args.workload:
        name = dt.parse_workload(args.workload)
        found = [t for t in found if t.name == name and t.namespace == args.namespace]
    if args.json:
        print(json.dumps([t.to_dict() for t in found], indent=2))
    elif not found:
        print("no workload is taken over by mockyard dev")
    for t in found if not args.json else []:
        print(t.line)
    return 1 if any(t.live.stale or t.live.state == "unknown" for t in found) else 0


def _stop(env: Any, args: argparse.Namespace) -> int:
    name = dt.parse_workload(args.workload)
    h = env.cluster(args.cluster or env.hub.key)
    session_dir = env.dev_dir(h.key, args.namespace, name)
    data = de.read_session(session_dir)
    stopped_other = False
    if de.lock_alive(session_dir) and data.get("pid"):
        pid = int(data["pid"])
        say(f"asking the running mockyard dev (pid {pid}) to stop and restore")
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and de.lock_alive(session_dir):
            time.sleep(0.2)
        stopped_other = not de.lock_alive(session_dir)
    t0 = time.monotonic()

    def quiet(_m: str) -> None:
        return None

    res = env.dev_restore(h.key, args.namespace, name, say=quiet if args.json else say)
    seconds = time.monotonic() - t0
    if args.json:
        print(json.dumps({"workload": res.workload, "cluster": h.key, "found": res.found,
                          "replicas": res.replicas, "deleted": res.deleted,
                          "stopped_running": stopped_other, "seconds": round(seconds, 3)}))
    elif not res.found and not stopped_other:
        print(f"{args.namespace}/{name} is not taken over; nothing to restore")
    else:
        print(f"restored {res.workload} ({res.replicas if res.replicas is not None else '?'} "
              f"replica(s) Ready) in {seconds:.1f}s")
    return 0


# ----------------------------------------------------------------------------- a session


def proxy_vars(env: dict[str, str]) -> list[str]:
    return sorted(k for k in env if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"))


def merged_env(shell: dict[str, str], process_env: dict[str, str], argv: Sequence[str]
               ) -> tuple[dict[str, str], list[str]]:
    """The command's environment: this shell's, then the pod's and the bridge's variables
    on top (the pod's values win, as in the pod; docs/dev-bridge.md). Returns it and the
    shell variables whose values were replaced. `VIRTUAL_ENV` of Mockyard's own venv is
    dropped for a `uv` command (`uv run mockyard dev ... -- uv run app` warned that it does
    not match the project's environment), and a proxy variable of the shell when the process
    has it in the other case (programs differ in which one they prefer)."""
    replaced = sorted(k for k, v in process_env.items() if k in shell and shell[k] != v)
    ours = {k.upper() for k in proxy_vars(process_env)}
    env = {**{k: v for k, v in shell.items() if k.upper() not in ours}, **process_env}
    if argv and Path(argv[0]).name == "uv" and "VIRTUAL_ENV" not in process_env and \
            env.get("VIRTUAL_ENV") == sys.prefix:
        del env["VIRTUAL_ENV"]
    return env, replaced


class Session:
    """One `mockyard dev` run: takeover, transport, agent, command, restore."""

    def __init__(self, env: Any, args: argparse.Namespace, command: list[str]) -> None:
        self.env = env
        self.args = args
        self.command = command
        self.h = env.cluster(args.cluster or env.hub.key)
        self.k = self.h.kubectl
        self.name = dt.parse_workload(args.workload)
        self.ns = args.namespace
        self.dir = env.dev_dir(self.h.key, self.ns, self.name)
        self.lock = de.SessionLock(self.dir)
        self.forward: Any = None
        self.agent: Any = None
        self.janitor: subprocess.Popen[bytes] | None = None
        self.child: subprocess.Popen[bytes] | None = None
        self.taken = False
        self.complete = False
        self.cidrs: list[str] = []
        self.stop_requested = threading.Event()
        self.timings: dict[str, float] = {}

    # -- run ---------------------------------------------------------------------------------
    def run(self) -> int:
        record = self.env.record()
        if record is None:
            raise MockyardError(f"environment {self.env.name!r} is not up",
                                hint="run `mockyard up`")
        if not self.lock.acquire():
            pid = de.read_session(self.dir).get("pid", "?")
            raise MockyardError(f"mockyard dev already runs for {self.ns}/{self.name} (pid "
                                f"{pid})", hint="stop it there (Ctrl-C), or "
                                f"`{self._stop_cmd()}`")
        code = 1
        try:
            code = self._run(record)
        finally:
            self._shutdown()
            self.lock.release()
        return code

    def _stop_cmd(self) -> str:
        return dt.stop_command(self.name, self.ns, self.h.key, self.env.topology.hub_key)

    def _run(self, record: Any) -> int:
        t0 = time.monotonic()
        deploy = self.k.get_optional("deployment", self.name, namespace=self.ns)
        if deploy is None:
            raise MockyardError(f"no deployment {self.name!r} in namespace {self.ns} of "
                                f"cluster {self.h.key}",
                                hint="pass -n <namespace> and --cluster <key> (clusters: "
                                f"{', '.join(self.env.clusters)})")
        existing = dt.record_of(deploy)
        if existing is not None:
            t = self.env._takeover(self.h, self.ns, self.name, existing, holding_lock=True)
            if t.live.state in ("active", "connecting"):
                raise MockyardError(f"{self.ns}/{self.name} is already taken over: {t.line}")
            say(f"resuming the takeover left by pid {existing.pid} ({t.live.state}, since "
                f"{existing.since()}); the Deployment's original {existing.replicas} replica(s) "
                "are kept for the restore")
        services = de._items(self.k, "services", "-n", self.ns)
        hpas = de._items(self.k, "horizontalpodautoscalers", "-n", self.ns)
        rollouts = de._items(self.k, "rollouts.argoproj.io", "-n", self.ns)
        plan = dt.plan_takeover(deploy, services, hpas=hpas, rollouts=rollouts,
                                container=self.args.container, record=existing)
        ports = port_maps(self.args.port, plan)
        self._check_local_ports(ports)
        image = self.args.bridge_image or self._image(record, deploy, plan)
        session = uuid.uuid4().hex
        token = secrets.token_urlsafe(24)
        rec = dt.new_record(replicas=plan.replicas, session=session, bridge=plan.bridge,
                            cluster=self.h.key, agent_port=plan.agent_port)
        de.write_session(self.dir, {
            "session": session, "pid": os.getpid(), "cluster": self.h.key,
            "namespace": self.ns, "name": self.name, "kubeconfig": str(self.h.kubeconfig),
            "env_file": str(self.args.env_file.absolute()) if self.args.env_file else None,
            "started": rec.started})
        self._start_janitor()
        # 1. the record first: from here on every exit path can restore
        self.k.run("patch", f"deployment/{self.name}", "-n", self.ns, "--type=merge", "-p",
                   json.dumps(dt.record_patch(rec)), timeout=30)
        self.taken = True
        # 2. the bridge pod (a resumed takeover's old one goes: it has the old token)
        self.k.run("delete", "pod", plan.bridge, "-n", self.ns, "--ignore-not-found",
                   "--wait=true", "--timeout=60s", timeout=90)
        self.h.apply(dt.bridge_objects(plan, deploy, image=image, token=token,
                                       version=__version__, session=session))
        pod = self._wait_bridge(plan)
        self.timings["bridge_ready_s"] = time.monotonic() - t0
        # 3. the transport and the agent
        self._connect(plan, ports, token, record)
        # 4. the application's pods stop competing
        self.k.run("scale", f"deployment/{self.name}", "--replicas=0", "-n", self.ns, timeout=60)
        de.wait_pods_gone(self.k, self.ns, (deploy.get("spec") or {}).get("selector", {})
                          .get("matchLabels") or plan.labels)
        self.timings["takeover_s"] = time.monotonic() - t0
        self.complete = True
        # 5. the process environment
        child_env, argv, lines = self._environment(deploy, plan, pod, ports)
        self._summary(plan, ports, lines)
        if not self.command:
            return self._serve_ide()
        return self._run_command(argv, child_env)

    def _check_local_ports(self, ports: dict[int, int]) -> None:
        """A local port the application should listen on but another program holds would
        receive the inbound calls instead (on macOS the application's own wildcard bind even
        succeeds next to it): refused with a command, a warning without one."""
        for target, local in sorted(ports.items()):
            holder = local_listener(local)
            if holder is None:
                continue
            msg = (f"127.0.0.1:{local} is already in use on this machine ({holder}): inbound "
                   f"calls for target port {target} would reach that program, not yours")
            if self.command:
                raise MockyardError(msg, hint=f"stop it, or relay to another local port: "
                                    f"--port {target}:<free port> (and start the application "
                                    "there)")
            say(f"note: {msg} (fine if it is your application, started before this session)")

    def _image(self, record: Any, deploy: dict[str, Any], plan: dt.TakeoverPlan) -> str:
        img = (record.derived_images or {}).get("emulators") if self.env.emulators_enabled \
            else None
        if img:
            return str(img)
        containers = dt.pod_spec(deploy).get("containers") or []
        own = next((c.get("image") for c in containers if c.get("name") == plan.container), None)
        if not own:
            raise MockyardError("no image for the bridge pod", hint="pass --bridge-image")
        say(f"the environment runs no emulators: the bridge pod runs python3 from the "
            f"workload's own image {own} (it needs Python >= 3.11; --bridge-image to choose)")
        return str(own)

    def _wait_bridge(self, plan: dt.TakeoverPlan) -> dict[str, Any]:
        deadline = time.monotonic() + READY_TIMEOUT
        while True:
            pod = self.k.get_optional("pod", plan.bridge, namespace=self.ns) or {}
            st = pod.get("status") or {}
            if any(c.get("type") == "Ready" and c.get("status") == "True"
                   for c in st.get("conditions") or []):
                return pod
            waiting = [(cs.get("state") or {}).get("waiting") or {}
                       for cs in st.get("containerStatuses") or []]
            reason = next((w.get("reason") for w in waiting if w.get("reason")), "")
            restarts = sum(int(cs.get("restartCount") or 0)
                           for cs in st.get("containerStatuses") or [])
            if (reason in ("ErrImagePull", "ImagePullBackOff", "CrashLoopBackOff",
                           "CreateContainerError") or restarts >= 2
                    or time.monotonic() > deadline):
                logs = self.k.run("logs", plan.bridge, "-n", self.ns, "--tail=8", check=False)
                tail = (logs.stdout or logs.stderr).strip().splitlines()[-4:]
                raise MockyardError(
                    f"the bridge pod {self.ns}/{plan.bridge} did not become Ready "
                    f"({reason or 'timeout'}; restarts {restarts})"
                    + (": " + " | ".join(tail) if tail else ""),
                    hint="its image needs python3 >= 3.11 (--bridge-image); the Deployment "
                    "is left as it was")
            time.sleep(0.5)

    def _connect(self, plan: dt.TakeoverPlan, ports: dict[int, int], token: str,
                 record: Any) -> None:
        from mockyard.core.portforward import PortForward, PortForwardError
        from mockyard.devbridge import upstream
        from mockyard.devbridge.agent import AgentConfig
        from mockyard.devbridge.run import AgentThread

        def launched(pid: int) -> None:
            de.update_session(self.dir, forward_pid=pid)

        self.forward = PortForward(self.h.kubeconfig, self.ns, f"pod/{plan.bridge}",
                                   [plan.agent_port], on_launch=launched)
        try:
            self.forward.start()
        except PortForwardError as e:
            raise MockyardError(f"cannot reach the bridge pod: {e}") from None
        local = self.forward.local[plan.agent_port]
        crec = record.clusters.get(self.h.key)
        cidrs = [c for c in (crec.pod_subnet, crec.service_subnet) if c] if crec else []
        cfg = AgentConfig(server=("127.0.0.1", local), session_dir=self.dir / "agent",
                          ports=ports, cidrs=cidrs, token=token,
                          direct=[d.strip() for d in self.args.direct.split(",") if d.strip()],
                          block=self.args.block_unknown_hosts,
                          upstreams=upstream.from_env(os.environ))
        self.agent = AgentThread(cfg, 30.0)
        if not self.agent.start():
            raise MockyardError("the dev bridge agent did not connect to the bridge pod (see "
                                "its error above)")
        self.cidrs = cidrs

    def _environment(self, deploy: dict[str, Any], plan: dt.TakeoverPlan,
                     pod: dict[str, Any], ports: dict[int, int]
                     ) -> tuple[dict[str, str], list[str], list[str]]:
        from mockyard.devbridge.run import (
            bridge_env,
            left_out_line,
            mode_lines,
            write_env_file,
        )

        spec = dt.pod_spec(deploy)
        container = next(c for c in spec.get("containers") or []
                         if c.get("name") == plan.container)
        lines: list[str] = []
        m = devenv.Materialised()
        ca_vars, ca_pem = self._ca_env()
        if not self.args.no_env:
            src = self._sources(spec)
            if ca_vars:
                src = devenv.laptop_ca(src, ca_pem,
                                       Path(ca_vars["SSL_CERT_FILE"]).read_text())
            meta, st = pod.get("metadata") or {}, pod.get("status") or {}
            ctx = devenv.PodContext(
                name=str(meta.get("name")), namespace=self.ns, uid=str(meta.get("uid", "")),
                pod_ip=str(st.get("podIP", "")), host_ip=str(st.get("hostIP", "")),
                node_name=str((pod.get("spec") or {}).get("nodeName", "")),
                service_account=str(spec.get("serviceAccountName") or "default"),
                labels=dict(meta.get("labels") or {}),
                annotations=dict(meta.get("annotations") or {}))
            m = devenv.materialise(container, spec, src, ctx, self.dir)
            devenv.mark_laptop_ca(m)
            devenv.write_files(self.dir, m)
        assert self.agent is not None and self.agent.agent is not None
        a = self.agent.agent
        pods_proxy = proxy_vars(m.env)
        proxy_env = self.args.proxy_env and not pods_proxy
        if pods_proxy:
            lines.append(f"note: the Deployment sets {', '.join(pods_proxy)}: programs the process "
                         "starts use the pod's proxy settings, not the dev bridge's")
        lines += mode_lines(proxy_env, self.args.block_unknown_hosts)
        bridge = bridge_env(a.socket_path, a.proxy_port, hide=self.args.hide,
                            direct=self.args.direct, proxy_env=proxy_env,
                            upstream=bool(a.upstreams), block=self.args.block_unknown_hosts,
                            base_pythonpath=os.environ.get("PYTHONPATH"))
        process_env = {**ca_vars, **m.env, **bridge}
        argv, changed = devenv.rewrite_args(self.command, m.mounts, self.dir)
        if self.args.env_file:
            path = self.args.env_file
            left_out = write_env_file(path, process_env, header=(
                f"{de.ENV_FILE_MARK} {self.ns}/{self.name}; valid while it runs; removed on "
                "restore"))
            lines.append(f"wrote {path} ({len(process_env) - len(left_out)} variables, "
                         "mode 0600)")
            if left_out:
                lines.append(left_out_line(path, left_out))
        links = sum(1 for o in m.origin.values() if o == "service variable")
        rw = ", ".join(sorted(m.rewritten)) or "none"
        if not self.args.no_env:
            lines.append(f"environment: {len(m.env) - links} variables from the pod spec "
                         f"(+{links} Service variables); paths rewritten to local copies: {rw}")
        for old, new in changed:
            lines.append(f"argument {old} -> {new}")
        files = [mt for mt in m.mounts if mt.local is not None]
        if files:
            lines.append("mounted in the pod -> local copy (a program that opens the pod "
                         "path itself needs the local one):")
            for mt in files:
                lines.append(f"  {mt.path}  ->  {self.dir / mt.local}  ({mt.kind}"
                             + (f"; {mt.note}" if mt.note else "") + ")")
        for mt in m.mounts:
            if mt.local is None:
                lines.append(f"  {mt.path}: {mt.kind} volume, {mt.note}")
        if ca_vars:
            ours = sorted(k for k in ca_vars if k not in m.env)
            pods = sorted(k for k in ca_vars if k in m.env)
            parts = [f"{', '.join(ours)} -> this machine's trust plus the environment CA "
                     f"({ca_vars['SSL_CERT_FILE']})"] if ours else []
            if pods:
                parts.append(f"the pod's {', '.join(pods)} kept (a ConfigMap {CA_NAME} "
                             "copy holds this machine's trust plus the environment CA)")
            lines.append("trust: " + "; ".join(parts))
        for k, v in m.laptop_kept.items():
            lines.append(f"kept the laptop's {k} (the pod sets {k}={v})")
        env, replaced = merged_env(dict(os.environ), process_env, argv)
        replaced = [k for k in replaced if k in m.env]  # the pod's, not the bridge's own
        if replaced:  # the pod's environment wins (prgate set one in the shell and lost it)
            lines.append(f"the pod's values replace this shell's: {', '.join(replaced)} (to "
                         f"set one yourself: `-- env {replaced[0]}=... <command>`)")
        for w in m.warnings:
            lines.append(f"note: {w}")
        return env, argv, lines

    def _ca_env(self) -> tuple[dict[str, str], str]:
        """The trust variables for the laptop process (docs/tls.md, "Under mockyard dev"):
        this machine's trust plus the environment CA, the one implementation `serve exec`
        uses, without its proxy variables. Empty without emulators or before the CA exists."""
        from mockyard.cluster.env_ca import ca_file
        from mockyard.serve.localenv import ca_env

        if not self.env.emulators_enabled or self.env.emulator_ca(create=False) is None:
            return {}, ""
        ca = ca_file(self.env.layout.share, self.env.topology.tls.ca)
        return (ca_env(ca, dict(os.environ), self.env.layout.root / "dev" / "ca",
                       workspace=self.env.workspace), ca.read_text())

    def _sources(self, spec: dict[str, Any]) -> devenv.Sources:
        cms = {(o.get("metadata") or {}).get("name"): o
               for o in de._items(self.k, "configmaps", "-n", self.ns)}
        secs = {(o.get("metadata") or {}).get("name"): o
                for o in de._items(self.k, "secrets", "-n", self.ns)}
        services = de._items(self.k, "services", "-n", self.ns)
        kube = self.k.get_optional("service", "kubernetes", namespace="default") or {}
        kspec = kube.get("spec") or {}
        kubernetes = ((kspec["clusterIP"], int((kspec.get("ports") or [{}])[0].get("port", 443)))
                      if kspec.get("clusterIP") else None)
        root_ca = ((cms.get("kube-root-ca.crt") or {}).get("data") or {}).get("ca.crt")
        token = None
        if self.args.service_account_token:
            sa = str(spec.get("serviceAccountName") or "default")
            res = self.k.run("create", "token", sa, "-n", self.ns, "--duration=1h", timeout=30)
            token = res.stdout.strip()
        return devenv.Sources(configmaps=cms, secrets=secs, services=services,
                              kubernetes=kubernetes, root_ca=root_ca, sa_token=token)

    def _summary(self, plan: dt.TakeoverPlan, ports: dict[int, int], lines: list[str]) -> None:
        by_target: dict[int, list[str]] = {}
        for sp in plan.ports:
            label = f"{sp.service}:{sp.port}"
            if sp.node_port:
                label += f" (node port {sp.node_port})"
            by_target.setdefault(sp.target, []).append(label)
        inbound = "; ".join(f"{', '.join(v)} -> 127.0.0.1:{ports[t]}"
                            for t, v in sorted(by_target.items())) or "no Service selects it"
        say(f"{self.ns}/{self.name} ({self.h.key}) is served from this laptop, taken over in "
            f"{self.timings['takeover_s']:.1f}s; inbound: {inbound}")
        assert self.forward is not None
        say(f"outbound: cluster names and {', '.join(self.cidrs)} through bridge pod "
            f"{plan.bridge} (port-forward 127.0.0.1:{self.forward.local[plan.agent_port]})")
        for line in lines:
            say(line)
        for note in plan.notes:
            say(f"note: {note}")
        how = "Ctrl-C" if self.command else "Ctrl-C here"
        say(f"stop: {how} ({'kept' if self.args.keep else 'restores the Deployment'}); from "
            f"another shell: {self._stop_cmd()}")

    # -- the process -------------------------------------------------------------------------
    def _run_command(self, argv: list[str], child_env: dict[str, str]) -> int:
        from mockyard.devbridge.run import run_command

        def started(child: subprocess.Popen[bytes]) -> None:
            self.child = child
            de.update_session(self.dir, command_pid=child.pid)

        return run_command(argv, child_env, self.agent, say=say, started=started,
                           check=self._forward_check())

    def _serve_ide(self) -> int:
        from mockyard.devbridge.run import watch

        say("no command: start the application yourself with the environment above "
            "(--env-file for an IDE); Ctrl-C here ends the session")
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, lambda *_: self.stop_requested.set())
        try:
            return watch(lambda: 0 if self.stop_requested.is_set() else None, self.agent,
                         say=say, check=self._forward_check())
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _forward_check(self) -> Callable[[], None]:
        """Says when the port-forward to the bridge pod was restarted (for the watch loop)."""
        restarts = 0

        def check() -> None:
            nonlocal restarts
            if self.forward is not None and self.forward.restarts != restarts:
                restarts = self.forward.restarts
                say(f"the port-forward to the bridge pod dropped and was restarted ({restarts}"
                    f"x); the agent reconnects by itself: "
                    f"{' | '.join(self.forward.log[-2:])}")

        return check

    # -- shutdown ----------------------------------------------------------------------------
    def _start_janitor(self) -> None:
        log = open(self.dir / "janitor.log", "ab")  # noqa: SIM115 - handed to the child
        self.janitor = subprocess.Popen(
            [sys.executable, "-m", "mockyard.cli.dev", "--janitor", str(self.dir),
             str(self.h.kubeconfig), self.ns, self.name],
            stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        log.close()
        de.update_session(self.dir, janitor_pid=self.janitor.pid)

    def _shutdown(self) -> None:
        if self.child is not None and self.child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                self.child.terminate()
            try:
                self.child.wait(10)
            except subprocess.TimeoutExpired:
                self.child.kill()
        if self.agent is not None:
            self.agent.stop()
        if self.forward is not None:
            self.forward.stop()
        if self.taken and self.complete and self.args.keep:
            self._park()
        elif self.taken:
            say(f"restoring {self.ns}/{self.name} (Ctrl-C again leaves it to the janitor)")
            t0 = time.monotonic()
            res = de.restore(self.k, self.ns, self.name, say=say)
            de.clean_session(self.dir)
            say(f"restored {res.workload}: {res.replicas} replica(s) Ready in "
                f"{time.monotonic() - t0:.1f}s")
        if self.janitor is not None and self.janitor.stdin is not None:
            with contextlib.suppress(OSError):
                self.janitor.stdin.write(b"done\n")
                self.janitor.stdin.close()

    def _park(self) -> None:
        d = self.k.get_optional("deployment", self.name, namespace=self.ns)
        rec = dt.record_of(d) if d is not None else None
        if rec is not None:
            rec.kept = True
            self.k.run("patch", f"deployment/{self.name}", "-n", self.ns, "--type=merge", "-p",
                       json.dumps(dt.record_patch(rec)), timeout=30)
        say(f"kept the takeover (--keep): calls to {self.ns}/{self.name} wait 15 s and fail "
            f"until the next `mockyard dev` resumes it, or `{self._stop_cmd()}` restores it")


def local_listener(port: int) -> str | None:
    """Who answers on this machine's `port` (`pid N, <command>`), or None when it is free.
    On macOS the bind succeeds next to a wildcard listener (0.0.0.0 or ::), so the addresses
    inbound calls are relayed to are dialled too."""
    import socket

    def answers(host: str) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            return False

    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            taken = False
        except OSError:
            taken = True
    if not (taken or answers("127.0.0.1") or answers("::1")):
        return None
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return "another program"
    pid = next((ln[1:] for ln in out.splitlines() if ln.startswith("p")), None)
    cmd = next((ln[1:] for ln in out.splitlines() if ln.startswith("c")), None)
    return f"pid {pid}, {cmd}" if pid else "another program"


# ----------------------------------------------------------------------------- the janitor


def janitor(session_dir: Path, kubeconfig: Path, namespace: str, name: str) -> int:
    """Wait until `mockyard dev` ends; if it ended without saying so (SIGKILL, a crash),
    stop what it started and restore the Deployment."""
    from mockyard.cluster.kubectl import Kubectl
    from mockyard.core.runner import CommandRunner

    data = sys.stdin.buffer.read()
    if b"done" in data:
        return 0
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} mockyard dev for {namespace}/{name} ended without restoring; cleaning up",
          flush=True)
    deadline = time.monotonic() + 10
    while de.lock_alive(session_dir) and time.monotonic() < deadline:
        time.sleep(0.2)
    s = de.read_session(session_dir)
    for key in ("command_pid", "forward_pid"):
        pid = int(s.get(key) or 0)
        if pid > 0:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
    try:
        res = de.restore(Kubectl(CommandRunner(), kubeconfig), namespace, name,
                         say=lambda m: print(m, flush=True))
    except (MockyardError, CommandError) as e:
        print(f"restore failed: {e}; run `mockyard dev {name} -n {namespace} --stop`",
              flush=True)
        return 1
    de.clean_session(session_dir)
    print(f"restored {res.workload} ({res.replicas} replica(s)) in {res.seconds:.1f}s",
          flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--janitor"] and len(argv) == 5:
        return janitor(Path(argv[1]), Path(argv[2]), argv[3], argv[4])
    print("internal entry point of `mockyard dev`", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
