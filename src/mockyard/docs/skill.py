"""The `mockyard` agent skill: its files, generated from the docs, and where each harness
discovers skills (evidence for every path: docs/skill.md).

A skill folder is `SKILL.md` (hand-written, `skills/mockyard/SKILL.md` in the repository,
`mockyard/_skill/SKILL.md` in a wheel) plus `references/`: every docs topic, generated from
the pages of the installed version and never edited by hand.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import mockyard
from mockyard.docs.pages import _LINK, Docs, DocsError, Page

SKILL_NAME = "mockyard"
MANIFEST = ".mockyard-skill.json"
REFERENCES = "references"
INDEX = f"{REFERENCES}/index.md"
TARGETS = ("claude", "pi", "opencode")
SCOPES = ("project", "user")
GENERATED_NOTE = (
    "<!-- Generated from Mockyard's docs/ by `mockyard skill install` or "
    "scripts/sync_skill_docs.py; do not edit. -->"
)


def skill_md_path() -> Path:
    pkg = Path(mockyard.__file__).resolve().parent
    packaged = pkg / "_skill" / "SKILL.md"
    if packaged.is_file():
        return packaged
    repo = pkg.parent.parent / "skills" / SKILL_NAME / "SKILL.md"
    if repo.is_file():
        return repo
    raise DocsError(f"no SKILL.md found: neither {packaged} nor {repo} exists")


def _reference_text(docs: Docs, page: Page) -> str:
    """The page as a file of the skill: links to other topics stay relative (the folder
    layout is the same), links to anything else name the file in the Mockyard repository."""

    def repl(m: re.Match[str]) -> str:
        bang, text, target = m.groups()
        if bang or re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            return m.group(0)
        path_part = target.partition("#")[0]
        if docs.page_for_file(page.path.parent / path_part) is not None:
            return m.group(0)
        ref = docs.link_reference(page, target)
        return f"{text} ({ref})" if ref else m.group(0)

    return "\n".join(_LINK.sub(repl, line) for line in page.lines).rstrip() + "\n"


def _index_text(docs: Docs) -> str:
    rows = ["# Mockyard docs topics", "", GENERATED_NOTE, "",
            "Each topic is the file `<topic>.md` in this folder; with Mockyard installed, "
            "`mockyard docs <topic>` prints the same page.", "",
            "| Topic | Summary |", "|---|---|"]
    for p in docs.pages:
        rows.append(f"| [{p.name}]({p.name}.md) | {p.summary.replace('|', '/')} |")
    return "\n".join(rows) + "\n"


def skill_files(docs: Docs | None = None, skill_md: Path | None = None) -> dict[str, bytes]:
    """Relative path -> content of every file of the skill folder."""
    docs = docs or Docs()
    files = {"SKILL.md": (skill_md or skill_md_path()).read_bytes()}
    files[INDEX] = _index_text(docs).encode()
    for page in docs.pages:
        files[f"{REFERENCES}/{page.name}.md"] = _reference_text(docs, page).encode()
    return files


def harness_dir(target: str, scope: str, *, cwd: Path | None = None,
                home: Path | None = None, env: dict[str, str] | None = None) -> Path:
    """Where `target` discovers a skill named `mockyard` (docs/skill.md has the evidence)."""
    cwd = cwd or Path.cwd()
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    if target not in TARGETS:
        raise DocsError(f"unknown target {target!r}; choose one of {', '.join(TARGETS)}")
    if scope not in SCOPES:
        raise DocsError(f"unknown scope {scope!r}; choose one of {', '.join(SCOPES)}")
    if target == "claude":
        base = cwd / ".claude" if scope == "project" else home / ".claude"
    elif target == "pi":
        agent = Path(env["PI_CODING_AGENT_DIR"]).expanduser() if env.get(
            "PI_CODING_AGENT_DIR") else home / ".pi" / "agent"
        base = cwd / ".pi" if scope == "project" else agent
    else:  # opencode
        base = cwd / ".opencode" if scope == "project" else home / ".config" / "opencode"
    return base / "skills" / SKILL_NAME


@dataclass
class InstallResult:
    dir: Path
    version: str
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)

    def to_dict(self) -> dict[str, object]:
        return {"dir": str(self.dir), "version": self.version, "changed": self.changed,
                "added": self.added, "updated": self.updated, "removed": self.removed,
                "unchanged": len(self.unchanged)}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_mockyard_skill(dest: Path) -> bool:
    skill = dest / "SKILL.md"
    if not skill.is_file():
        return False
    head = skill.read_text(encoding="utf-8", errors="replace")[:500]
    return re.search(rf"^name:\s*{SKILL_NAME}\s*$", head, re.M) is not None


def write_tree(dest: Path, files: dict[str, bytes], *, manifest: bool = True,
               version: str = mockyard.__version__) -> InstallResult:
    """Make `dest` hold exactly `files` (plus the manifest). Deletes only files this skill
    wrote before (listed in the manifest) or stale files under `references/`, and never
    anything outside `dest`. Refuses a non-empty folder that is not a Mockyard skill."""
    dest = dest.expanduser().absolute()
    result = InstallResult(dest, version)
    old_manifest: dict[str, str] = {}
    if dest.exists() and not dest.is_dir():
        raise DocsError(f"{dest} exists and is not a folder")
    mpath = dest / MANIFEST
    if mpath.is_file():
        try:
            old_manifest = json.loads(mpath.read_text()).get("files", {})
        except (OSError, ValueError):
            old_manifest = {}
    elif dest.is_dir() and any(dest.iterdir()) and not _is_mockyard_skill(dest):
        raise DocsError(
            f"{dest} is not empty and holds no Mockyard skill; refusing to write into it "
            "(pass the skill folder itself, e.g. <skills dir>/mockyard, new or empty)"
        )
    stale = set(old_manifest)
    refs = dest / REFERENCES
    if refs.is_dir():
        stale |= {p.relative_to(dest).as_posix() for p in refs.rglob("*") if p.is_file()}
    for rel in sorted(files):
        data = files[rel]
        target = dest / rel
        if target.is_file():
            if target.read_bytes() == data:
                result.unchanged.append(rel)
                continue
            result.updated.append(rel)
        else:
            result.added.append(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for rel in sorted(stale - set(files)):
        target = (dest / rel)
        if dest.resolve() not in target.resolve().parents:  # never outside the folder
            continue
        if target.is_file() and not target.is_symlink():
            target.unlink()
            result.removed.append(rel)
    if refs.is_dir():  # empty folders left by removed pages
        for d in sorted((p for p in refs.rglob("*") if p.is_dir()), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
    if manifest:
        doc = {"skill": SKILL_NAME, "mockyard_version": version,
               "files": {rel: _sha(files[rel]) for rel in sorted(files)}}
        text = json.dumps(doc, indent=2) + "\n"
        if not mpath.is_file() or mpath.read_text() != text:
            mpath.write_text(text)
    return result


def install(dest: Path, docs: Docs | None = None) -> InstallResult:
    return write_tree(dest, skill_files(docs))
