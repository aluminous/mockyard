"""Live cluster tests: skipped unless MOCKYARD_LIVE=1. They create Kind clusters named my-m1a-*."""

from __future__ import annotations

import os

import pytest

LIVE = os.environ.get("MOCKYARD_LIVE") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if LIVE:
        return
    skip = pytest.mark.skip(reason="cluster test; set MOCKYARD_LIVE=1 to run")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)
