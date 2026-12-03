"""Stand-in configuration: a small YAML file plus ``STANDIN_*`` environment overrides.

``STANDIN_CONFIG`` names the YAML file (optional). Any other ``STANDIN_<SECTION>__<KEY>``
variable overrides one value; ``__`` separates levels and the value is parsed as YAML
(``STANDIN_GITHUB__APP_ID=301``, ``STANDIN_GITHUB__RELEASE_ON_PUSH=true``,
``STANDIN_KUBE__TARGETS='[{account: target-a, context: target-a}]'``). See docs/standin.md.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

ENV_PREFIX = "STANDIN_"
ENV_CONFIG = "STANDIN_CONFIG"


class ConfigError(ValueError):
    """The configuration is unusable; the message names the key."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListenConfig(_Model):
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=0, le=65535)


class GithubConfig(_Model):
    api_url: str = "http://ghes/api/v3"
    """REST base, as the stand-in reaches GHES (``.../api/v3``)."""
    web_url: str = "http://ghes"
    """Web/clone/raw base, as Spinnaker reaches GHES (manifest URLs are built from it)."""
    app_id: int = 1
    private_key_path: str | None = None
    """PEM RSA key: JWTs are signed RS256 in pure Python. Without it they are unsigned."""
    webhook_secret: str | None = None
    """``X-Hub-Signature-256`` is required and checked when set."""
    release_on_push: bool = False
    """Also start a release on a push to the default branch (not only on a merged PR)."""
    comment_on_finish: bool = True
    check_run: bool = True
    """Report each release as a check run on its commit (the App needs ``checks: write``)."""
    check_name: str = "mockyard-release"
    user_agent: str = "mockyard-standin"


class GateConfig(_Model):
    url: str = "http://spin-gate:8084"
    application: str = "release-app"
    application_email: str = "standin@mockyard.invalid"
    template_id: str = "standin-release"
    template_path: str = "template.json"
    """v2 pipeline template (JSON or YAML); relative paths are relative to the config file."""
    pipeline_name: str | None = None
    """Pipeline config name; default ``deploy-<repo>``."""
    user: str = "mockyard-standin"
    visibility_timeout: float = 60.0
    """How long to wait for a saved pipeline (or a created application) to become readable."""
    poll_interval: float = 0.5
    """Interval for the visibility, task and (optional) execution polls."""
    poll_execution: bool = False
    """Also poll ``GET /pipelines/{id}`` while deploying (Echo events stay the primary source)."""


class TargetConfig(_Model):
    account: str
    """Spinnaker account name (template variable ``accountA``/``accountB`` by position)."""
    context: str | None = None
    """Kubeconfig context name; default: the account name."""
    cluster: str | None = None
    """Name the target uses in Rollouts notifications (``/rollouts/{cluster}``); default: the
    context name."""
    namespace: str | None = None
    """Namespace the Rollouts are read from in this target; default ``kube.namespace``."""

    @property
    def context_name(self) -> str:
        return self.context or self.account

    @property
    def cluster_name(self) -> str:
        return self.cluster or self.context_name


def _default_targets() -> list[TargetConfig]:
    return [TargetConfig(account="target-a"), TargetConfig(account="target-b")]


class KubeConfig(_Model):
    kubeconfig: str = "/etc/standin/kube/config"
    namespace: str = "app"
    rollouts: list[str] = Field(default_factory=list)
    """Rollout names to check; empty: every Rollout in the namespace (at least one must exist)."""
    targets: list[TargetConfig] = Field(default_factory=_default_targets)

    @model_validator(mode="after")
    def _unique(self) -> KubeConfig:
        if not self.targets:
            raise ValueError("kube.targets: at least one target is required")
        for attr in ("account", "cluster_name"):
            names = [getattr(t, attr) for t in self.targets]
            if len(set(names)) != len(names):
                raise ValueError(f"kube.targets: duplicate {attr} in {names}")
        return self


class HttpConfig(_Model):
    timeout: float = 10.0
    retries: int = Field(2, ge=0)
    """Extra attempts after the first, for connection errors and retryable statuses."""
    backoff: float = 0.2
    """First retry delay; doubles each attempt."""


class WebhookStageConfig(_Model):
    fail: bool = False
    """Failure injection: answer the pipeline's webhook stage with ``status``."""
    status: int = Field(500, ge=100, le=599)


class StandinConfig(_Model):
    listen: ListenConfig = Field(default_factory=ListenConfig)
    public_url: str = "http://standin:8080"
    """Base URL as Spinnaker reaches the stand-in (the webhook stage callback)."""
    public_url_targets: str | None = None
    """Base URL as the target clusters reach it (Rollouts notifications); informational."""
    github: GithubConfig = Field(default_factory=GithubConfig)
    gate: GateConfig = Field(default_factory=GateConfig)
    kube: KubeConfig = Field(default_factory=KubeConfig)
    manifest_path: str = "manifests/rollout.yaml"
    http: HttpConfig = Field(default_factory=HttpConfig)
    reconcile_interval: float = 2.0
    release_timeout: float = 1800.0
    """A release not finished after this many seconds fails with what it was waiting for."""
    webhook_stage: WebhookStageConfig = Field(default_factory=WebhookStageConfig)
    notify_url: str | None = None
    """POST every finished release (`{release, repo, sha, state, reason}`) here: an outside
    system the backend reports to (the reference HTTPS variant: a project mock over HTTPS)."""
    base_dir: str | None = Field(None, exclude=True)
    """Directory relative paths are resolved against (the config file's folder)."""

    def resolve(self, path: str) -> Path:
        p = Path(path)
        if not p.is_absolute() and self.base_dir:
            p = Path(self.base_dir) / p
        return p


def _set_path(tree: dict[str, Any], keys: list[str], value: Any) -> None:
    node = tree
    for key in keys[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[keys[-1]] = value


def env_overrides(environ: Mapping[str, str]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    for name, raw in sorted(environ.items()):
        if not name.startswith(ENV_PREFIX) or name == ENV_CONFIG:
            continue
        keys = [k.lower() for k in name[len(ENV_PREFIX) :].split("__") if k]
        if not keys:
            continue
        try:
            value = yaml.safe_load(raw) if raw != "" else None
        except yaml.YAMLError:
            value = raw
        _set_path(tree, keys, value)
    return tree


def _merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _format(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "<root>"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def load_config(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> StandinConfig:
    """File (``path`` or ``$STANDIN_CONFIG``), then environment, then ``overrides``."""
    env = os.environ if environ is None else environ
    path = path or env.get(ENV_CONFIG) or None
    data: dict[str, Any] = {}
    base_dir: str | None = None
    if path:
        p = Path(path)
        try:
            loaded = yaml.safe_load(p.read_text()) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read config {p}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"config {p}: top level must be a mapping")
        data = loaded
        base_dir = str(p.resolve().parent)
    data = _merge(data, env_overrides(env))
    if overrides:
        data = _merge(data, overrides)
    try:
        cfg = StandinConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format(exc)) from exc
    if cfg.base_dir is None:
        cfg.base_dir = base_dir
    return cfg
