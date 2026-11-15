"""`mockyard docs` and `mockyard skill install`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import mockyard
from mockyard.core.errors import MockyardError
from mockyard.docs.pages import Docs, DocsError, Page, Section
from mockyard.docs.skill import SCOPES, TARGETS, harness_dir, install

UNKNOWN_TOPIC = 2


def register(subparsers: Any) -> list[argparse.ArgumentParser]:
    docs = subparsers.add_parser(
        "docs",
        help="read the documentation of this version: list topics, print one, search",
        description="Without a topic (or `topics`): list the topics, workflows first. With a "
        "topic: print the page as Markdown (`topic#section` prints one section, the title's "
        "anchor the introduction; a large reference page prints its table of contents, "
        "`--full` the whole page, `--grep PATTERN` its matching lines with their sections). "
        "`search <words>` (or --search) finds sections in every page. Start with "
        "`mockyard docs workflows/start-here`.",
        epilog="Start here: `mockyard docs workflows/start-here`.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    docs.add_argument("topic", nargs="*", help="topic name, e.g. topology or "
                      "workflows/troubleshoot (or `troubleshoot`); `topic#anchor` for a "
                      "section; `topics` lists them; `search <words>` searches")
    docs.add_argument("--search", "-s", nargs="+", metavar="WORD",
                      help="find sections containing these words; prints topic#section and line")
    docs.add_argument("--full", action="store_true",
                      help="print a large page whole instead of its table of contents")
    docs.add_argument("--grep", "-g", metavar="PATTERN",
                      help="print the topic's lines matching PATTERN (case-insensitive "
                      "regular expression or plain text), each under the command that prints "
                      "its section; exit 1 when none match")
    docs.add_argument("--limit", type=int, default=10, help="search hits to show (default 10)")
    docs.add_argument("--json", action="store_true", help="machine-readable output")
    docs.set_defaults(func=cmd_docs)

    skill = subparsers.add_parser(
        "skill", help="the Mockyard agent skill: install it where a coding agent finds it")
    sub = skill.add_subparsers(dest="skill_command", required=True, metavar="<action>")
    inst = sub.add_parser(
        "install",
        help="write the skill folder (SKILL.md + references of this version)",
        description="Writes the skill folder `mockyard` where the harness discovers skills "
        "(project scope: below the current directory; run it from your repository's root). "
        "Re-running updates it in place and reports what changed. Paths: "
        "`mockyard docs skill`.",
    )
    inst.add_argument("--target", choices=TARGETS,
                      help="the coding agent: claude (Claude Code), pi, opencode")
    inst.add_argument("--scope", choices=SCOPES, default="project",
                      help="project (default: .claude/, .pi/, .opencode/ under the current "
                      "directory) or user (your home folder)")
    inst.add_argument("--dir", type=Path, default=None,
                      help="write the skill folder exactly here instead (it must be new, "
                      "empty, or a Mockyard skill folder)")
    inst.add_argument("--json", action="store_true", help="machine-readable output")
    inst.set_defaults(func=cmd_skill_install)
    return [docs, skill]


def _fail(args: argparse.Namespace, e: MockyardError, code: int = 1) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "error": e.message, "hint": e.hint}, indent=2))
    else:
        print(f"error: {e.message}", file=sys.stderr)
        if e.hint:
            print(f"hint: {e.hint}", file=sys.stderr)
    return code


def cmd_docs(args: argparse.Namespace) -> int:
    try:
        docs = Docs()
    except DocsError as e:
        return _fail(args, e)
    words = list(args.topic or [])
    if words and words[0].lower() == "search" and docs.find("search") is None:
        if len(words) == 1 and not args.search:
            return _fail(args, DocsError("search for what?",
                                         hint="`mockyard docs search <words>`"), UNKNOWN_TOPIC)
        args.search = [*words[1:], *(args.search or [])]
        words = []
    if args.grep is not None and not words and not args.search:
        if not args.json:
            print("note: --grep needs a topic (`mockyard docs <topic> --grep <pattern>`); "
                  "searching every page instead", file=sys.stderr)
        args.search = args.grep.split() or [args.grep]
    if args.search:
        return _search(args, docs)
    if words and words[0].lower() in ("topics", "list", "ls") and docs.find(words[0]) is None:
        words = []
    if not words:
        return _list(args, docs)
    if len(words) > 1:  # `docs mock capture`: several words are a search
        if not args.json:
            print(f"note: several words are a search (`mockyard docs search {' '.join(words)}`"
                  "); one page: `mockyard docs <topic>`", file=sys.stderr)
        args.search = words
        return _search(args, docs)
    name, _, anchor = words[0].partition("#")
    page = docs.find(name)
    if page is None:
        target = docs.alias(name)
        if target is not None:
            alias_name, _, alias_anchor = target.partition("#")
            if not args.json:
                print(f"note: {name!r} is not a topic; showing `mockyard docs {target}`",
                      file=sys.stderr)
            page = docs.find(alias_name)
            anchor = anchor or alias_anchor
    if page is None:
        close = docs.closest(name)
        err = DocsError(
            f"no topic {name!r}" + (f"; closest: {', '.join(close)}" if close else ""),
            hint="`mockyard docs topics` lists every topic (start: `mockyard docs "
            "workflows/start-here`); `mockyard docs search <words>` searches",
        )
        if args.json:
            print(json.dumps({"ok": False, "error": err.message, "closest": close,
                              "topics": docs.names()}, indent=2))
        else:
            print(f"error: {err.message}", file=sys.stderr)
            print(f"hint: {err.hint}", file=sys.stderr)
        return UNKNOWN_TOPIC
    try:
        section = page.section(anchor) if anchor else None
    except DocsError as e:
        return _fail(args, e, UNKNOWN_TOPIC)
    if section is not None and section.level == 1:
        section = page.intro  # the title's anchor: the introduction, never the whole page
    if args.grep is not None:
        return _grep(args, docs, page, section)
    toc_only = section is None and not args.full and docs.is_large(page)
    if toc_only:
        text = docs.render_toc(page)
    elif section is not None and section.level == 1:
        text = docs.render_intro(page)
    else:
        text = docs.render(page, section)
    if toc_only and not args.json and not _isatty(sys.stdout):
        # agents pipe this to grep or head: say it is not the page
        print(f"note: this is the table of contents of `{page.name}`, not the page; grep it "
              f"with `mockyard docs {page.name} --grep <pattern>` (or `--full | grep`)",
              file=sys.stderr)
    if args.json:
        doc: dict[str, Any] = {
            "ok": True, "topic": page.name, "title": page.title,
            "section": section.anchor if section else None,
            "lines": [section.start, section.end] if section else [1, len(page.lines)],
            "path": str(page.path), "version": mockyard.__version__,
            "toc_only": toc_only, "text": text}
        if toc_only:
            doc["toc"] = docs.toc(page)
        print(json.dumps(doc, indent=2))
    else:
        sys.stdout.write(text)
    return 0


def _isatty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def _grep(args: argparse.Namespace, docs: Docs, page: Page, section: Section | None) -> int:
    pattern = args.grep
    groups = docs.grep(page, pattern, section)
    where = page.command(section) if section is not None else f"mockyard docs {page.name}"
    count = sum(len(g["matches"]) for g in groups)  # type: ignore[arg-type,misc]
    if args.json:
        print(json.dumps({"ok": bool(groups), "topic": page.name, "pattern": pattern,
                          "section": section.anchor if section else None,
                          "count": count, "sections": groups}, indent=2))
        return 0 if groups else 1
    if not groups:
        print(f"no line of `{where}` matches {pattern!r}; search every page: "
              f"`mockyard docs search <words>`")
        return 1
    for g in groups:
        label = "introduction" if g["intro"] else g["heading"]
        print(f"{g['command']}  ({label})")
        for m in g["matches"]:  # type: ignore[attr-defined]
            print(f"  {m['line']}: {m['text']}")
    print(f"{count} matching line{'s' if count != 1 else ''} in {len(groups)} "
          f"section{'s' if len(groups) != 1 else ''}; print a section with its command")
    return 0


def _list(args: argparse.Namespace, docs: Docs) -> int:
    if args.json:
        print(json.dumps({"ok": True, "version": mockyard.__version__, "root": str(docs.root),
                          "topics": [{"name": p.name, "kind": p.kind, "title": p.title,
                                      "summary": p.summary, "path": str(p.path)}
                                     for p in docs.pages]}, indent=2))
        return 0
    print(f"Mockyard {mockyard.__version__} docs. Read one: mockyard docs <topic>  "
          "(search: mockyard docs search <words>)")
    width = max(len(p.name) for p in docs.pages)
    kind = None
    for p in docs.pages:
        if p.kind != kind:
            kind = p.kind
            print("\nWorkflows (start with workflows/start-here):" if kind == "workflow"
                  else "\nReference:")
        print(f"  {p.name.ljust(width)}  {p.summary}")
    return 0


def _search(args: argparse.Namespace, docs: Docs) -> int:
    query = " ".join(args.search)
    hits = docs.search(query, limit=args.limit)
    if args.json:
        print(json.dumps({"ok": True, "query": query, "hits": hits}, indent=2))
        return 0 if hits else 1
    if not hits:
        print(f"no section mentions {query!r}; `mockyard docs` lists the topics")
        return 1
    for h in hits:
        where = f"introduction of {h['heading']}" if h["intro"] else h["heading"]
        print(f"{str(h['command']).removeprefix('mockyard docs ')}  "
              f"(line {h['line']}, {where})")
        print(f"    {h['text']}")
    print("read a section: mockyard docs <topic>#<section>")
    return 0


def cmd_skill_install(args: argparse.Namespace) -> int:
    try:
        if args.dir is not None:
            dest = args.dir
        elif args.target is None:
            raise DocsError("say where: --target claude|pi|opencode, or --dir <folder>")
        else:
            dest = harness_dir(args.target, args.scope)
        result = install(dest)
    except DocsError as e:
        return _fail(args, e)
    except OSError as e:
        return _fail(args, DocsError(f"cannot write the skill: {e}"))
    if args.json:
        print(json.dumps({"ok": True, "target": args.target,
                          "scope": None if args.dir else args.scope, **result.to_dict()},
                         indent=2))
        return 0
    if not result.changed:
        print(f"skill mockyard {result.version} up to date in {result.dir}")
        return 0
    print(f"skill mockyard {result.version} written to {result.dir}: "
          f"{len(result.added)} added, {len(result.updated)} updated, "
          f"{len(result.removed)} removed, {len(result.unchanged)} unchanged")
    for label, names in (("added", result.added), ("updated", result.updated),
                         ("removed", result.removed)):
        for n in names:
            print(f"  {label:7} {n}")
    return 0
