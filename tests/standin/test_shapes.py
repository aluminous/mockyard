"""The recorded shapes the fake Gate replays are still what the golden capture says."""

from __future__ import annotations

import json

import pytest

from . import make_shapes
from .fakes import SHAPES


@pytest.mark.skipif(not (make_shapes.CAPTURE / "gate-api").is_dir(),
                    reason="golden capture not present")
def test_shapes_match_capture() -> None:
    for name, rel in make_shapes.RESPONSES.items():
        if not (make_shapes.CAPTURE / rel).exists():
            pytest.skip(f"capture file {rel} not present (capture in progress?)")
        assert SHAPES["responses"][name] == json.loads(json.dumps(make_shapes.exchange(rel))), \
            f"{rel} changed: rerun tests/standin/make_shapes.py"
