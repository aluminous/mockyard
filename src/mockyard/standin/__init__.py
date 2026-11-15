"""Stand-in release API: a minimal service following the owner's release backend's
integration paths (GHES App webhooks and REST, Spinnaker Gate templates and triggers, the
webhook stage, Echo events, Argo Rollouts notifications and direct Rollout reads in the
target clusters). Mockyard's own end-to-end tests run against it. See docs/standin.md.

Run: ``python -m mockyard.standin --config standin.yaml``.
"""

from mockyard.standin.app import create_app
from mockyard.standin.config import ConfigError, StandinConfig, load_config
from mockyard.standin.service import Clock, JenkinsHook, Standin

__all__ = ["Clock", "ConfigError", "JenkinsHook", "Standin", "StandinConfig", "create_app",
           "load_config"]
