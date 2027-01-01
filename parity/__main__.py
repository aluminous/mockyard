"""``python -m parity run``, ``report`` and ``record`` (``docs/parity.md``)."""

from __future__ import annotations

import argparse
import fnmatch
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from .ghes import GhesEmulator, load_ghes_cases
from .ledger import coverage, ghes_coverage
from .replay import load_cases
from .run import Result, config, run, unused_waivers
from .targets import ROOT, Emulator, Real


def show(result: Result) -> None:
    state = "skip" if result.skipped else "FAIL" if result.diffs else "ok"
    print(f"{state:4} {result.case}  {result.skipped or f'{result.seconds:.1f} s'}", flush=True)
    for diff in result.diffs[:20]:
        print(f"       {diff}")
    if len(result.diffs) > 20:
        print(f"       ... and {len(result.diffs) - 20} more")


def counts(results: list[Result]) -> str:
    """Per kind of comparison: how many, values matched, paths waived."""
    checks = [c for r in results for c in r.checks]
    lines = []
    for group in sorted({c.group for c in checks}):
        of = [c for c in checks if c.group == group]
        lines.append(f"{group:22} {len(of):5} comparisons  {sum(c.matched for c in of)}/"
                     f"{sum(c.leaves for c in of)} matched  {sum(len(c.waived) for c in of)} "
                     "waived")
    states = Counter("skipped" if r.skipped else "failed" if r.diffs else "passed"
                     for r in results)
    return "\n".join([*lines, ", ".join(f"{n} {s}" for s, n in sorted(states.items()))])


def matching(cases: Mapping[str, Any], patterns: list[str]) -> list[Any]:
    return [c for name, c in cases.items() if any(fnmatch.fnmatch(name, p) for p in patterns)]


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m parity")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run", help="replay cases and compare")
    p.add_argument("cases", nargs="*", default=["*"], help="names or patterns (default: all)")
    p.add_argument("-j", "--jobs", type=int, default=4)
    p.add_argument("--target", choices=["emulator", "real"], default="emulator",
                   help="real: the containers of pocs/golden/docker_stack.py")
    p.add_argument("--src", type=Path, default=ROOT / "src",
                   help="run the emulator of another checkout (its src/ folder)")
    p = sub.add_parser("record", help="write the baselines of GHES cases from this emulator")
    p.add_argument("cases", nargs="*", default=["*"])
    sub.add_parser("report", help="which case checks which row of docs/FIDELITY.md")
    args = parser.parse_args()
    if args.command == "record":
        chosen = [replace(c, record=True) for c in matching(load_ghes_cases(), args.cases)]
        done = run(chosen, [GhesEmulator() for _ in range(min(4, len(chosen)))], show)
        return 1 if any(r.diffs for r in done) else 0
    cases = load_cases(getattr(args, "target", "emulator"))
    if args.command == "report":
        ghes = load_ghes_cases()
        covers = {"Spinnaker": coverage(cases), "GHES and faults": ghes_coverage(ghes)}
        skipped = {n for n, c in {**cases, **ghes}.items() if c.extra.get("skip")}
        for cover in covers.values():
            for line, names in cover.checked.items():
                idle = names <= skipped
                print(f"docs/FIDELITY.md:{line}: {'NOT REPLAYED: ' if idle else ''}"
                      f"{', '.join(sorted(names)[:4])}{' ...' if len(names) > 4 else ''}")
            for line, why in cover.elsewhere.items():
                print(f"docs/FIDELITY.md:{line}: {why}")
        for part, cover in covers.items():
            print(f"{part}: {cover.total} rows: {len(cover.checked)} checked by cases, "
                  f"{len(cover.elsewhere)} elsewhere, "
                  f"{cover.total - len(cover.checked) - len(cover.elsewhere)} cite no recording")
        problems = [p for cover in covers.values() for p in cover.problems]
        print("\n".join(problems))
        return 1 if problems else 0
    chosen = matching(cases, args.cases)
    ghes = [] if args.target == "real" else matching(load_ghes_cases(), args.cases)
    if not chosen and not ghes:
        parser.error(f"no case matches {' '.join(args.cases)}")
    src = args.src.resolve()
    results = run(chosen, [Real()] if args.target == "real" else [
        Emulator(config(), src) for _ in range(min(args.jobs, len(chosen)))], show)
    results += run(ghes, [GhesEmulator(src) for _ in range(min(args.jobs, len(ghes)))], show)
    print(counts(results))
    unused = unused_waivers(chosen, results) if (
        args.target == "emulator" and len(chosen) == len(cases)) else []
    print("\n".join(unused))
    return 1 if unused or any(r.diffs for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
