"""``config/spinnaker/``: accounts, Echo endpoints, timing, seeds, plugins.

Layout (every file optional; docs/spinnaker.md has the reference)::

    config/spinnaker/spinnaker.yaml     timing (with ``scale``), gate options
    config/spinnaker/accounts.yaml      Kubernetes accounts and artifact accounts
    config/spinnaker/echo.yaml          Echo REST endpoints, delivery order
    config/spinnaker/applications.yaml  seeded applications
    config/spinnaker/templates/*.json   seeded v2 pipeline templates
    config/spinnaker/pipelines/*.json   seeded pipeline configs (plain or templated)
    config/spinnaker/plugins/*.py       custom stage types and per-pipeline overrides
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard_emulators.spinnaker.timing import Timing

CONFIG_DIR = "spinnaker"


class ConfigError(ValueError):
    pass


def _yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return data


def _check_keys(where: str, data: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)} "
                          f"(allowed: {', '.join(sorted(allowed))})")


# --------------------------------------------------------------------------------- accounts


@dataclass
class KubeAccount:
    name: str
    kubeconfig: str | None = None
    context: str | None = None
    kinds: list[str] | None = None
    """When set, deploying a kind outside it fails like Clouddriver 7.3.3 does
    (failures/deploy-kind-not-allowed). Default: every kind allowed (deviation: real accounts
    default to their configured or discovered kinds)."""


@dataclass
class ArtifactAccount:
    name: str
    type: str
    """``http``, ``github`` or ``embedded`` (fetched); ``docker``, ``kubernetes``,
    ``gitrepo``, ``custom`` are listed by ``/artifacts/credentials`` only."""
    token: str | None = None
    use_content_api: bool = False
    username: str | None = None
    password: str | None = None


DEFAULT_ARTIFACT_ACCOUNTS = [
    ArtifactAccount("no-auth-http-account", "http"),
    ArtifactAccount("embedded-artifact", "embedded"),
]


def merge_artifact_accounts(artifacts: list[ArtifactAccount], path: Path,
                            raw_art: Any) -> list[ArtifactAccount]:
    """``artifacts: {<type>: [{name, token, useContentAPI, username, password}]}`` over
    ``artifacts`` (an account of the same name is replaced)."""
    if not isinstance(raw_art, dict):
        raise ConfigError(f"{path}: artifacts must be a mapping of type -> list")
    _check_keys(f"{path}: artifacts", raw_art, {"http", "github", "embedded", "docker",
                                                "kubernetes", "gitrepo", "custom"})
    for kind, entries in raw_art.items():
        for i, raw in enumerate(entries or []):
            where = f"{path}: artifacts.{kind}[{i}]"
            if not isinstance(raw, dict) or not raw.get("name"):
                raise ConfigError(f"{where}: needs a name")
            _check_keys(where, raw, {"name", "token", "useContentAPI", "username",
                                     "password"})
            acct = ArtifactAccount(str(raw["name"]), kind, raw.get("token"),
                                   bool(raw.get("useContentAPI", False)),
                                   raw.get("username"), raw.get("password"))
            artifacts = [a for a in artifacts if a.name != acct.name] + [acct]
    return artifacts


GHES_ARTIFACT_ACCOUNTS = ("ghes", "ghes-git")
"""Default artifact accounts when the environment has a GHES emulator (``config/ghes.yaml``):
``ghes`` (``github/file``, content API) and ``ghes-git`` (``git/repo``), both with the first
configured user token. A ``github/file`` or ``git/repo`` artifact names its URL itself; the
account only supplies credentials (any are accepted by the emulator)."""


def _hosts(path: Path, raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: hosts must map a host to a base URL or `ghes`")
    out = {}
    for host, target in raw.items():
        target = str(target)
        if target != "ghes" and not target.startswith(("http://", "https://")):
            raise ConfigError(f"{path}: hosts.{host}: {target!r} is neither `ghes` nor an "
                              "http(s) base URL")
        out[str(host).lower()] = target.rstrip("/")
    return out


def ghes_hosts(config_root: Path) -> dict[str, str]:
    """The GHES emulator's ``enterprise.hostname`` maps to it (``ghes``) by default."""
    path = config_root / "ghes.yaml"
    if not path.is_file():
        return {}
    try:
        enterprise = _yaml(path).get("enterprise") or {}
        hostname = enterprise.get("hostname") if isinstance(enterprise, dict) else None
    except (ConfigError, AttributeError):
        hostname = None
    return {str(hostname).lower(): "ghes"} if hostname else {}


def ghes_artifact_accounts(config_root: Path) -> list[ArtifactAccount]:
    path = config_root / "ghes.yaml"
    if not path.is_file():
        return []
    token = None
    try:
        data = _yaml(path)
        for user in data.get("users") or []:
            for t in (user.get("tokens") or []) if isinstance(user, dict) else []:
                token = str(t.get("value") if isinstance(t, dict) else t)
                break
            if token:
                break
    except (ConfigError, AttributeError):
        token = None
    return [ArtifactAccount(GHES_ARTIFACT_ACCOUNTS[0], "github", token, True),
            ArtifactAccount(GHES_ARTIFACT_ACCOUNTS[1], "gitrepo", token)]


@dataclass
class Accounts:
    kubernetes: list[KubeAccount] = field(default_factory=list)
    artifacts: list[ArtifactAccount] = field(default_factory=lambda: list(
        DEFAULT_ARTIFACT_ACCOUNTS))
    deployer: str | None = None
    """``kubectl`` or ``recording``; default kubectl when an account has a kubeconfig."""
    hosts: dict[str, str] = field(default_factory=dict)
    """``artifacts.yaml`` ``hosts``: an artifact URL's host (or ``host:port``) -> the base URL
    the emulator fetches it from, or ``ghes`` (this environment's GHES emulator)."""

    def kube(self, name: str) -> KubeAccount | None:
        return next((a for a in self.kubernetes if a.name == name), None)

    def artifact(self, name: str) -> ArtifactAccount | None:
        return next((a for a in self.artifacts if a.name == name), None)

    @property
    def names(self) -> list[str]:
        return [a.name for a in self.kubernetes]

    @classmethod
    def load(cls, path: Path) -> Accounts:
        data = _yaml(path)
        _check_keys(str(path), data, {"accounts", "artifacts", "deployer"})
        base = path.parent
        kube = []
        for i, raw in enumerate(data.get("accounts") or []):
            where = f"{path}: accounts[{i}]"
            if not isinstance(raw, dict) or not raw.get("name"):
                raise ConfigError(f"{where}: needs a name")
            _check_keys(where, raw, {"name", "kubeconfig", "context", "kinds"})
            kc = raw.get("kubeconfig")
            if kc is not None:
                kc_path = Path(str(kc)).expanduser()
                kc = str(kc_path if kc_path.is_absolute() else (base / kc_path))
            kinds = raw.get("kinds")
            kube.append(KubeAccount(str(raw["name"]), kc, raw.get("context"),
                                    [str(k) for k in kinds] if kinds is not None else None))
        artifacts = merge_artifact_accounts(list(DEFAULT_ARTIFACT_ACCOUNTS), path,
                                            data.get("artifacts") or {})
        deployer = data.get("deployer")
        if deployer not in (None, "kubectl", "recording"):
            raise ConfigError(f"{path}: deployer must be kubectl or recording")
        return cls(kube, artifacts, deployer)


# ------------------------------------------------------------------------------------- echo


@dataclass
class EchoEndpoint:
    url: str
    wrap: bool = False
    flatten: bool = False
    retry_count: int = 1
    """Attempts per event (``retryCount: 3`` -> exactly 3 attempts, echo/toggle-500)."""
    event_name: str = "spinnaker_events"
    field_name: str = "payload"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class EchoConfig:
    endpoints: list[EchoEndpoint] = field(default_factory=list)
    order: str = "emitted"
    """``emitted`` (deterministic) or ``shuffled`` (seeded, bounded reordering)."""
    seed: int = 0

    @classmethod
    def load(cls, path: Path) -> EchoConfig:
        data = _yaml(path)
        _check_keys(str(path), data, {"endpoints", "order", "seed"})
        eps = []
        for i, raw in enumerate(data.get("endpoints") or []):
            where = f"{path}: endpoints[{i}]"
            if not isinstance(raw, dict) or not raw.get("url"):
                raise ConfigError(f"{where}: needs a url")
            _check_keys(where, raw, {"url", "wrap", "flatten", "retryCount", "eventName",
                                     "fieldName", "headers"})
            eps.append(EchoEndpoint(
                url=str(raw["url"]), wrap=bool(raw.get("wrap", False)),
                flatten=bool(raw.get("flatten", False)),
                retry_count=max(1, int(raw.get("retryCount", 1))),
                event_name=str(raw.get("eventName", "spinnaker_events")),
                field_name=str(raw.get("fieldName", "payload")),
                headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
            ))
        order = str(data.get("order", "emitted"))
        if order not in ("emitted", "shuffled"):
            raise ConfigError(f"{path}: order must be emitted or shuffled")
        return cls(eps, order, int(data.get("seed", 0)))


# ------------------------------------------------------------------------------------ seeds


@dataclass
class Seeds:
    applications: list[dict[str, Any]] = field(default_factory=list)
    templates: list[dict[str, Any]] = field(default_factory=list)
    pipelines: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, root: Path) -> Seeds:
        apps_file = root / "applications.yaml"
        apps_data = _yaml(apps_file)
        _check_keys(str(apps_file), apps_data, {"applications"})
        apps = []
        for i, raw in enumerate(apps_data.get("applications") or []):
            if isinstance(raw, str):
                raw = {"name": raw}
            if not isinstance(raw, dict) or not raw.get("name"):
                raise ConfigError(f"{apps_file}: applications[{i}] needs a name")
            apps.append(dict(raw))
        templates = [_json(p) for p in sorted((root / "templates").glob("*.json"))]
        pipelines = [_json(p) for p in sorted((root / "pipelines").glob("*.json"))]
        for p, path in zip(pipelines, sorted((root / "pipelines").glob("*.json")), strict=True):
            if not p.get("application") or not p.get("name"):
                raise ConfigError(f"{path}: a pipeline needs application and name")
        for t, path in zip(templates, sorted((root / "templates").glob("*.json")), strict=True):
            if not t.get("id"):
                raise ConfigError(f"{path}: a template needs an id")
        return cls(apps, templates, pipelines)


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a JSON object")
    return data


# ----------------------------------------------------------------------------- everything


@dataclass
class SpinnakerConfig:
    timing: Timing = field(default_factory=Timing)
    accounts: Accounts = field(default_factory=Accounts)
    echo: EchoConfig = field(default_factory=EchoConfig)
    seeds: Seeds = field(default_factory=Seeds)
    plugin_dir: Path | None = None
    strict: bool = True
    """Refuse to trigger pipelines with unsupported stages/expressions (the compatibility
    report). ``false`` runs them anyway: unsupported expressions then fail at runtime with the
    evaluator's message, unsupported stage types fail their stage."""
    credentials_visible: bool = False
    """``GET /credentials`` answered ``[]`` in the recording (gate-api/02); set true to list the
    configured accounts instead (assumed shape)."""
    kustomize: str | None = None
    """The kustomize binary for ``bakeManifest`` (``bake.kustomize`` in spinnaker.yaml; else
    ``$MOCKYARD_KUSTOMIZE``, ``kustomize`` on PATH, then ``kubectl kustomize``). Rosco 1.25
    bundles kustomize v3.8.5; supply a matching binary here for byte-identical output."""
    git_cache: str | None = None
    """Where ``git/repo`` artifacts are cloned (``bake.git_cache``; default a temp dir)."""
    auth: Any = None
    """``auth.yaml`` (``spinnaker.auth.AuthConfig``); ``None``/absent: no auth."""

    @classmethod
    def load(cls, config_dir: Path | None) -> SpinnakerConfig:
        if config_dir is None:
            return cls()
        root = Path(config_dir) / CONFIG_DIR
        main = _yaml(root / "spinnaker.yaml")
        _check_keys(str(root / "spinnaker.yaml"), main, {"timing", "credentials_visible",
                                                           "strict", "bake"})
        bake = main.get("bake") or {}
        if not isinstance(bake, dict):
            raise ConfigError(f"{root / 'spinnaker.yaml'}: bake must be a mapping")
        _check_keys(f"{root / 'spinnaker.yaml'}: bake", bake, {"kustomize", "git_cache"})
        plugins = root / "plugins"
        accounts = Accounts.load(root / "accounts.yaml")
        # Artifact accounts: defaults, the GHES emulator's (config/ghes.yaml), accounts.yaml
        # (generated in a Mockyard environment), then artifacts.yaml (the consumer's own file,
        # never generated: its home in every mode).
        accounts.artifacts += [a for a in ghes_artifact_accounts(Path(config_dir))
                               if accounts.artifact(a.name) is None]
        extra = _yaml(root / "artifacts.yaml")
        _check_keys(str(root / "artifacts.yaml"), extra, {"artifacts", "hosts"})
        accounts.artifacts = merge_artifact_accounts(accounts.artifacts, root / "artifacts.yaml",
                                                     extra.get("artifacts") or {})
        accounts.hosts = {**ghes_hosts(Path(config_dir)),
                          **_hosts(root / "artifacts.yaml", extra.get("hosts"))}
        return cls(
            timing=Timing.from_mapping(main.get("timing")),
            accounts=accounts,
            echo=EchoConfig.load(root / "echo.yaml"),
            seeds=Seeds.load(root),
            plugin_dir=plugins if plugins.is_dir() else None,
            credentials_visible=bool(main.get("credentials_visible", False)),
            strict=bool(main.get("strict", True)),
            kustomize=str(bake["kustomize"]) if bake.get("kustomize") else None,
            git_cache=str(bake["git_cache"]) if bake.get("git_cache") else None,
            auth=_load_auth(root / "auth.yaml"),
        )


def _load_auth(path: Path) -> Any:
    from mockyard_emulators.spinnaker.auth import AuthConfig, AuthConfigError

    try:
        return AuthConfig.load(path)
    except AuthConfigError as exc:
        raise ConfigError(str(exc)) from exc
