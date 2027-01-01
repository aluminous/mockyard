"""Which case checks which row of ``docs/FIDELITY.md``.

Nothing is written down twice: a row that cites a golden recording is checked by the case whose
folder holds that file. A row whose recordings no case replays, and a case no row cites, are
problems, unless ``elsewhere`` in ``cases/spinnaker.yaml`` says who checks that folder. A GHES row
names its cases: ``baseline: pulls, labels``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

import yaml

from . import openapi
from .ghes import GhesCase
from .replay import CASES, FIX, Case
from .targets import ROOT

LEDGER = ROOT / "docs" / "FIDELITY.md"


@dataclass
class Row:
    line: int
    behaviour: str
    evidence: str

    @property
    def golden(self) -> bool:
        return "golden:" in self.evidence


def rows(text: str, part: str = "## Spinnaker") -> Iterator[Row]:
    section = ""
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("## "):
            section = line
        elif section.startswith(part) and re.match(r"\| (?!Behaviour)", line):
            _, behaviour, evidence, *_ = re.split(r"(?<!\\)\|", line)
            yield Row(n, behaviour.strip(), evidence.strip())


def cited(evidence: str) -> set[str]:
    """The files and folders under ``fixtures/spinnaker/1.25.4/`` a row cites. Lists are
    written short in the ledger (``gate-api/08, 27``): a name is looked up next to the one
    before it, then further up (a plain word, which may be prose, only next to it)."""
    found: set[str] = set()
    base = FIX
    evidence = re.sub(r"source:.*?(?=golden:|$)", "", evidence).replace(
        "fixtures/spinnaker/1.25.4/", "")
    for word in re.split(r"[,;:\s`()]+(?![^{]*\})", evidence):
        for name in braces(word.split("#")[0].strip("./\"'")):
            if not re.match(r"[\w*-][\w.*/-]*$", name):
                continue
            for folder in [base, *base.parents]:
                if not folder.is_relative_to(FIX) or name.isalpha() and (
                        folder != base or base == FIX):
                    break
                hits = [*folder.glob(name)] or ([*folder.glob(f"{name}-*")] if re.match(
                    r".*\d\d$", name) else [*folder.glob(f"*{name}")] if name[0] == "-" else [])
                if hits:
                    found |= {str(h.relative_to(FIX)) for h in hits}
                    base = hits[0].parent
                    break
    return found


def braces(word: str) -> list[str]:
    m = re.search(r"\{([^}]*)\}", word)
    return [w for part in m[1].split(",") for w in braces(
        word[:m.start()] + part.strip() + word[m.end():])] if m else [word]


@dataclass
class Coverage:
    checked: dict[int, set[str]]
    """line of a row -> the cases that check it"""
    elsewhere: dict[int, str]
    problems: list[str]
    total: int


def coverage(cases: Mapping[str, Case], text: str | None = None) -> Coverage:
    elsewhere: dict[str, str] = yaml.safe_load(CASES.read_text())["elsewhere"]
    out = Coverage({}, {}, [], 0)
    for row in rows(text or LEDGER.read_text()):
        out.total += 1
        paths = cited(row.evidence)
        hits = {c for c in cases for p in paths if f"{p}/".startswith(f"{c}/")
                or f"{c}/".startswith(f"{p}/")}
        other = [why for prefix, why in elsewhere.items()
                 if any(f"{p}/".startswith(prefix) for p in paths)]
        if hits:
            out.checked[row.line] = hits
        elif other:
            out.elsewhere[row.line] = other[0]
        elif row.golden:
            out.problems.append(f"docs/FIDELITY.md:{row.line}: no case replays its recording: "
                                f"{row.behaviour[:90]}")
    known = set().union(*out.checked.values())
    out.problems += [f"{c}: no row of docs/FIDELITY.md cites this recording"
                     for c, case in cases.items()
                     if c not in known and "/_" not in c and not case.extra.get("skip")]
    return out


def ghes_coverage(cases: Mapping[str, GhesCase], text: str | None = None) -> Coverage:
    """The same for GHES, and that the cases use every operation and webhook it has."""
    text = text or LEDGER.read_text()
    out = Coverage({}, {}, [], 0)
    for row in [*rows(text, "## GHES"), *rows(text, "## Injected faults")]:
        out.total += 1
        if found := re.search(r"baseline: ([\w-]+(?:, [\w-]+)*)", row.evidence):
            names = {f"ghes/{n}" for n in found[1].split(", ")}
            out.checked[row.line] = names
            out.problems += [f"docs/FIDELITY.md:{row.line}: there is no case {n}"
                             for n in sorted(names - set(cases))]
    known = set().union(*out.checked.values())
    out.problems += [f"{c}: no row of docs/FIDELITY.md cites this case"
                     for c in cases if c not in known]
    steps = [s for c in cases.values() for s in c.baseline]
    used = {s.get("operation") for s in steps if s.get("status") != 501}
    has = {o["operation_id"] for s in steps if s["step"].endswith("/__ghes/operations")
           for o in s["body"]["operations"]}
    out.problems += [f"{o}: no case uses this operation" for o in sorted(has - used)]
    sent = {w["event"] for s in steps for w in s.get("webhooks", ())}
    out.problems += [f"{w}: no case receives this webhook"
                     for w in sorted(set(openapi.subset()["x-webhooks"]) - sent)]
    return out
