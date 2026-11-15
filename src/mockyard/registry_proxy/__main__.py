"""`python -m mockyard.registry_proxy <config.json>` (what the proxy container runs)."""

from __future__ import annotations

import sys
from pathlib import Path

from mockyard.registry_proxy.server import serve


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m mockyard.registry_proxy <config.json>", file=sys.stderr)
        return 2
    serve(Path(args[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
