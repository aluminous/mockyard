"""`mockyard` with the environment renamed (live tests name their environments, the CLI cannot):

    python tests/live/named_cli.py <env-name> <mockyard arguments ...>
"""

from __future__ import annotations

import sys
from typing import Any

from mockyard.cli import app


def main() -> int:
    name, argv = sys.argv[1], sys.argv[2:]
    original = app.Environment.load.__func__  # type: ignore[attr-defined]

    def load(cls: Any, path: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("name", name)
        return original(cls, path, **kwargs)

    app.Environment.load = classmethod(load)  # type: ignore[method-assign,assignment]
    return app.main(argv)


if __name__ == "__main__":
    sys.exit(main())
