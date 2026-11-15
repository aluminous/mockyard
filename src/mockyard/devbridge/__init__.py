"""Dev bridge: run one application process on the laptop as if it ran in its pod.

Runtime-neutral core (no cluster code here):

* :mod:`mockyard.devbridge.wire` -- the versioned protocol between agent and server.
* :mod:`mockyard.devbridge.server` -- runs where the application's pod would run
  (``python -m mockyard.devbridge.server``).
* :mod:`mockyard.devbridge.agent` -- runs on the laptop (``python -m mockyard.devbridge.agent``).
* :mod:`mockyard.devbridge.preload` -- the standard-library-only ``socket`` patch loaded into the
  application through ``PYTHONPATH`` (directory :data:`PRELOAD_DIR`).
* :mod:`mockyard.devbridge.run` -- agent + application in one command
  (``python -m mockyard.devbridge.run``).

See ``docs/dev-bridge.md``.
"""

from __future__ import annotations

from pathlib import Path

#: Directory to put first on the application's ``PYTHONPATH``; it holds the ``sitecustomize``
#: shim that loads :mod:`mockyard.devbridge.preload` by file path, so the application's own
#: interpreter does not need Mockyard installed.
PRELOAD_DIR = Path(__file__).resolve().parent / "_site"
