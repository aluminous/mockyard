"""Regenerate skills/mockyard/references/ from docs/ (never edit those files by hand).

    uv run python scripts/sync_skill_docs.py          # write
    uv run python scripts/sync_skill_docs.py --check  # exit 1 if out of date

tests/docs/test_skill.py runs the check.
"""

from __future__ import annotations

import sys
from pathlib import Path

from mockyard.docs.pages import Docs
from mockyard.docs.skill import REFERENCES, skill_files, write_tree

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "mockyard"


def expected() -> dict[str, bytes]:
    files = skill_files(Docs(ROOT / "docs"), SKILL_DIR / "SKILL.md")
    return {k: v for k, v in files.items() if k.startswith(REFERENCES + "/")}


def stale() -> list[str]:
    want = expected()
    have = {p.relative_to(SKILL_DIR).as_posix(): p.read_bytes()
            for p in (SKILL_DIR / REFERENCES).rglob("*") if p.is_file()}
    return sorted(k for k in want.keys() | have.keys() if want.get(k) != have.get(k))


def main(argv: list[str]) -> int:
    if "--check" in argv:
        out = stale()
        for rel in out:
            print(f"out of date: skills/mockyard/{rel}")
        if out:
            print("run: uv run python scripts/sync_skill_docs.py")
        return 1 if out else 0
    files = {"SKILL.md": (SKILL_DIR / "SKILL.md").read_bytes(), **expected()}
    result = write_tree(SKILL_DIR, files, manifest=False)
    print(f"skills/mockyard: {len(result.added)} added, {len(result.updated)} updated, "
          f"{len(result.removed)} removed, {len(result.unchanged)} unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
