"""``python -m mockyard_emulators ghes|spinnaker <command>`` (also ``mockyard-emulators``)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from mockyard_emulators.ghes import cli as ghes
from mockyard_emulators.spinnaker import cli as spinnaker


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mockyard-emulators")
    commands = parser.add_subparsers(required=True, metavar="emulator")
    ghes.register(commands)
    spinnaker.register(commands)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
