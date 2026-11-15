from __future__ import annotations

from pathlib import Path

import pytest
from fakes import FakeRunner


@pytest.fixture
def fake_runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def write_topology(tmp_path: Path):
    def write(text: str, name: str = "mockyard.yaml") -> Path:
        p = tmp_path / name
        p.write_text(text)
        return p

    return write
