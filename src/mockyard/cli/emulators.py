"""``mockyard ghes`` and ``mockyard spinnaker``: the emulators' own commands, except that
``serve`` runs what ``mockyard serve all`` runs (HTTPS, the proxy port, control)."""

from __future__ import annotations

import argparse
from typing import Any

from mockyard_emulators.ghes import cli as ghes
from mockyard_emulators.spinnaker import cli as spinnaker


def _serve(name: str, args: argparse.Namespace, announce: Any, **options: Any) -> int:
    from mockyard.serve.cli import serve_standalone

    def ready(endpoints: dict[str, Any], components: dict[str, Any]) -> None:
        announce(f"{endpoints['control']} and {endpoints['https'][name]} (CA {endpoints['ca']})",
                 components[name])

    return serve_standalone(name, args, ready=ready, options=options)


def serve_ghes(args: argparse.Namespace) -> int:
    return _serve("ghes", args, ghes.announce)


def serve_spinnaker(args: argparse.Namespace) -> int:
    return _serve("spinnaker", args, spinnaker.announce, spinnaker_scale=args.scale)


def register(subparsers: Any) -> None:
    ghes.register(subparsers, serve_ghes)
    spinnaker.register(subparsers, serve_spinnaker)
