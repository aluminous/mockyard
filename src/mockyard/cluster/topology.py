"""The topology file (`mockyard.yaml`, schema 1) as pydantic models, plus loading and hashing.

See docs/topology.md for the format.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Mapping
from ipaddress import IPv4Network
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from mockyard.cluster.network import Subnets, allocate_subnets
from mockyard.cluster.profiles import Profile
from mockyard.core import naming
from mockyard.core.errors import TopologyError

DEFAULT_TOPOLOGY_FILE = "mockyard.yaml"
Role = Literal["hub", "target"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class RuntimeSpec(_Strict):
    provider: Literal["podman", "docker"] = "podman"
    cgroup_driver: Literal["systemd", "cgroupfs"] = Field(
        default="systemd", description="cgroupfs: for runtimes whose containers cannot use "
        "systemd cgroups (gVisor-based sandboxes); systemd: Kind's defaults, nothing added")


class ClusterSpec(_Strict):
    profile: str = "modern"
    roles: list[Role] = Field(min_length=1)
    pod_subnet: IPv4Network | None = None
    service_subnet: IPv4Network | None = None
    components: list[str] | None = Field(
        default=None, description="override of the role defaults (targets: argo-rollouts, istio)"
    )

    @field_validator("roles")
    @classmethod
    def _unique_roles(cls, v: list[Role]) -> list[Role]:
        if len(set(v)) != len(v):
            raise ValueError("roles must not repeat")
        return v


class ServiceAccountRef(_Strict):
    """A ServiceAccount Mockyard creates (with its namespace) in each cluster of an entry."""

    namespace: str
    name: str

    @field_validator("namespace")
    @classmethod
    def _ns(cls, v: str) -> str:
        return naming.check_dns_label(v, "namespace")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return naming.check_dns_name(v, "service account name")

    @property
    def user(self) -> str:
        return f"system:serviceaccount:{self.namespace}:{self.name}"


class RoleRef(_Strict):
    """A Role or ClusterRole your own manifests define (target_setup, hub_setup)."""

    kind: Literal["ClusterRole", "Role"] = "ClusterRole"
    name: str


class RbacSpec(_Strict):
    """What a `kubeconfigs` entry's ServiceAccount may do: inline `rules` (Mockyard creates a
    ClusterRole) or a `role` of yours, bound cluster-wide or in `namespaces`."""

    rules: list[dict[str, Any]] | None = None
    role: RoleRef | None = None
    namespaces: list[str] = Field(default_factory=list)

    @field_validator("namespaces")
    @classmethod
    def _nss(cls, v: list[str]) -> list[str]:
        return [naming.check_dns_label(n, "namespace") for n in v]

    @model_validator(mode="after")
    def _one(self) -> RbacSpec:
        if (self.rules is None) == (self.role is None):
            raise ValueError("give either `rules` (inline) or `role` (a Role or ClusterRole "
                             "your manifests define), not both or neither")
        if self.rules is not None:
            for i, r in enumerate(self.rules):
                if not isinstance(r, dict) or not r.get("verbs"):
                    raise ValueError(f"rules[{i}]: a PolicyRule needs `verbs` (and "
                                     "`apiGroups`/`resources` or `nonResourceURLs`)")
        if self.role is not None and self.role.kind == "Role" and not self.namespaces:
            raise ValueError("a `Role` is namespaced: list the `namespaces` to bind it in")
        return self


class KubeconfigSpec(_Strict):
    """A kubeconfig Secret created in the hub, with one context per entry of `contexts`.

    Without `service_account` the credentials are cluster-admin (ServiceAccount
    `kube-system/mockyard-hub`); with it, that ServiceAccount with `rbac` (or with whatever
    your own manifests bind to it). `files` adds a Secret of token, CA and server files."""

    namespace: str
    secret: str
    key: str = "config"
    contexts: dict[str, str] = Field(min_length=1, description="context name -> cluster key")
    current_context: str | None = None
    service_account: ServiceAccountRef | None = None
    rbac: RbacSpec | None = None
    files: str | None = Field(default=None, description="Secret of <context>.token/.ca.crt/"
                              ".server files, in `namespace`")

    @field_validator("files")
    @classmethod
    def _files(cls, v: str | None) -> str | None:
        return None if v is None else naming.check_dns_name(v, "secret name")

    @model_validator(mode="after")
    def _identity(self) -> KubeconfigSpec:
        if self.rbac is not None and self.service_account is None:
            raise ValueError("`rbac` needs `service_account` (without one the entry's "
                             "credentials are cluster-admin)")
        sa = self.service_account
        if sa is not None and (sa.namespace, sa.name) == ("kube-system", "mockyard-hub"):
            raise ValueError("service_account kube-system/mockyard-hub is Mockyard's own "
                             "(cluster-admin): leave `service_account` out for it")
        if self.files is not None and self.files == self.secret:
            raise ValueError(f"files: Secret {self.files!r} is also the kubeconfig `secret`")
        return self

    @field_validator("namespace")
    @classmethod
    def _ns(cls, v: str) -> str:
        return naming.check_dns_label(v, "namespace")

    @field_validator("secret")
    @classmethod
    def _secret(cls, v: str) -> str:
        return naming.check_dns_name(v, "secret name")

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        if not v or not all(c.isalnum() or c in "-._" for c in v):
            raise ValueError(f"key {v!r} must be letters, digits, '-', '_' or '.'")
        return v

    @model_validator(mode="after")
    def _current(self) -> KubeconfigSpec:
        if self.current_context is not None and self.current_context not in self.contexts:
            raise ValueError(
                f"current_context {self.current_context!r} is not one of the contexts "
                f"({', '.join(self.contexts)})"
            )
        return self

    @property
    def effective_current_context(self) -> str:
        return self.current_context or next(iter(self.contexts))


class ExposeSpec(_Strict):
    """A hub Service made reachable from the other clusters on a fixed NodePort."""

    name: str
    namespace: str
    service: str
    port: int = Field(ge=1, le=65535)
    node_port: int = Field(ge=30000, le=32767)
    hostnames: list[str] = Field(default_factory=list)

    @field_validator("name", "namespace", "service")
    @classmethod
    def _labels(cls, v: str) -> str:
        return naming.check_dns_label(v)

    @field_validator("hostnames")
    @classmethod
    def _hostnames(cls, v: list[str]) -> list[str]:
        for h in v:
            naming.check_dns_name(h)
        return v

    @property
    def alias_name(self) -> str:
        return f"{self.name}-nodeport"


class ImageSpec(_Strict):
    """An image the clusters may run (all clusters by default; `clusters`/`roles` limit the
    nodes the registry proxy serves it to).

    A pinned image (the default) is fetched into the cache, locked and bundled; the registry
    proxy serves it from the cache. A local image (`local: true`, or `local: <local name>`) is
    whatever the host runtime's image store holds under that name now (`podman build -t ...`):
    the registry proxy serves it as `ref`, it is never locked or bundled."""

    ref: str
    clusters: list[str] | None = None
    roles: list[Role] | None = None
    local: bool | str = Field(
        default=False,
        description="true: `ref` is the name in the local image store; a string: the local "
        "name the image is built as (served under `ref`)",
    )

    @field_validator("ref")
    @classmethod
    def _ref(cls, v: str) -> str:
        from mockyard.cluster.images import parse_ref

        parse_ref(v)
        return v

    @field_validator("local")
    @classmethod
    def _local(cls, v: bool | str) -> bool | str:
        if isinstance(v, str):
            from mockyard.cluster.images import parse_ref

            try:
                r = parse_ref(v)
            except ValueError as e:
                raise ValueError(f"local {v!r}: {e}") from None
            if r.digest:
                raise ValueError(f"local {v!r}: a local name has no digest")
        return v

    @model_validator(mode="after")
    def _local_ref(self) -> ImageSpec:
        if self.local is not False and "@" in self.ref:
            raise ValueError(f"local image {self.ref!r}: give `ref` by tag (no digest); the "
                             "proxy serves whatever the local store holds")
        return self

    @property
    def is_local(self) -> bool:
        return self.local is not False

    @property
    def source(self) -> str:
        """The local name in the runtime's store (for a local image)."""
        return self.ref if self.local is True else str(self.local)


class ImagesSpec(_Strict):
    """`images:` either a list of references (shorthand) or `{source, refs}`."""

    source: Literal["runtime", "curl-oci"] | None = Field(
        default=None,
        description="default: curl-oci when the system curl exists (the cache-backed source "
        "that works offline and behind TLS interception), else runtime; offline: curl-oci",
    )
    refs: list[ImageSpec] = Field(default_factory=list)

    @field_validator("refs", mode="before")
    @classmethod
    def _shorthand(cls, v: object) -> object:
        if isinstance(v, list):
            return [{"ref": i} if isinstance(i, str) else i for i in v]
        return v


class EmulatorsSpec(_Strict):
    """The emulator Pod in the hub (control, ghes, mocks, ...; docs/serve.md)."""

    enabled: bool = True
    config: Path | None = Field(
        default=None, description="consumer config folder, synced into share/config"
    )
    expose_to_targets: list[str] = Field(
        default_factory=list, description="'ghes' and/or project mock names reachable from targets"
    )
    node_port_base: int = Field(default=30300, ge=30000, le=32600)
    """Hub NodePorts for target access: base + the component's port offset (ghes 30301), and
    for HTTPS 100 more (ghes 30401)."""

    @field_validator("expose_to_targets")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        for n in v:
            naming.check_dns_label(n, "expose_to_targets entry")
        return v


class JenkinsUser(_Strict):
    """A user of Jenkins's own user database (`jenkins.security`)."""

    name: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")
    password: str | None = Field(default=None, description="a test password (default: "
                                 "generated per environment; tests read it from yard.jenkins)")
    admin: bool = False
    permissions: list[str] = Field(default_factory=list, description="matrix permissions as "
                                   "`Group/Name` (Overall/Read, Job/Build); needs matrix-auth")

    @field_validator("permissions")
    @classmethod
    def _perms(cls, v: list[str]) -> list[str]:
        for p in v:
            if not re.fullmatch(r"[A-Za-z ]+/[A-Za-z ]+", p):
                raise ValueError(f"permission {p!r}: write it as `Group/Name` (Job/Build)")
        return v


class JenkinsSecuritySpec(_Strict):
    """Opt-in security (docs/jenkins.md, "Security"): Jenkins's own user database with these
    users, and an authorization strategy Mockyard sets (matrix with matrix-auth, else
    logged-in users can do anything)."""

    users: list[JenkinsUser] = Field(default_factory=list)
    anonymous_read: bool = Field(default=False, description="anonymous users may read")

    @field_validator("users")
    @classmethod
    def _unique(cls, v: list[JenkinsUser]) -> list[JenkinsUser]:
        names = [u.name for u in v]
        if "mockyard" in names:
            raise ValueError("`mockyard` is Mockyard's own admin user; choose another name")
        if len(set(names)) != len(names):
            raise ValueError("user names must be unique")
        return v


_LABEL = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"


class JenkinsAgentSpec(_Strict):
    """A static inbound agent: `replicas` pods of `image` (any image with the project's
    toolchain, a shell and glibc), each a permanent node `<name>` (one replica) or
    `<name>-1..n` (docs/jenkins.md, "Agents")."""

    name: str = Field(max_length=40)
    labels: list[str] = Field(default_factory=list)
    image: str
    executors: int = Field(default=2, ge=1, le=16)
    replicas: int = Field(default=1, ge=0, le=10)
    mode: Literal["normal", "exclusive"] = Field(
        default="normal", description="exclusive: only builds that ask for its labels")
    env: dict[str, str] = Field(default_factory=dict, description="container environment "
                                "(values may use the hub_setup `${...}` variables)")
    resources: dict[Literal["requests", "limits"], dict[Literal["cpu", "memory"], str]] = Field(
        default_factory=dict, description="container requests/limits (default: requests "
        "cpu 50m, memory 256Mi; limits memory 1Gi)")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        naming.check_dns_label(v, "jenkins.agents name")
        if v == "built-in":
            raise ValueError("`built-in` is Jenkins's own node")
        return v

    @field_validator("labels")
    @classmethod
    def _labels(cls, v: list[str]) -> list[str]:
        for label in v:
            if not re.fullmatch(_LABEL, label):
                raise ValueError(f"label {label!r}: letters, digits, '_', '-' and '.' only")
        return v

    @field_validator("image")
    @classmethod
    def _image(cls, v: str) -> str:
        from mockyard.cluster.images import parse_ref

        parse_ref(v)
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        for k in v:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                raise ValueError(f"env name {k!r}: letters, digits and '_' only")
            if k.startswith("MOCKYARD_"):
                raise ValueError(f"env {k!r} is set by Mockyard (docs/jenkins.md)")
        return v

    def node_names(self, replicas: int | None = None) -> list[str]:
        """Jenkins node names: `<name>` for one replica, else `<name>-1` ... `<name>-n`
        (scaled up from one replica: `<name>`, `<name>-2`, ...)."""
        n = self.replicas if replicas is None else replicas
        if self.replicas == 1:
            return [self.name if i == 1 else f"{self.name}-{i}" for i in range(1, n + 1)]
        return [f"{self.name}-{i}" for i in range(1, n + 1)]


class JenkinsSpec(_Strict):
    """The real Jenkins in the hub (docs/jenkins.md). Present means enabled."""

    enabled: bool = True
    plugins: list[str | dict[str, Any]] = Field(
        default_factory=list,
        description="plugins added to Mockyard's default set: `name`, `name:version` or "
        "{name, version}; resolved and pinned in the project's lock",
    )
    plugins_file: Path | None = Field(
        default=None, description="a plugin manager `plugins.txt` (name[:version] per line) "
        "whose plugins are added too")
    config: Path | None = Field(
        default=None, description="folder with casc/*.yaml (Configuration as Code) and "
        "jobs/*.groovy (Job DSL seeds); default: `<emulators.config>/jenkins` if it exists")
    secrets: Path | None = Field(
        default=None, description="folder of secret files: each file NAME is ${NAME} in CasC "
        "(default: `<config>/secrets` if it exists); keep it out of version control")
    env: dict[str, str] = Field(
        default_factory=dict, description="environment variables of the Jenkins container "
        "(values may use the hub_setup `${...}` variables); ${NAME} in CasC")
    security: JenkinsSecuritySpec | None = None
    hostnames: list[str] = Field(
        default_factory=list,
        description="production-like in-cluster names besides `jenkins` (e.g. jenkins.acme.test)",
    )
    executors: int = Field(default=2, ge=0, le=16, description="executors of the built-in "
                           "node (default 2; 0 when `agents` are declared)")
    heap: str = Field(default="768m", pattern=r"^[1-9][0-9]*[mg]$", description="JVM -Xmx")
    memory_limit: str = Field(default="2Gi", pattern=r"^[1-9][0-9]*(Mi|Gi)$")
    labels: list[str] = Field(
        default_factory=list,
        description="labels of the built-in node, so node('x') / agent { label 'x' } run there",
    )
    agents: list[JenkinsAgentSpec] = Field(
        default_factory=list, description="static inbound agents: pods of a toolchain image "
        "with labels (docs/jenkins.md, Agents)")

    @model_validator(mode="before")
    @classmethod
    def _built_in_default(cls, data: Any) -> Any:
        # Production shape: with agents, nothing builds on the controller unless asked.
        if isinstance(data, dict) and data.get("agents") and "executors" not in data:
            return {**data, "executors": 0}
        return data

    @field_validator("labels")
    @classmethod
    def _labels(cls, v: list[str]) -> list[str]:
        for label in v:
            if not re.fullmatch(_LABEL, label):
                raise ValueError(f"label {label!r}: letters, digits, '_', '-' and '.' only")
        return v

    @field_validator("agents")
    @classmethod
    def _agents(cls, v: list[JenkinsAgentSpec]) -> list[JenkinsAgentSpec]:
        seen: dict[str, str] = {}
        for a in v:
            for node in a.node_names(max(a.replicas, 1)):
                if node in seen:
                    raise ValueError(f"agent {a.name!r}: node name {node!r} is also "
                                     f"{seen[node]!r}'s; choose distinct names")
                seen[node] = a.name
        return v

    @field_validator("hostnames")
    @classmethod
    def _hostnames(cls, v: list[str]) -> list[str]:
        for h in v:
            naming.check_dns_name(h)
            if h == "jenkins":
                raise ValueError("`jenkins` is always a hostname; list only additional names")
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        for k in v:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                raise ValueError(f"env name {k!r}: letters, digits and '_' only")
            if k.startswith("MOCKYARD_") or k in ("JAVA_OPTS", "JENKINS_HOME",
                                                  "CASC_JENKINS_CONFIG", "SECRETS"):
                raise ValueError(f"env {k!r} is set by Mockyard (docs/jenkins.md)")
        return v

    @field_validator("plugins")
    @classmethod
    def _plugins(cls, v: list[str | dict[str, Any]]) -> list[str | dict[str, Any]]:
        from mockyard.fetch.errors import FetchError
        from mockyard.fetch.jenkins_plugins import parse_plugin_entry

        for i, item in enumerate(v):
            try:
                parse_plugin_entry(item, f"plugins[{i}]")
            except FetchError as e:
                raise ValueError(e.message) from None
        return v

    def additions(self) -> dict[str, str | None]:
        """The project's plugins (`plugins` and `plugins_file`, resolved paths): name ->
        version or None. Raises ValueError on a conflict or an unreadable file."""
        from mockyard.fetch.errors import FetchError
        from mockyard.fetch.jenkins_plugins import parse_plugin_entry, parse_plugins_txt

        out: dict[str, str | None] = {}
        try:
            if self.plugins_file is not None:
                out.update(parse_plugins_txt(self.plugins_file.read_text(),
                                             str(self.plugins_file)))
            for i, item in enumerate(self.plugins):
                name, version = parse_plugin_entry(item, f"jenkins.plugins[{i}]")
                if name in out and out[name] != version and out[name] is not None \
                        and version is not None:
                    raise ValueError(f"jenkins.plugins[{i}]: {name} {version}, but "
                                     f"plugins_file pins {out[name]}")
                out[name] = version or out.get(name)
        except FetchError as e:
            raise ValueError(e.message) from None
        except OSError as e:
            raise ValueError(f"jenkins.plugins_file: {e}") from None
        return dict(sorted(out.items()))


class SpinnakerClientCert(_Strict):
    """A client certificate for Gate's x509 API port, signed by the test CA of the synced
    config (`spinnaker/x509/`), stored as Secret `<namespace>/<secret>` (`tls.crt`,
    `tls.key`, `ca.crt`) in the hub."""

    user: str = Field(min_length=1, description="e-mail (the e-mail SAN) or a name (the CN)")
    namespace: str
    secret: str
    roles: list[str] = Field(default_factory=list, description="roles in the role OID")

    @field_validator("namespace")
    @classmethod
    def _ns(cls, v: str) -> str:
        return naming.check_dns_label(v)

    @field_validator("secret")
    @classmethod
    def _secret(cls, v: str) -> str:
        return naming.check_dns_name(v, "secret name")


class SpinnakerSpec(_Strict):
    """The Spinnaker emulator's Kubernetes accounts (docs/topology.md, "Spinnaker accounts").

    Mockyard builds a kubeconfig with one context per account (servers: the clusters' node DNS
    names, cluster-admin service-account tokens), stores it in Secret
    `mockyard-system/<secret>`, mounts it into the `spinnaker` container and writes the
    generated `spinnaker/accounts.yaml` into the synced config folder."""

    accounts: dict[str, str] = Field(min_length=1, description="account name -> cluster key")
    secret: str = "spinnaker-kubeconfig"
    client_certs: list[SpinnakerClientCert] = Field(
        default_factory=list,
        description="Gate x509 client certificates as hub Secrets (docs/spinnaker.md)")

    @field_validator("accounts")
    @classmethod
    def _account_names(cls, v: dict[str, str]) -> dict[str, str]:
        for name in v:
            naming.check_dns_name(name, "account name")
        return v

    @field_validator("secret")
    @classmethod
    def _secret(cls, v: str) -> str:
        return naming.check_dns_name(v, "secret name")


class AppSpec(_Strict):
    """The application under test in the hub, for `yard.app` (docs/testing.md)."""

    name: str
    namespace: str
    service: str
    port: int = Field(ge=1, le=65535)
    health: str | None = Field(default="/healthz", description="GET path answering < 500")
    reset: str | None = Field(default=None, description="POST path that resets the app")
    reset_quiet: float = Field(
        default=2.0, ge=0, le=60,
        description="seconds to wait after the app's reset for late calls of the old epoch "
        "(Rollouts notifications), followed by a second reset",
    )

    @field_validator("name", "namespace", "service")
    @classmethod
    def _labels(cls, v: str) -> str:
        return naming.check_dns_label(v)

    @field_validator("health", "reset")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("/"):
            raise ValueError(f"path {v!r} must start with '/'")
        return v


class ResetHookSpec(_Strict):
    """Project Python that `yard` runs on every reset, after the emulators are back at
    baseline: `function(yard)` in the file `path` (docs/testing.md, "Reset hook")."""

    path: Path = Field(description="a Python file, relative to the topology file")
    function: str = Field(default="reset", description="the function in it: `def f(yard)`")
    timeout: float = Field(default=60.0, gt=0, le=3600,
                           description="seconds after which a hook still running fails the reset")

    @field_validator("function")
    @classmethod
    def _function(cls, v: str) -> str:
        if not v.isidentifier():
            raise ValueError(f"{v!r} is not a Python function name")
        return v


class ConfigMapItem(_Strict):
    name: str
    namespace: str
    files: dict[str, Path] = Field(min_length=1, description="data key -> file")


class SetupItem(_Strict):
    """A manifest file (`path`, rendered with variables) or a ConfigMap built from files."""

    path: Path | None = None
    configmap: ConfigMapItem | None = None

    @model_validator(mode="after")
    def _one(self) -> SetupItem:
        if (self.path is None) == (self.configmap is None):
            raise ValueError("give exactly one of `path` or `configmap`")
        return self


class MountsSpec(_Strict):
    mocks: Path | None = Field(
        default=None, description="consumer folder mounted read-only at /mockyard/mocks in the hub"
    )


class CASpec(_Strict):
    cert: Path = Field(description="the CA certificate (PEM)")
    key: Path = Field(description="its unencrypted private key (PEM, EC or RSA)")


class TlsSpec(_Strict):
    """HTTPS towards the emulators (docs/tls.md, "In a cluster")."""

    ca: CASpec | None = Field(default=None, description="a CA of your own instead of the "
                              "environment CA Mockyard creates in share/ca")


class EgressSpec(_Strict):
    """Traffic from inside the clusters to the outside (docs/offline.md, "Egress")."""

    mode: Literal["report", "block", "off"] = "report"
    allow: list[str] = Field(
        default_factory=list,
        description="hostnames (each with its subdomains) or CIDRs that are neither reported "
        "nor blocked",
    )
    fail_tests: bool = Field(
        default=False, description="`yard` fails a passing test that produced egress"
    )

    @field_validator("allow")
    @classmethod
    def _allow(cls, v: list[str]) -> list[str]:
        from mockyard.cluster.egress import validate_allow_entry

        return [validate_allow_entry(e) for e in v]


class IstioSpec(_Strict):
    """How Mockyard installs Istio where a cluster runs it (docs/topology.md, "Istio harness
    tuning")."""

    harness_tuning: bool = Field(
        default=True,
        description="apply Mockyard's value overrides (small requests, one replica, no "
        "autoscaling, ClusterIP gateway, no cloud-platform discovery, a 1 s gateway readiness "
        "probe); false installs the charts' defaults (only the pull policy stays)",
    )


class RolloutsSpec(_Strict):
    """Argo Rollouts in tests (docs/testing.md, "Time scale")."""

    time_scale: float = Field(default=1.0, gt=0, le=1, description="`yard` runs timed "
                              "pauses, analysis intervals and scale-down delays at this "
                              "fraction of their duration (1: untouched)")


class Topology(_Strict):
    schema_version: Literal[1] = Field(alias="schema")
    name: str
    runtime: RuntimeSpec = Field(default_factory=RuntimeSpec)
    clusters: dict[str, ClusterSpec] = Field(min_length=1)
    kubeconfigs: list[KubeconfigSpec] = Field(default_factory=list)
    expose: list[ExposeSpec] = Field(default_factory=list)
    mounts: MountsSpec = Field(default_factory=MountsSpec)
    images: ImagesSpec = Field(default_factory=ImagesSpec)
    target_setup: list[Path] = Field(
        default_factory=list, description="manifest files applied to every target cluster"
    )
    emulators: EmulatorsSpec | None = None
    jenkins: JenkinsSpec | None = None
    hub_setup: list[SetupItem] = Field(
        default_factory=list, description="the application under test, applied in the hub"
    )
    spinnaker: SpinnakerSpec | None = None
    app: AppSpec | None = None
    reset_hook: ResetHookSpec | None = None
    egress: EgressSpec = Field(default_factory=EgressSpec)
    istio: IstioSpec = Field(default_factory=IstioSpec)
    rollouts: RolloutsSpec = Field(default_factory=RolloutsSpec)
    tls: TlsSpec = Field(default_factory=TlsSpec)

    _source: Path | None = PrivateAttr(default=None)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return naming.check_dns_label(v, "environment name")

    @field_validator("images", mode="before")
    @classmethod
    def _image_shorthand(cls, v: object) -> object:
        return {"refs": v} if isinstance(v, list) else v

    @field_validator("reset_hook", mode="before")
    @classmethod
    def _reset_hook_shorthand(cls, v: object) -> object:
        """`path/to/file.py:function`, or the file alone (function `reset`)."""
        if isinstance(v, str):
            path, sep, function = v.rpartition(":")
            return {"path": path, "function": function} if sep else {"path": v}
        return v

    @field_validator("hub_setup", mode="before")
    @classmethod
    def _setup_shorthand(cls, v: object) -> object:
        if isinstance(v, list):
            return [{"path": i} if isinstance(i, str) else i for i in v]
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> Topology:
        for key in self.clusters:
            naming.check_dns_label(key, "cluster key")
            naming.check_name_lengths(self.name, key)
        hubs = [k for k, c in self.clusters.items() if "hub" in c.roles]
        if len(hubs) != 1:
            found = ", ".join(hubs) if hubs else "none"
            raise ValueError(f"exactly one cluster must have role 'hub' (found: {found})")
        self.subnets()  # raises on overlap
        seen_secrets: set[tuple[str, str]] = set()
        for i, kc in enumerate(self.kubeconfigs):
            for ctx, cluster in kc.contexts.items():
                if cluster not in self.clusters:
                    raise ValueError(
                        f"kubeconfigs[{i}].contexts.{ctx}: unknown cluster {cluster!r} "
                        f"(clusters: {', '.join(self.clusters)})"
                    )
            for name in (kc.secret, kc.files):
                if name is None:
                    continue
                if (kc.namespace, name) in seen_secrets:
                    raise ValueError(f"kubeconfigs[{i}]: Secret {kc.namespace}/{name} repeats")
                seen_secrets.add((kc.namespace, name))
        seen_refs: dict[str, bool] = {}
        for i, img in enumerate(self.images.refs):
            for c in img.clusters or []:
                if c not in self.clusters:
                    raise ValueError(f"images.refs[{i}].clusters: unknown cluster {c!r}")
            key = _tagged(img.ref)
            if key in seen_refs and seen_refs[key] != img.is_local:
                raise ValueError(f"images.refs[{i}]: {img.ref} is listed both as a pinned and as "
                                 "a local image")
            seen_refs[key] = img.is_local
            if img.is_local and not self.image_clusters(img):
                where = (f"clusters {img.clusters}" if img.clusters is not None else "")
                if img.roles is not None:
                    where = (where + " and " if where else "") + f"roles {img.roles}"
                raise ValueError(f"images.refs[{i}]: local image {img.ref} is limited to {where}, "
                                 "but no cluster matches")
        if self.jenkins is not None and self.jenkins.enabled:
            hub = self.hub_key
            served = {_tagged(i.ref) for i in self.images.refs if hub in self.image_clusters(i)}
            for i, a in enumerate(self.jenkins.agents):
                if _tagged(a.image) not in served:
                    raise ValueError(
                        f"jenkins.agents[{i}].image: {a.image} is not declared under images: "
                        f"for the hub; add `{{ref: {a.image}, local: true}}` for an image you "
                        "build with `podman build`, or the reference to pin it (docs/jenkins.md, "
                        "Agents)")
        if self.emulators and self.emulators.enabled and self.emulators.expose_to_targets:
            if not any("hub" not in c.roles for c in self.clusters.values()):
                raise ValueError("emulators.expose_to_targets needs a target cluster")
        if self.spinnaker is not None:
            if not (self.emulators and self.emulators.enabled):
                raise ValueError("spinnaker: needs the emulators (add `emulators: {config: ...}`)")
            for account, cluster in self.spinnaker.accounts.items():
                if cluster not in self.clusters:
                    raise ValueError(
                        f"spinnaker.accounts.{account}: unknown cluster {cluster!r} "
                        f"(clusters: {', '.join(self.clusters)})"
                    )
        ports: dict[int, str] = {}
        hostnames: dict[str, str] = {}
        names: set[tuple[str, str]] = set()
        for i, ex in enumerate(self.expose):
            if (ex.namespace, ex.name) in names:
                raise ValueError(f"expose[{i}]: name {ex.namespace}/{ex.name} repeats")
            names.add((ex.namespace, ex.name))
            if ex.node_port in ports:
                raise ValueError(
                    f"expose[{i}].node_port {ex.node_port} is already used by {ports[ex.node_port]}"
                )
            ports[ex.node_port] = ex.name
            for h in ex.hostnames:
                if h in hostnames:
                    raise ValueError(
                        f"expose[{i}].hostnames: {h} is already used by {hostnames[h]}"
                    )
                hostnames[h] = ex.name
        return self

    # -- derived views -----------------------------------------------------------------------
    @property
    def hub_key(self) -> str:
        return next(k for k, c in self.clusters.items() if "hub" in c.roles)

    @property
    def source(self) -> Path | None:
        return self._source

    @property
    def base_dir(self) -> Path:
        return self._source.parent if self._source else Path.cwd()

    def subnets(self) -> dict[str, Subnets]:
        return allocate_subnets(
            [(k, c.pod_subnet, c.service_subnet) for k, c in self.clusters.items()]
        )

    def image_clusters(self, img: ImageSpec) -> list[str]:
        """Cluster keys an `images:` entry applies to."""
        return [k for k, c in self.clusters.items()
                if (img.clusters is None or k in img.clusters)
                and (img.roles is None or bool(set(img.roles) & set(c.roles)))]

    @property
    def pinned_images(self) -> list[ImageSpec]:
        return [i for i in self.images.refs if not i.is_local]

    @property
    def local_images(self) -> list[ImageSpec]:
        return [i for i in self.images.refs if i.is_local]

    def dns_clusters(self) -> list[str]:
        """Clusters that get CoreDNS rewrites for exposed hostnames: every cluster except a
        hub that is not also a target (so single-cluster mode resolves its own hostnames)."""
        return [k for k, c in self.clusters.items() if "hub" not in c.roles or "target" in c.roles]

    def renamed(self, name: str) -> Topology:
        """A copy with a different environment name (validated; used by tests)."""
        data = self.model_dump(by_alias=True)
        data["name"] = name
        try:
            copy = Topology.model_validate(data)
        except ValidationError as e:
            raise TopologyError("topology", format_validation_error(e)) from None
        copy._source = self._source
        return copy


def _tagged(ref: str) -> str:
    from mockyard.cluster.images import parse_ref

    return parse_ref(ref).tagged


def format_validation_error(err: ValidationError) -> list[str]:
    """One readable line per problem: `dotted.key: message`."""
    problems: list[str] = []
    for e in err.errors():
        loc = ".".join(str(p) for p in e["loc"] if p not in ("function-after",))
        msg = e["msg"].removeprefix("Value error, ")
        if e["type"] == "extra_forbidden":
            msg = "unknown key (check spelling; see `mockyard docs topology`)"
        elif e["type"] == "missing":
            msg = "required key is missing"
        elif e["type"] == "literal_error" and loc.endswith("schema"):
            msg = f"unsupported schema {e.get('input')!r}; this Mockyard reads schema 1"
        problems.append(f"{loc}: {msg}" if loc else msg)
    return problems


def parse_topology(data: object, source: str, base_dir: Path, *,
                   strict: bool = True) -> Topology:
    """`strict=False` (what `mockyard down` uses): folders and files the topology names need
    not exist (a branch switch may have removed them); keys are still validated."""
    if not isinstance(data, Mapping):
        raise TopologyError(source, ["expected a mapping at the top level"])
    try:
        topo = Topology.model_validate(data)
    except ValidationError as e:
        raise TopologyError(source, format_validation_error(e)) from None
    topo, problems = resolve_paths(topo, base_dir)
    if problems and strict:
        raise TopologyError(source, problems)
    return topo


def resolve_paths(topo: Topology, base_dir: Path) -> tuple[Topology, list[str]]:
    """The topology with every folder and file it names resolved against `base_dir`, plus
    one `key: problem` line per folder or file that does not exist."""
    problems: list[str] = []
    updates: dict[str, Any] = {}
    if topo.mounts.mocks is not None:
        mocks = (base_dir / topo.mounts.mocks).resolve()
        if not mocks.is_dir():
            problems.append(f"mounts.mocks: directory not found: {mocks}")
        updates["mounts"] = MountsSpec(mocks=mocks)
    setup = []
    for i, p in enumerate(topo.target_setup):
        full = (base_dir / p).resolve()
        if not full.is_file():
            problems.append(f"target_setup[{i}]: file not found: {full}")
        setup.append(full)
    if setup:
        updates["target_setup"] = setup
    if topo.emulators and topo.emulators.config is not None:
        cfg = (base_dir / topo.emulators.config).resolve()
        if not cfg.is_dir():
            problems.append(f"emulators.config: directory not found: {cfg}")
        updates["emulators"] = topo.emulators.model_copy(update={"config": cfg})
    items = []
    for i, item in enumerate(topo.hub_setup):
        if item.path is not None:
            full = (base_dir / item.path).resolve()
            if not full.is_file():
                problems.append(f"hub_setup[{i}].path: file not found: {full}")
            items.append(item.model_copy(update={"path": full}))
        else:
            assert item.configmap is not None
            files = {}
            for key, f in item.configmap.files.items():
                full = (base_dir / f).resolve()
                if not full.is_file():
                    problems.append(f"hub_setup[{i}].configmap.files.{key}: file not found: "
                                    f"{full}")
                files[key] = full
            cm = item.configmap.model_copy(update={"files": files})
            items.append(item.model_copy(update={"configmap": cm}))
    if items:
        updates["hub_setup"] = items
    if topo.jenkins is not None and topo.jenkins.enabled:
        updates["jenkins"] = _jenkins_paths(topo, base_dir, problems)
    if topo.tls.ca is not None:
        updates["tls"] = TlsSpec(ca=_ca_paths(topo.tls.ca, base_dir, problems))
    if topo.reset_hook is not None:
        updates["reset_hook"] = _reset_hook_path(topo.reset_hook, base_dir, problems)
    return (topo.model_copy(update=updates) if updates else topo), problems


def _reset_hook_path(hook: ResetHookSpec, base_dir: Path, problems: list[str]) -> ResetHookSpec:
    """`reset_hook` with its resolved path; a missing file, a file that is not Python or one
    that does not define the function is a problem (found by reading it, not by running it)."""
    full = (base_dir / hook.path).expanduser().resolve()
    if not full.is_file():
        problems.append(f"reset_hook.path: file not found: {full}")
    elif full.suffix != ".py":
        problems.append(f"reset_hook.path: {full} is not a Python file (.py)")
    else:
        try:
            names = _module_names(full.read_text())
        except (SyntaxError, ValueError) as e:
            problems.append(f"reset_hook.path: {full} is not valid Python: {e}")
        else:
            if names is not None and hook.function not in names:
                problems.append(
                    f"reset_hook.function: {full} defines no function {hook.function!r}; write "
                    f"`def {hook.function}(yard): ...` there or name the one it has "
                    f"(`reset_hook: {hook.path}:<function>`)")
    return hook.model_copy(update={"path": full})


def _module_names(source: str) -> set[str] | None:
    """Names a Python source binds at module level (also inside `if`, `try`, `with`), or None
    when that cannot be told without running it (`from x import *`)."""
    names: set[str] = set()
    todo = list(ast.parse(source).body)
    while todo:
        st = todo.pop()
        if isinstance(st, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(st.name)
        elif isinstance(st, ast.Import | ast.ImportFrom):
            if any(a.name == "*" for a in st.names):
                return None
            names.update(a.asname or a.name.split(".")[0] for a in st.names)
        elif isinstance(st, ast.Assign | ast.AnnAssign):
            for t in st.targets if isinstance(st, ast.Assign) else [st.target]:
                names.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
        elif isinstance(st, ast.If | ast.Try | ast.With):
            for part in ("body", "orelse", "finalbody"):
                todo += getattr(st, part, [])
            for handler in getattr(st, "handlers", []):
                todo += handler.body
    return names


def _ca_paths(ca: CASpec, base_dir: Path, problems: list[str]) -> CASpec:
    """`tls.ca` with resolved paths; a missing file or an unusable CA is a problem."""
    from mockyard.core.ca import CAError, load_provided

    cert, key = (base_dir / ca.cert).expanduser().resolve(), \
        (base_dir / ca.key).expanduser().resolve()
    missing = [f"tls.ca.{k}: file not found: {p}" for k, p in (("cert", cert), ("key", key))
               if not p.is_file()]
    problems += missing
    if not missing:
        try:
            load_provided(cert_file=cert, key_file=key, label="tls.ca")
        except CAError as e:
            problems.append(e.message)
    return CASpec(cert=cert, key=key)


def _jenkins_paths(topo: Topology, base_dir: Path, problems: list[str]) -> JenkinsSpec:
    j = topo.jenkins
    assert j is not None
    upd: dict[str, Any] = {}
    if j.plugins_file is not None:
        upd["plugins_file"] = (base_dir / j.plugins_file).resolve()
        if not upd["plugins_file"].is_file():
            problems.append(f"jenkins.plugins_file: file not found: {upd['plugins_file']}")
    if j.config is not None:
        upd["config"] = (base_dir / j.config).resolve()
        if not upd["config"].is_dir():
            problems.append(f"jenkins.config: directory not found: {upd['config']}")
    elif topo.emulators is not None and topo.emulators.config is not None:
        implicit = (base_dir / topo.emulators.config / "jenkins").resolve()
        if implicit.is_dir():
            upd["config"] = implicit
    if j.secrets is not None:
        upd["secrets"] = (base_dir / j.secrets).expanduser().resolve()
        if not upd["secrets"].is_dir():
            problems.append(f"jenkins.secrets: directory not found: {upd['secrets']}")
    elif upd.get("config") is not None and (upd["config"] / "secrets").is_dir():
        upd["secrets"] = upd["config"] / "secrets"
    new = j.model_copy(update=upd)
    if not any(p.startswith("jenkins.plugins_file") for p in problems):
        try:
            new.additions()
        except ValueError as e:
            problems.append(str(e))
    return new


def load_topology(path: Path, *, strict: bool = True) -> Topology:
    """Load and validate a topology file. Relative paths resolve against its directory;
    `strict=False` skips the check that the folders and files it names exist."""
    path = path.resolve()
    if not path.is_file():
        raise TopologyError(
            f"topology file {path}",
            ["file not found"],
            hint="pass -f <file>, or create ./mockyard.yaml "
            "(`mockyard docs workflows/new-environment`)",
        )
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        raise TopologyError(f"topology file {path}", [f"not valid YAML: {e}"]) from None
    topo = parse_topology(data, f"topology file {path}", path.parent, strict=strict)
    topo._source = path
    return topo


def shape_hash(
    topology: Topology,
    profiles: Mapping[str, Profile],
    components: Mapping[str, list[str]] | None = None,
) -> str:
    """Hash of everything that can only change by recreating the environment: name, runtime,
    clusters (with resolved profile contents, subnets and components) and mounts. Wiring
    (`kubeconfigs`, `expose`, `target_setup`) and `images` are excluded, because `up` re-applies
    them to a running environment."""
    subnets = topology.subnets()
    runtime = topology.runtime.model_dump(mode="json")
    if topology.runtime.cgroup_driver == "systemd":  # only when set (older records)
        del runtime["cgroup_driver"]
    shape = {
        "name": topology.name,
        "runtime": runtime,
        "clusters": {
            k: {
                "roles": c.roles,
                "components": components[k] if components else c.components,
                "profile": profiles[k].model_dump(mode="json", by_alias=True),
                "pod_subnet": str(subnets[k].pod),
                "service_subnet": str(subnets[k].service),
            }
            for k, c in topology.clusters.items()
        },
        "mounts": topology.mounts.model_dump(mode="json"),
    }
    if topology.istio != IstioSpec():  # only when set (older records keep their hash)
        shape["istio"] = topology.istio.model_dump(mode="json")
    blob = json.dumps(shape, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()
