"""The stand-in with a breakpoint-like stall in its Spinnaker webhook-stage handler:

    python tests/live/standin_stall.py <seconds> [stand-in arguments ...]

The first webhook-stage call blocks the whole process for <seconds> (`time.sleep` in the event
loop's thread, as a debugger stopped at a breakpoint does), then the handler goes on as usual.
Used by tests/live/test_live_dev_bridge.py; the stand-in itself is unchanged.
"""

from __future__ import annotations

import sys
import time
from typing import Any

from mockyard.standin import service
from mockyard.standin.__main__ import main


def install(seconds: float) -> None:
    original = service.Standin.webhook_stage
    state = {"stalled": False}

    async def stalled(self: Any, headers: Any, body: bytes) -> Any:
        if not state["stalled"]:
            state["stalled"] = True
            print(f"[stall] webhook-stage handler stopped for {seconds:g}s at "
                  f"{time.time():.3f}", flush=True)
            time.sleep(seconds)
            print(f"[stall] resumed at {time.time():.3f}", flush=True)
        return await original(self, headers, body)

    service.Standin.webhook_stage = stalled  # type: ignore[method-assign]


if __name__ == "__main__":
    install(float(sys.argv[1]))
    sys.exit(main(sys.argv[2:]))
