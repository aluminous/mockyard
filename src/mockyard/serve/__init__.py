"""Process entrypoints: ``mockyard serve control|ghes|mocks|all``. See ``docs/serve.md``."""

from __future__ import annotations

from mockyard.serve.components import (
    COMPONENTS,
    Component,
    ComponentContext,
    ComponentSpec,
)

__all__ = ["COMPONENTS", "Component", "ComponentContext", "ComponentSpec"]
