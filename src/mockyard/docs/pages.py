"""The documentation pages behind `mockyard docs`: where they are, which are topics, lookup,
search and the link rewriting for printed pages.

Pages are the Markdown files of the repository's `docs/` folder. A wheel carries them as
`mockyard/_docs/` (hatchling `force-include`, pyproject.toml); a source checkout or an
editable install reads the repository's `docs/` directly, so there is one copy to edit.

Topics are `docs/*.md` and `docs/workflows/*.md`, except pages whose first line is
`<!-- mockyard-docs: internal -->` (about building Mockyard itself: the plan, assumptions).
Other folders (`poc-findings/`) are not topics. A topic's name is its path below `docs/`
without `.md` (`topology`, `workflows/start-here`); lookup ignores case.
"""

from __future__ import annotations

import difflib
import posixpath
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import mockyard
from mockyard.core.errors import MockyardError

INTERNAL_MARK = "<!-- mockyard-docs: internal -->"
WORKFLOW_DIR = "workflows"
WORKFLOW_ORDER = (
    "start-here",
    "new-environment",
    "edit-topology",
    "add-a-mock",
    "troubleshoot",
)
"""Workflow topics in reading order; any other workflow page follows alphabetically."""

_PACKAGED = "_docs"
_LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


INTRO_MAX_BYTES = 1600
"""A table of contents prints an introduction up to this size whole, a longer one only its
first paragraph."""

LARGE_PAGE_BYTES = 24 * 1024
"""A reference page above this size prints as a table of contents unless `--full`: below
the ~30 KB at which coding-agent harnesses move a command's output into a file, above every
workflow page (workflow pages always print whole)."""

ALIASES = {
    # words agents tried (evals/results/2026-11-14-smoke) and close relatives -> topic
    "record": "workflows/add-a-mock#a-record-through-the-proxy",
    "recording": "workflows/add-a-mock#a-record-through-the-proxy",
    "capture": "workflows/add-a-mock#a-record-through-the-proxy",
    "proxy": "workflows/add-a-mock#a-record-through-the-proxy",
    "mock": "workflows/add-a-mock",
    "new-mock": "workflows/add-a-mock",
    "mocking": "workflows/add-a-mock",
    "stub": "workflows/add-a-mock",
    "stubs": "workflows/add-a-mock",
    "scan": "workflows/add-a-mock#c-from-call-sites-and-the-services-source",
    "openapi": "workflows/add-a-mock#b-from-an-api-description",
    "spec": "workflows/add-a-mock#b-from-an-api-description",
    "new-topology": "workflows/new-environment",
    "environment": "workflows/new-environment",
    "init": "workflows/new-environment",
    "setup": "workflows/new-environment",
    "edit": "workflows/edit-topology",
    "topology-check": "topology#checking-a-topology",
    "check-topology": "topology#checking-a-topology",
    "troubleshooting": "workflows/troubleshoot",
    "debug": "workflows/troubleshoot",
    "doctor": "workflows/troubleshoot",
    "start": "workflows/start-here",
    "index": "workflows/start-here",
    "help": "workflows/start-here",
    "workflows": "workflows/start-here",
    "workflow": "workflows/start-here",
    "dev": "workflows/run-on-laptop",
    "laptop": "workflows/run-on-laptop",
    "ide": "workflows/run-on-laptop",
    "mirrord": "workflows/run-on-laptop",
    "telepresence": "workflows/run-on-laptop",
    "run-locally": "workflows/run-on-laptop",
    "test": "testing",
    "tests": "testing",
    "pytest": "testing",
    "yard": "testing",
}
"""Names that are not topics but clearly mean one: `mockyard docs <alias>` prints the target
with a note naming the real topic."""


SECTION_ALIASES = {
    # anchors agents guessed (evals/results/2026-11-14-hard-after-fixes) -> the real anchor
    "topology": {
        "images": "images-and-the-registry-proxy",
        "registry-proxy": "the-registry-proxy",
        "example-topology": "example",
    },
    "workflows/add-a-mock": {
        "writes": "writes-when-recording",
        "capture": "a-record-through-the-proxy",
        "record": "a-record-through-the-proxy",
    },
}
"""Per page, section names that are not anchors but clearly mean one: `mockyard docs
topology#images` prints `#images-and-the-registry-proxy`."""


class DocsError(MockyardError):
    pass


def docs_root() -> Path:
    """`mockyard/_docs` in an installed wheel, else the source checkout's `docs/`."""
    pkg = Path(mockyard.__file__).resolve().parent
    packaged = pkg / _PACKAGED
    if packaged.is_dir():
        return packaged
    repo_docs = pkg.parent.parent / "docs"  # src/mockyard -> repository root
    if (repo_docs / WORKFLOW_DIR).is_dir():
        return repo_docs
    raise DocsError(
        f"no documentation found: neither {packaged} nor {repo_docs} exists "
        "(a broken installation?)"
    )


def slug(heading: str) -> str:
    """GitHub-style anchor of a heading: lowercase, punctuation dropped, spaces to `-`."""
    text = re.sub(r"[`*_]|\[|\]\([^)]*\)", "", heading.strip().lower())
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


@dataclass(frozen=True)
class Section:
    level: int
    title: str
    anchor: str
    start: int
    """1-based line of the heading."""
    end: int
    """1-based last line (inclusive)."""


@dataclass
class Page:
    name: str
    path: Path
    root: Path

    @cached_property
    def text(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @cached_property
    def lines(self) -> list[str]:
        return self.text.splitlines()

    @property
    def kind(self) -> str:
        return "workflow" if self.name.startswith(WORKFLOW_DIR + "/") else "reference"

    @cached_property
    def sections(self) -> list[Section]:
        """Headings outside code fences, each with its extent (up to the next heading of the
        same or a higher level)."""
        heads: list[tuple[int, int, str]] = []
        fenced = False
        for i, line in enumerate(self.lines, 1):
            if _FENCE.match(line):
                fenced = not fenced
                continue
            m = None if fenced else _HEADING.match(line)
            if m:
                heads.append((i, len(m.group(1)), m.group(2)))
        out = []
        seen: dict[str, int] = {}
        for n, (line, level, title) in enumerate(heads):
            end = len(self.lines)
            for later_line, later_level, _ in heads[n + 1:]:
                if later_level <= level:
                    end = later_line - 1
                    break
            base = slug(title)
            count = seen.get(base, 0)
            seen[base] = count + 1
            anchor = base if count == 0 else f"{base}-{count}"
            out.append(Section(level, title, anchor, line, end))
        return out

    @property
    def title(self) -> str:
        first = next((s for s in self.sections if s.level == 1), None)
        return first.title if first else self.name

    @property
    def summary(self) -> str:
        """The first sentence of the first paragraph after the title."""
        lines = self.lines
        start = next((s.start for s in self.sections if s.level == 1), 0)
        para: list[str] = []
        for line in lines[start:]:
            stripped = line.strip()
            if not stripped:
                if para:
                    break
                continue
            if stripped.startswith(("#", "```", "|", "<!--")):
                if para:
                    break
                continue
            para.append(stripped)
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", " ".join(para)).replace("**", "")
        sentence = text
        for m in re.finditer(r"[.:](\s|$)", text):
            if text[:m.start()].count("`") % 2 == 0:  # not inside a code span
                sentence = text[:m.start() + 1]
                break
        sentence = sentence.rstrip(":").strip()
        return sentence if len(sentence) <= 140 else sentence[:137].rstrip() + "..."

    @property
    def intro(self) -> Section:
        """The title and the text before the first subsection (the whole page when it has no
        subsection): what the title's anchor prints, never the whole page."""
        first = next((s for s in self.sections if s.level == 1), None)
        start = first.start if first else 1
        sub = next((s.start for s in self.sections if s.level > 1 and s.start > start),
                   len(self.lines) + 1)
        return Section(1, self.title, first.anchor if first else "", start, sub - 1)

    def section_at(self, line: int) -> Section:
        """The innermost section holding a 1-based line; the introduction for a line above
        the first subsection."""
        inner = None
        for s in self.sections:
            if s.start <= line <= s.end and (inner is None or s.start >= inner.start):
                inner = s
        if inner is None or inner.level == 1:
            return self.intro
        return inner

    def command(self, section: Section | None = None) -> str:
        """The `mockyard docs` command that prints a section (or the page)."""
        anchor = section.anchor if section is not None else ""
        return f"mockyard docs {self.name}{'#' + anchor if anchor else ''}"

    def section(self, anchor: str) -> Section:
        wanted = anchor.lower()
        for candidate in (wanted, SECTION_ALIASES.get(self.name, {}).get(wanted)):
            for s in self.sections:
                if candidate is not None and s.anchor == candidate:
                    return s
        names = [s.anchor for s in self.sections]
        close = difflib.get_close_matches(anchor.lower(), names, n=5, cutoff=0.4)
        raise DocsError(
            f"no section {anchor!r} in {self.name}"
            + (f"; closest: {', '.join(close)}" if close else "")
            + f"; sections: {', '.join(names)}"
        )


def _is_internal(path: Path) -> bool:
    with path.open(encoding="utf-8") as f:
        return f.readline().strip() == INTERNAL_MARK


def _sort_key(name: str) -> tuple[int, int, str]:
    if name.startswith(WORKFLOW_DIR + "/"):
        short = name.split("/", 1)[1]
        order = WORKFLOW_ORDER.index(short) if short in WORKFLOW_ORDER else len(WORKFLOW_ORDER)
        return (0, order, short)
    return (1, 0, name.lower())


def topic_files(root: Path) -> dict[str, Path]:
    """Topic name -> file, workflows first (in reading order), then reference pages."""
    found: dict[str, Path] = {}
    for folder, prefix in ((root, ""), (root / WORKFLOW_DIR, WORKFLOW_DIR + "/")):
        if not folder.is_dir():
            continue
        for p in folder.glob("*.md"):
            if p.is_file() and not _is_internal(p):
                found[prefix + p.stem] = p
    return {k: found[k] for k in sorted(found, key=_sort_key)}


class Docs:
    """The topics under one docs root."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or docs_root()).resolve()
        self.pages = [Page(n, p, self.root) for n, p in topic_files(self.root).items()]
        self._by_lower = {p.name.lower(): p for p in self.pages}

    def names(self) -> list[str]:
        return [p.name for p in self.pages]

    def closest(self, wanted: str, n: int = 5) -> list[str]:
        w = wanted.lower().removesuffix(".md").removeprefix("docs/")
        names = list(self._by_lower)
        out = [self._by_lower[c].name for c in difflib.get_close_matches(w, names, n=n,
                                                                         cutoff=0.5)]
        for name in names:  # substring matches: `start` -> workflows/start-here
            real = self._by_lower[name].name
            if (w in name or name.rsplit("/", 1)[-1] in w) and real not in out:
                out.append(real)
        return out[:n]

    def find(self, wanted: str) -> Page | None:
        w = wanted.strip().lower().removesuffix(".md").removeprefix("docs/")
        page = self._by_lower.get(w)
        if page is None:  # `start-here` alone finds `workflows/start-here`
            page = self._by_lower.get(f"{WORKFLOW_DIR}/{w}")
        return page

    def alias(self, wanted: str) -> str | None:
        """`topic[#anchor]` an alias (or a mistaken `workflows/<x>`) stands for, or None."""
        w = wanted.strip().lower().removesuffix(".md").removeprefix("docs/")
        short = w.removeprefix(WORKFLOW_DIR + "/")
        target = ALIASES.get(w) or ALIASES.get(short)
        if target is None and short != w and short in self._by_lower:
            target = self._by_lower[short].name  # `workflows/topology` -> `topology`
        if target is None:
            return None
        page = self.find(target.partition("#")[0])
        return target if page is not None else None

    def page_for_file(self, path: Path) -> Page | None:
        try:
            resolved = path.resolve()
        except OSError:
            return None
        return next((p for p in self.pages if p.path.resolve() == resolved), None)

    # ------------------------------------------------------------------ rendering

    def render(self, page: Page, section: Section | None = None) -> str:
        """The page (or one section) for a terminal: links to other pages become
        `mockyard docs <topic>` references; the text is otherwise unchanged, so line numbers
        match the file."""
        lines = page.lines
        if section is not None:
            lines = lines[section.start - 1:section.end]
        out = [self._rewrite_line(page, line) for line in lines]
        return "\n".join(out).rstrip() + "\n"

    def _rewrite_line(self, page: Page, line: str) -> str:
        def repl(m: re.Match[str]) -> str:
            bang, text, target = m.groups()
            if bang or re.match(r"^[a-z][a-z0-9+.-]*:", target):  # images, http(s):, mailto:
                return m.group(0)
            ref = self.link_reference(page, target)
            return m.group(0) if ref is None else f"{text} ({ref})"

        return _LINK.sub(repl, line)

    def link_reference(self, page: Page, target: str) -> str | None:
        """What a relative link from `page` points at, as a reader can follow it from a
        terminal: `mockyard docs <topic>[#anchor]`, or a path in the Mockyard repository."""
        path_part, _, anchor = target.partition("#")
        if not path_part:
            return f"`mockyard docs {page.name}#{anchor}`" if anchor else None
        dest = (page.path.parent / path_part)
        other = self.page_for_file(dest)
        if other is not None:
            return f"`mockyard docs {other.name}{'#' + anchor if anchor else ''}`"
        # The same file in the Mockyard repository, where the docs root is `docs/`.
        page_dir = page.path.parent.relative_to(self.root).as_posix()
        rel = posixpath.normpath(posixpath.join("docs", page_dir, path_part))
        suffix = "/" if path_part.endswith("/") else ""
        return f"Mockyard repository: `{rel}{suffix}`"

    def is_large(self, page: Page) -> bool:
        return page.kind != "workflow" and len(page.text.encode()) > LARGE_PAGE_BYTES

    def toc(self, page: Page) -> list[dict[str, object]]:
        """Sections below the title: level, title, anchor, the command that prints it, and
        its length in lines."""
        return [{"level": s.level, "title": s.title, "anchor": s.anchor,
                 "command": f"mockyard docs {page.name}#{s.anchor}",
                 "lines": s.end - s.start + 1}
                for s in page.sections if s.level > 1]

    def render_intro(self, page: Page) -> str:
        """The title and the introduction, then a line naming where the sections are."""
        rest = "its table of contents" if self.is_large(page) else "the whole page"
        return (self.render(page, page.intro)
                + f"\n(introduction only; {rest}: `mockyard docs {page.name}`)\n")

    def intro_text(self, page: Page) -> tuple[str, bool]:
        """The introduction below the title, for a table of contents: whole when it is short,
        else its first paragraph (never cut inside a sentence). The flag says it was cut."""
        intro = page.intro
        skip = 1 if intro.anchor else 0  # the title line
        lines = [self._rewrite_line(page, ln)
                 for ln in page.lines[intro.start - 1 + skip:intro.end]]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        text = "\n".join(lines)
        if len(text.encode()) <= INTRO_MAX_BYTES:
            return text, False
        return text.split("\n\n", 1)[0], True

    def render_toc(self, page: Page) -> str:
        kb = len(page.text.encode()) // 1024
        rows = self.toc(page)
        width = max(len(str(r["command"])) for r in rows) if rows else 0
        intro, cut = self.intro_text(page)
        out = [f"# {page.title}", ""]
        if intro:
            out += [intro, ""]
        if cut:
            out += [f"(the whole introduction: `{page.command(page.intro)}`)", ""]
        out += [f"This page is {kb} KB, so this is its table of contents. Print one section "
                f"with its command below; the whole page: `mockyard docs {page.name} --full`.",
                ""]
        for r in rows:
            indent = "  " * (int(str(r["level"])) - 2)
            out.append(f"{indent}{str(r['command']).ljust(width)}  {r['title']} "
                       f"({r['lines']} lines)")
        out += ["", self.toc_footer(page)]
        return "\n".join(out) + "\n"

    def toc_footer(self, page: Page) -> str:
        return (f"Search this page: `mockyard docs {page.name} --grep <pattern>` (matching "
                f"lines, each under the command that prints its section), or "
                f"`mockyard docs {page.name} --full | grep <pattern>`. All pages: "
                f"`mockyard docs search <words>`.")

    # ------------------------------------------------------------------ grep

    def grep(self, page: Page, pattern: str,
             within: Section | None = None) -> list[dict[str, object]]:
        """Lines of the page (or of one section) matching `pattern`, a case-insensitive
        regular expression (one that does not compile is a plain substring), grouped by the
        innermost section holding them, in page order. Code blocks are searched too."""
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(pattern), re.IGNORECASE)
        first, last = (within.start, within.end) if within else (1, len(page.lines))
        groups: dict[int, dict[str, object]] = {}
        for n in range(first, last + 1):
            raw = page.lines[n - 1]
            if not rx.search(raw):
                continue
            s = page.section_at(n)
            if s.start not in groups:
                groups[s.start] = {"anchor": s.anchor, "heading": s.title,
                                   "intro": s.level == 1, "command": page.command(s),
                                   "matches": []}
            matches = groups[s.start]["matches"]
            assert isinstance(matches, list)
            matches.append({"line": n, "text": self._rewrite_line(page, raw)})
        return list(groups.values())

    # ------------------------------------------------------------------ search

    def search(self, query: str, limit: int = 10) -> list[dict[str, object]]:
        """Sections ranked by how many query words they contain (a word in the heading
        counts double), then by how often. Each hit names the best matching line."""
        words = [w for w in re.findall(r"[\w./:-]+", query.lower()) if w]
        if not words:
            return []
        hits = []
        for page in self.pages:
            leaves = page.sections or [Section(1, page.name, "", 1, len(page.lines))]
            for s in leaves:
                # the section's own text: up to its first subsection
                sub = next((t.start for t in page.sections
                            if s.start < t.start <= s.end), s.end + 1)
                body = page.lines[s.start - 1:sub - 1]
                lowered = [ln.lower() for ln in body]
                heading = s.title.lower()
                present = [w for w in words if any(w in ln for ln in lowered)]
                if not present:
                    continue
                score = sum(2 if w in heading else 1 for w in present) * 100
                score += sum(ln.count(w) for ln in lowered for w in words)
                best_i, best_n = 0, -1
                for i, ln in enumerate(lowered):
                    n = sum(1 for w in words if w in ln)
                    if n > best_n and not _HEADING.match(body[i]):
                        best_i, best_n = i, n
                hits.append({
                    "topic": page.name,
                    "anchor": s.anchor,
                    "command": page.command(s),
                    "heading": s.title,
                    "intro": s.level == 1,
                    "line": s.start + best_i,
                    "text": body[best_i].strip()[:160],
                    "matched": len(present),
                    "score": score,
                })
        hits.sort(key=lambda h: (-int(h["matched"]), -int(h["score"]),
                                 _sort_key(str(h["topic"])), int(h["line"])))
        return hits[:limit]
