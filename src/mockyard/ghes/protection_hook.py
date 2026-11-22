"""Branch protection for one ref update: the ``update`` hook of ``git receive-pack`` and the
same decision for REST ref writes.

Standard library only: the emulator copies this file into its hooks directory and the shared
``update`` hook runs it as ``<python> -I -S protection.py <ref> <old> <new>`` when the request
carries ``MOCKYARD_GHES_PROTECTION_FILE`` (a JSON file the bridge writes per push with the rules
of every protected branch the pusher does not bypass; see :mod:`mockyard.ghes.protection`).
Exit 1 rejects that ref only (``! [remote rejected] main -> main (hook declined)``); the other
refs of the push go through. What the hook prints on stderr reaches the client as ``remote:``
lines.

A rule (one per ``refs/heads/<branch>``) holds the refusal texts already worded by the
emulator: ``lock``, ``restrict``, ``pr`` (a reason, or null), ``delete``/``force``/``linear``
(the text used when that happens and is not allowed), ``allow_deletions``,
``allow_force_pushes``, ``linear_history`` and ``checks`` (null: no required checks; else
``{"missing": <text for a commit without results>, "shas": {<sha>: <text or null>}}``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

ZERO = "0" * 40
PROTECTION_FILE_ENV = "MOCKYARD_GHES_PROTECTION_FILE"
GIT_ENV = "MOCKYARD_GHES_GIT"
PREFIX = "GH006: Protected branch update failed for {ref}."


def decide(rule: dict[str, Any], old: str, new: str, *, forced: Callable[[], bool],
           merges: Callable[[], bool]) -> str | None:
    """The refusal text for ``old -> new`` under ``rule``, or ``None`` (allowed). ``forced``
    and ``merges`` are asked only when needed (not a fast-forward; new merge commits)."""
    for key in ("lock", "restrict"):
        if rule.get(key):
            return str(rule[key])
    if new == ZERO:
        return None if rule.get("allow_deletions") else str(rule["delete"])
    if old != ZERO and not rule.get("allow_force_pushes") and forced():
        return str(rule["force"])
    if rule.get("pr"):
        return str(rule["pr"])
    checks = rule.get("checks")
    if checks is not None:
        text = checks["shas"].get(new, checks["missing"])
        if text:
            return str(text)
    if rule.get("linear_history") and merges():
        return str(rule["linear"])
    return None


def main(argv: list[str]) -> int:
    ref, old, new = argv[1:4]
    with open(os.environ[PROTECTION_FILE_ENV], encoding="utf-8") as fh:
        rules = json.load(fh)
    rule = rules.get(ref)
    if rule is None:
        return 0
    git = os.environ.get(GIT_ENV) or "git"

    def run(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([git, *args], capture_output=True, check=False)

    def forced() -> bool:
        return run("merge-base", "--is-ancestor", old, new).returncode != 0

    def merges() -> bool:
        span = [new, "--not", "--all"] if old == ZERO else [f"{old}..{new}"]
        return bool(run("rev-list", "--merges", "--max-count=1", *span).stdout.strip())

    text = decide(rule, old, new, forced=forced, merges=merges)
    if text is None:
        return 0
    sys.stderr.write(f"error: {PREFIX.format(ref=ref)}\nerror: {text}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
