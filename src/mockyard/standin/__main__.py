"""``python -m mockyard.standin [--config FILE] [--host H] [--port P] [-v]``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import uvicorn

from mockyard.serve.logs import setup_logging
from mockyard.standin.app import create_app
from mockyard.standin.config import ConfigError, load_config


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mockyard.standin",
                                     description="Mockyard stand-in release API")
    parser.add_argument("--config", help="YAML config (default: $STANDIN_CONFIG)")
    parser.add_argument("--host", help="override listen.host")
    parser.add_argument("--port", type=int, help="override listen.port")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    overrides: dict[str, dict[str, object]] = {"listen": {}}
    if args.host:
        overrides["listen"]["host"] = args.host
    if args.port is not None:
        overrides["listen"]["port"] = args.port
    try:
        cfg = load_config(args.config, overrides=overrides)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    setup_logging("standin", verbose=args.verbose)
    try:
        app = create_app(cfg)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=cfg.listen.host, port=cfg.listen.port, log_config=None,
                access_log=False, timeout_graceful_shutdown=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
