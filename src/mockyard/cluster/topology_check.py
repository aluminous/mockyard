"""`mockyard topology check`: everything about a topology file that can be validated without
a machine (docs/topology.md, "Checking a topology").

It runs the same code `up` runs before it touches the container runtime: the schema, the
folders and files the topology names, profiles, components, the emulator config folder, the
names `emulators.expose_to_targets` refers to, hostname clashes, and rendering of
`target_setup` and `hub_setup`. Nothing runs a command, reads the network or writes into the
workspace: the environment is built on a throw-away workspace with a runner that refuses every
command, and the emulator and Jenkins images are not built (their names are placeholders).
Podman, kubectl, helm, memory, network and images in a store are `mockyard doctor`'s.
"""

from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from pydantic import ValidationError

from mockyard.core.errors import MockyardError, TopologyError
from mockyard.core.runner import CommandRunner

_DOC = "mockyard docs topology"
_ANCHORS = {
    "schema": "keys", "name": "names", "runtime": "keys", "clusters": "components",
    "kubeconfigs": "kubeconfigs-for-the-hub", "expose": "exposed-hub-services",
    "mounts": "keys", "images": "images-and-the-registry-proxy", "target_setup": "target-setup",
    "emulators": "emulators", "jenkins": "jenkins", "hub_setup": "hub-setup",
    "spinnaker": "spinnaker-accounts", "app": "the-application-under-test", "egress": "egress",
    "reset_hook": "the-application-under-test",
    "istio": "istio-harness-tuning", "tls": "https-tls",
}
_KEY = re.compile(r"^([a-z_][\w-]*(?:\[\d+\])?(?:\.[\w-]+(?:\[\d+\])?)*): (.+)$", re.S)
_EMULATOR_IMAGE = "localhost/mockyard/emulators:built-by-up"
_JENKINS_IMAGE = "localhost/mockyard/jenkins:built-by-up"


@dataclass
class Problem:
    key: str
    """Dotted key path in the topology (`emulators.expose_to_targets`), or `file`."""
    message: str
    fix: str

    def line(self) -> str:
        return f"{self.key}: {self.message}; fix: {self.fix}"


@dataclass
class TopologyReport:
    file: Path
    problems: list[Problem] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    topology: Any = None
    """The loaded `Topology` (None when the schema check failed)."""
    resolved: bool = False
    """Profiles and components resolved: `doctor` can size its machine checks from it."""

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "file": str(self.file),
                "problems": [asdict(p) for p in self.problems], "summary": self.summary}


class _NoCommands(CommandRunner):
    """A runner that refuses every command: the check must not touch the machine."""

    def _spawn(self, argv: tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
        raise MockyardError(f"internal error: `mockyard topology check` tried to run "
                            f"`{' '.join(argv)}`")

    def passthrough(self, args: Any, **kwargs: Any) -> int:
        raise MockyardError("internal error: `mockyard topology check` tried to run a command")


def _doc_fix(key: str) -> str:
    top = re.split(r"[.\[]", key, maxsplit=1)[0]
    return f"see `{_DOC}#{_ANCHORS.get(top, 'keys')}`"


def _fix_for(key: str, message: str, hint: str | None = None) -> str:
    if hint:
        return hint
    if "unknown component or mock" in message:
        return ("list a mock folder name under mounts.mocks (its mock.yaml `name`), `mocks` "
                "for every mock, or an emulator the config folder enables (`ghes` needs "
                "ghes.yaml there)")
    if "unknown key" in message:
        return f"check the spelling; every key is listed in `{_DOC}#keys`"
    if "directory not found" in message:
        return "create the folder, or fix the path (relative to the topology file's folder)"
    if "file not found" in message:
        return "create the file, or fix the path (relative to the topology file's folder)"
    return _doc_fix(key)


def _problem(line: str, *, key: str | None = None, hint: str | None = None) -> Problem:
    """A `key: message` line (as TopologyError and format_validation_error give them)."""
    text = line.strip()
    m = _KEY.match(text)
    if m:  # the line names its key: more precise than the step's
        key, text = m.group(1), m.group(2)
    elif key is None:
        first = text.split(" ", 1)[0]
        key = first if re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)*", first) and \
            first.split(".")[0] in _ANCHORS else "topology"
    return Problem(key, text, _fix_for(key, text, hint))


def _errors(e: MockyardError) -> list[str]:
    if isinstance(e, TopologyError):
        return list(e.problems)
    return [e.message]


def check_topology(path: Path) -> TopologyReport:
    """Validate the topology file at `path` without a machine (see the module docstring)."""
    path = Path(path)
    report = TopologyReport(path)
    logger = logging.getLogger("mockyard")
    level = logger.level
    logger.setLevel(logging.WARNING)  # `up`'s progress lines (config synced, ...) are noise here
    try:
        topo = _load(path, report)
        if topo is None:
            return report
        report.topology = topo
        with tempfile.TemporaryDirectory(prefix="mockyard-topology-check-") as tmp:
            env = _environment(topo, Path(tmp), report)
            if env is not None:
                report.resolved = True
                _check_environment(env, report)
            report.summary = _summary(topo, env)
    except MockyardError as e:  # an unforeseen failure still reads as a problem
        report.problems += [_problem(x, hint=e.hint) for x in _errors(e)]
    finally:
        logger.setLevel(level)
    return report


# -- steps --------------------------------------------------------------------------------------
def _load(path: Path, report: TopologyReport) -> Any:
    from mockyard.cluster.topology import (
        Topology,
        format_validation_error,
        resolve_paths,
    )

    full = path.resolve()
    if not full.is_file():
        report.problems.append(Problem(
            "file", f"{full} not found",
            "pass -f <file>, or write ./mockyard.yaml (`mockyard docs workflows/new-environment`)"))
        return None
    try:
        data = yaml.safe_load(full.read_text())
    except yaml.YAMLError as e:
        report.problems.append(Problem("file", f"not valid YAML: {e}",
                                       "fix the YAML syntax at the line named"))
        return None
    if not isinstance(data, dict):
        report.problems.append(Problem("file", "expected a mapping at the top level",
                                       f"start from `{_DOC}#minimal-topologies`"))
        return None
    try:
        topo = Topology.model_validate(data)
    except ValidationError as e:
        report.problems += [_problem(x) for x in format_validation_error(e)]
        return None
    topo, missing = resolve_paths(topo, full.parent)
    report.problems += [_problem(x) for x in missing]
    topo._source = full
    return topo


def _environment(topo: Any, tmp: Path, report: TopologyReport) -> Any:
    """An Environment on a throw-away workspace, or None when profiles or components do not
    resolve (each failure is a problem)."""
    from mockyard.cluster.components import default_registry
    from mockyard.cluster.environment import Environment
    from mockyard.cluster.profiles import load_profile

    ok = True
    for ref in dict.fromkeys(c.profile for c in topo.clusters.values()):
        try:
            load_profile(ref, topo.base_dir)
        except MockyardError as e:
            ok = False
            keys = [f"clusters.{k}.profile" for k, c in topo.clusters.items() if c.profile == ref]
            for x in _errors(e):
                report.problems.append(Problem(keys[0], f"profile {ref!r}: {x}",
                                               e.hint or "a packaged profile (`modern`, "
                                               "`legacy`) or a path to a profile file"))
    registry = default_registry()
    for key, spec in topo.clusters.items():
        try:
            registry.resolve(spec.roles, spec.components)
        except MockyardError as e:
            ok = False
            report.problems.append(Problem(
                f"clusters.{key}.components", e.message,
                f"use only {', '.join(registry.names)}, or leave `components` out for the "
                "role defaults"))
    if not ok:
        return None
    try:
        env = Environment(topo, workspace=tmp, runner=_NoCommands(), cache_dir=tmp / "cache")
    except MockyardError as e:
        report.problems += [_problem(x, hint=e.hint) for x in _errors(e)]
        return None
    # No image builds: the names are placeholders (they appear only in `${emulators.image}`).
    env.emulator_build = lambda: SimpleNamespace(name=_EMULATOR_IMAGE)
    env.jenkins_build = lambda: SimpleNamespace(name=_JENKINS_IMAGE)
    env._node_platform = "linux/unknown"
    return env


def _check_environment(env: Any, report: TopologyReport) -> None:
    from mockyard.cluster.mounts import prepare_share
    from mockyard.cluster.setup import render_files, render_hub_setup

    seen: set[str] = {p.message for p in report.problems}

    def add(p: Problem) -> None:
        if p.message not in seen:
            seen.add(p.message)
            report.problems.append(p)

    def attempt(key: str | None, fn: Any) -> bool:
        try:
            fn()
            return True
        except MockyardError as e:
            for x in _errors(e):
                add(_problem(x, key=key, hint=e.hint))
        except OSError as e:
            add(_problem(f"cannot read {e.filename}: {e.strerror}", key=key or "topology"))
        return False

    topo = env.topology
    try:
        env.check_components()
    except TopologyError as e:
        for x in e.problems:
            add(_problem(x, hint="leave unsupported components out with `components: [...]` "
                         "on the cluster, or use a profile that pins them"))
    _check_mocks(topo, add)
    if env.emulators_enabled:
        prepare_share(env.layout)
        if not attempt("emulators.config",
                       lambda: env.sync_emulator_config(fetch_sources=False)):
            return  # the plan below reads the synced folder
        if not attempt("emulators.config", env.emulator_plan):
            return
        mocks = topo.mounts.mocks
        if mocks is None or Path(mocks).is_dir():  # else mock names cannot be known
            attempt("emulators.expose_to_targets", env.exposed_to_targets)
    for h in env.targets():
        for i, p in enumerate(topo.target_setup):
            if Path(p).is_file():
                attempt(f"target_setup[{i}]",
                        lambda h=h, p=p: render_files([p], env.setup_variables(h)))
    readable = all(Path(f).is_file() for f in _setup_files(topo))
    for i, item in enumerate(topo.hub_setup):
        if readable:
            attempt(f"hub_setup[{i}]",
                    lambda item=item: render_hub_setup([item], env.setup_variables(env.hub)))
    if readable:  # what is left: hostname clashes with the emulators
        attempt(None, env.check_wiring)


def _setup_files(topo: Any) -> list[Path]:
    files = list(topo.target_setup)
    for item in topo.hub_setup:
        files += [item.path] if item.path is not None else list(item.configmap.files.values())
    return files


def _rbac_summary(kc: Any) -> str:
    r = kc.rbac
    if kc.service_account is None:
        return "cluster-admin"
    if r is None:
        return "bound by your manifests"
    what = (f"{len(r.rules)} inline rule(s)" if r.rules is not None
            else f"{r.role.kind} {r.role.name} from your manifests")
    return what + (f" in {', '.join(r.namespaces)}" if r.namespaces else ", cluster-wide")


def _check_mocks(topo: Any, add: Any) -> None:
    """Each mock folder's `mock.yaml` loads (the host would serve a broken one as 503)."""
    from mockyard.mocks.check import find_mock_folders
    from mockyard.mocks.spec import MockConfig, MockSpecError

    mocks = topo.mounts.mocks
    if mocks is None or not Path(mocks).is_dir():
        return
    claims: dict[str, tuple[str, tuple[int, ...], tuple[int, ...]]] = {}
    for folder in find_mock_folders(Path(mocks)):
        try:
            cfg = MockConfig.load(folder)
        except MockSpecError as e:
            add(Problem("mounts.mocks", f"mock {folder.name}: {e}",
                        f"`mockyard mock check {folder.name} --dir {mocks}` names the fix"))
            continue
        for host in cfg.hostnames:
            claims.setdefault(host, (cfg.name, cfg.ports, cfg.tls_ports))
    # A manifest that calls a mock's hostname on a port the mock does not claim would time
    # out in the cluster (no Service port): say so now. `https://host:port` needs a TLS claim
    # (`https://host:port` in hostnames), any other `host:port` a plain one.
    for f in _setup_files(topo):
        try:
            text = Path(f).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        for host, (name, ports, tls_ports) in claims.items():
            for m in re.finditer(rf"(?<![\w.-]){re.escape(host)}:(\d+)\b", text):
                port = int(m.group(1))
                tls = text[:m.start()].endswith("https://")
                have = (443, *tls_ports) if tls else (80, *ports)
                if port in have:
                    continue
                scheme, claim = ("https://", f"https://{host}:{port}") if tls else \
                    ("", f"{host}:{port}")
                add(Problem("mounts.mocks",
                            f"{Path(f).name} calls {scheme}{host}:{port}, but mock {name} "
                            f"answers {scheme}{host} on port {', '.join(map(str, have))} only "
                            "(other ports time out in the cluster)",
                            f"claim the port in mock {name}'s mock.yaml: hostnames: [{claim}]"))


# -- summary ------------------------------------------------------------------------------------
def _summary(topo: Any, env: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"name": topo.name, "clusters": {}}
    for key, c in topo.clusters.items():
        comps = list(env.components[key]) if env is not None else None
        out["clusters"][key] = {
            "profile": c.profile, "roles": list(c.roles),
            "components": [x.name for x in comps] if comps is not None else c.components,
        }
    if topo.runtime.cgroup_driver != "systemd":
        out["cgroup_driver"] = topo.runtime.cgroup_driver
    out["kube_contexts"] = [
        {"secret": f"{kc.namespace}/{kc.secret}", "contexts": dict(kc.contexts),
         "current": kc.effective_current_context,
         "identity": (f"{kc.service_account.namespace}/{kc.service_account.name}"
                      if kc.service_account else "cluster-admin"),
         "rbac": _rbac_summary(kc),
         "files": f"{kc.namespace}/{kc.files}" if kc.files else None}
        for kc in topo.kubeconfigs]
    out["exposed"] = [
        {"name": f"{e.namespace}/{e.name}", "service": f"{e.service}:{e.port}",
         "node_port": e.node_port, "hostnames": list(e.hostnames)} for e in topo.expose]
    out["mocks_dir"] = str(topo.mounts.mocks) if topo.mounts.mocks else None
    reach: dict[str, list[str]] = {}
    if env is not None:
        try:
            reach = {k: hosts for k, (_, hosts) in env.exposed_to_targets().items()}
        except MockyardError:
            reach = {}
    e = topo.emulators
    out["reachable_from_targets"] = {
        "entries": list(e.expose_to_targets) if e and e.enabled else [],
        "hostnames": reach,
    }
    out["local_images"] = [
        {"ref": i.ref, "source": i.source, "clusters": topo.image_clusters(i)}
        for i in topo.local_images]
    out["pinned_images"] = [i.ref for i in topo.pinned_images]
    if topo.spinnaker is not None:
        out["spinnaker_accounts"] = dict(topo.spinnaker.accounts)
        out["spinnaker_auth"] = _spinnaker_auth(topo)
    if topo.jenkins is not None and topo.jenkins.enabled:
        out["jenkins"] = {"labels": list(topo.jenkins.labels)}
    if topo.app is not None:
        out["app"] = f"{topo.app.namespace}/{topo.app.service}:{topo.app.port}"
    if topo.reset_hook is not None:
        out["reset_hook"] = f"{topo.reset_hook.path}:{topo.reset_hook.function}"
    out["rollouts_time_scale"] = topo.rollouts.time_scale
    out["tls_ca"] = (f"provided: {topo.tls.ca.cert}" if topo.tls.ca is not None
                     else f"generated by `up` in .mockyard/{topo.name}/share/ca")
    from mockyard.cluster.env_ca import corp_cas

    corp, found = corp_cas(topo.base_dir)
    if found:
        out["tls_ca"] += f"; ca-bundle.pem also gets {len(found)} CA(s) from {corp}"
    return out


def _spinnaker_auth(topo: Any) -> str:
    """One report line: what config/spinnaker/auth.yaml enables and the client certificates
    `spinnaker.client_certs` delivers (report only; docs/spinnaker.md)."""
    from mockyard_emulators.spinnaker.auth import AuthConfig, AuthConfigError

    folder = topo.emulators.config if topo.emulators else None
    try:
        auth = AuthConfig.load(folder / "spinnaker" / "auth.yaml") if folder else AuthConfig()
    except AuthConfigError as exc:
        return f"auth.yaml invalid: {exc}"
    x = auth.x509 if auth.enabled else None
    text = ("off (no auth.yaml)" if not auth.enabled else ", ".join(
        [*(["basic"] if auth.basic else []), *([f"x509 port {x.port}, role_oid "
                                                  f"{x.role_oid or 'unset'}"] if x else [])]))
    certs = [f"{c.namespace}/{c.secret} ({c.user}{' ' + ','.join(c.roles) if c.roles else ''})"
             for c in topo.spinnaker.client_certs]
    if certs:
        text += "; client certs " + ", ".join(certs)
        if x is None:
            text += " (x509 is not enabled: nothing accepts them)"
        elif not x.role_oid and any(c.roles for c in topo.spinnaker.client_certs):
            text += " (their roles are ignored without x509.role_oid)"
    return text


def summary_lines(summary: dict[str, Any]) -> list[str]:
    if not summary:
        return []
    lines = [f"environment {summary['name']}"]
    width = max(len(k) for k in summary["clusters"])
    for key, c in summary["clusters"].items():
        comps = ", ".join(c["components"]) if c["components"] else "none"
        lines.append(f"  cluster {key.ljust(width)}  profile {c['profile']}, roles "
                     f"{', '.join(c['roles'])}; components {comps}")
    if "cgroup_driver" in summary:
        lines.append(f"  cgroup driver {summary['cgroup_driver']} in every cluster's node")
    for kc in summary["kube_contexts"]:
        ctx = ", ".join(f"{n} -> {k}" + (" (current)" if n == kc["current"] else "")
                        for n, k in kc["contexts"].items())
        lines.append(f"  kube contexts in Secret {kc['secret']}: {ctx}")
        if kc.get("identity", "cluster-admin") != "cluster-admin":
            lines.append(f"    as service account {kc['identity']} ({kc['rbac']})"
                         + (f"; files in Secret {kc['files']}" if kc.get("files") else ""))
        elif kc.get("files"):
            lines.append(f"    cluster-admin; files in Secret {kc['files']}")
    for e in summary["exposed"]:
        names = ", ".join(e["hostnames"]) or "(no hostname: the hub node's name)"
        lines.append(f"  exposed {e['name']} ({e['service']}) on node port {e['node_port']} "
                     f"as {names}")
    reach = summary["reachable_from_targets"]
    if reach["entries"]:
        hosts = ", ".join(dict.fromkeys(h for v in reach["hostnames"].values() for h in v))
        lines.append(f"  reachable from targets: {', '.join(reach['entries'])}"
                     + (f" (hostnames there: {hosts})" if hosts else ""))
    else:
        lines.append("  reachable from targets: no emulator or mock "
                     "(emulators.expose_to_targets is empty)")
    if summary["mocks_dir"]:
        lines.append(f"  mocks folder {summary['mocks_dir']}")
    for i in summary["local_images"]:
        src = "" if i["source"] == i["ref"] else f" built as {i['source']}"
        lines.append(f"  local image {i['ref']}{src} in {', '.join(i['clusters'])}")
    if summary["pinned_images"]:
        lines.append(f"  images: {', '.join(summary['pinned_images'])}")
    if "spinnaker_accounts" in summary:
        lines.append("  spinnaker accounts: " + ", ".join(
            f"{a} -> {k}" for a, k in summary["spinnaker_accounts"].items()))
        lines.append(f"  spinnaker auth: {summary['spinnaker_auth']}")
    if "jenkins" in summary:
        lines.append(f"  jenkins, labels {', '.join(summary['jenkins']['labels']) or '(none)'}")
    if "app" in summary:
        lines.append(f"  app {summary['app']}")
    if "reset_hook" in summary:
        lines.append(f"  reset hook {summary['reset_hook']} (run by every yard reset)")
    if ca := summary.get("tls_ca"):
        lines.append(f"  https CA {ca}; ConfigMap mockyard-ca in every namespace")
    scale = summary.get("rollouts_time_scale", 1.0)
    if scale != 1:
        lines.append(f"  rollouts time scale {scale:g}: timed pauses, analysis intervals and "
                     f"scale-down delays run at {scale * 100:g} % in tests (cluster backend)")
    return lines
