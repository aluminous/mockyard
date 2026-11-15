"""Machine-independent paths in committed result files.

`runs.jsonl`, `summary.md`, `benchmark.json` and `benchmark.md` are committed, so what they
hold must not name the machine that wrote them. `portable()` rewrites absolute path prefixes:
a path under the repository becomes repo-relative (`evals/results/...`, `skills/mockyard`),
one under the temp directory becomes `$TMPDIR/...`, any other one under the home directory
`~/...`. Values used during a pass stay absolute; only the written text is rewritten.

The replacements contain no quote or backslash, so the rewrite is safe on JSON text, and its
output holds none of the prefixes, so it is idempotent.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

from .cases import REPO_ROOT

# A prefix counts only as a whole path: not preceded by a path character (a JSON escape such
# as `\n` right before it is fine), and followed by `/` or something that cannot continue a
# file name.
_BEFORE = r"(?:(?<![\w./~$-])|(?<=\\[nrtbf]))"
_AFTER = r"(?=/|$|[^\w.-])"


def _spellings(path: Path | str) -> set[str]:
    """`path` as written, resolved, and with or without macOS's `/private` prefix."""
    out: set[str] = set()
    for p in {str(path), os.path.realpath(path)}:
        p = p.rstrip("/")
        if not p:
            continue
        out.add(p)
        if p.startswith("/private/"):
            out.add(p[len("/private"):])
        elif p.startswith(("/var/", "/tmp/")) or p in ("/var", "/tmp"):
            out.add("/private" + p)
    return out


def portable(text: str, *, repo: Path, home: Path, tmp: Iterable[Path]) -> str:
    rules: list[tuple[str, str]] = []  # (prefix, replacement for the prefix itself)
    rules += [(p, "") for p in _spellings(repo)]
    rules += [(p, "$TMPDIR") for t in tmp for p in _spellings(t)]
    rules += [(p, "~") for p in _spellings(home)]
    by_prefix: dict[str, str] = {}
    for prefix, repl in rules:  # the first rule (repo, then temp, then home) wins a tie
        by_prefix.setdefault(prefix, repl)
    ordered = sorted(by_prefix, key=len, reverse=True)
    if not ordered:
        return text
    pattern = re.compile(
        _BEFORE + "(" + "|".join(re.escape(p) for p in ordered) + ")" + _AFTER + "(/?)"
    )

    def sub(m: re.Match[str]) -> str:
        repl, slash = by_prefix[m.group(1)], m.group(2)
        if repl == "":  # repo-relative: drop the prefix and its slash; the root itself is "."
            return "" if slash else "."
        return repl + slash

    return pattern.sub(sub, text)


def temp_dirs() -> list[Path]:
    dirs = [Path(tempfile.gettempdir())]
    if os.environ.get("TMPDIR"):
        dirs.append(Path(os.environ["TMPDIR"]))
    return dirs


def portable_here(text: str) -> str:
    """`portable()` for this machine: this repository, `Path.home()` and the temp directory."""
    return portable(text, repo=REPO_ROOT, home=Path.home(), tmp=temp_dirs())


def write_portable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(portable_here(text))


def make_file_portable(path: Path) -> None:
    if path.exists():
        text = path.read_text()
        new = portable_here(text)
        if new != text:
            path.write_text(new)
