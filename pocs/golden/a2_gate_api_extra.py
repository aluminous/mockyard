"""Scenario A, supplement: saving a pipeline whose name already exists, without and with its id.

Added after the first gate-api capture; writes gate-api/70-*.json and 71-*.json (the same
calls now sit at the end of a_gate_api.py, so a fresh full run numbers them identically).
Run: uv run python pocs/golden/a2_gate_api_extra.py
"""

from __future__ import annotations

import common
from common import APP, instance
from lib import session


def main() -> None:
    with session("gate-api") as cap:
        cap.counter = 69
        cfg = cap.pipeline_config(APP, "ref-api")
        commit = cfg["variables"]["manifestRef"]
        cap.save_pipeline(instance("ref-api", commit), name="save-existing-name-without-id")
        cap.save_pipeline({**instance("ref-api", commit), "id": cfg["id"]}, name="save-existing-name-with-id")
        cap._finished = True  # keep the original _exchanges.json index
        common.ensure_app(cap)


if __name__ == "__main__":
    main()
