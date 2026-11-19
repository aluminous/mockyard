"""Small line-based edits of hand-written YAML files that keep their comments and layout.

Each function returns the new text, or None when the layout is unusual (callers then fall back
to a plain dump, which loses comments, and say so).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import yaml


def _block_yaml(item: dict[str, Any], indent: str) -> str:
    text = yaml.safe_dump([item], sort_keys=False, default_flow_style=False, allow_unicode=True,
                          width=100)
    return "".join(indent + ln + "\n" if ln else "\n" for ln in text.splitlines())


def append_list_items(
    text: str, key: str, items: list[tuple[list[str], dict[str, Any]]],
    render_item: Callable[[dict[str, Any], str], str] = _block_yaml,
) -> str | None:
    """Append ``items`` (each with comment lines written above it) to the top-level list
    ``key``; the key is created at the end when missing. ``render_item(item, indent)`` gives an
    item's lines (default: block style)."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    header = next((i for i, ln in enumerate(lines) if re.match(rf"^{re.escape(key)}\s*:", ln)),
                  None)

    def render(indent: str) -> list[str]:
        out = []
        for comments, item in items:
            out += [f"{indent}# {c}\n" for c in comments]
            out.append(render_item(item, indent))
        return out

    if header is None:
        return "".join(lines) + f"{key}:\n" + "".join(render("  "))
    rest = lines[header].split(":", 1)[1].split("#", 1)[0].strip()
    if rest == "[]":
        comment = lines[header].split("#", 1)[1] if "#" in lines[header] else None
        lines[header] = f"{key}:" + (f"  #{comment}" if comment else "\n")
        return "".join(lines[: header + 1] + render("  ") + lines[header + 1:])
    if rest:
        return None
    last, indent = header, "  "
    for i in range(header + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if ln[0] in " \t" or ln.startswith("- "):
            if ln.lstrip().startswith("- ") and last == header:
                indent = ln[: len(ln) - len(ln.lstrip())]
            last = i
        else:
            break
    return "".join(lines[: last + 1] + render(indent) + lines[last + 1:])


def remove_top_key(text: str, key: str) -> str:
    """Drop the top-level ``key:`` line and its indented continuation lines."""
    lines = text.splitlines(keepends=True)
    out, skipping = [], False
    for ln in lines:
        if re.match(rf"^{re.escape(key)}\s*:", ln):
            skipping = True
            continue
        if skipping and ln.strip() and ln[0] in " \t":
            continue
        skipping = False
        out.append(ln)
    return "".join(out)


def set_top_block(text: str, key: str, value: Any) -> str:
    """Replace (or append) the top-level ``key`` with ``value`` dumped in block style."""
    dumped = yaml.safe_dump({key: value}, sort_keys=False, default_flow_style=False,
                            allow_unicode=True, width=100)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    start = next((i for i, ln in enumerate(lines) if re.match(rf"^{re.escape(key)}\s*:", ln)),
                 None)
    if start is None:
        return "".join(lines) + dumped
    end = start + 1
    while end < len(lines) and lines[end].strip() and lines[end][0] in " \t":
        end += 1
    return "".join(lines[:start]) + dumped + "".join(lines[end:])
