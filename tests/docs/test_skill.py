"""The skill folder: SKILL.md, generated references, harness paths and `skill install`."""

from __future__ import annotations

import importlib.util
import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from mockyard.cli import main
from mockyard.docs.pages import Docs, DocsError
from mockyard.docs.skill import MANIFEST, harness_dir, install, skill_files, write_tree
from mockyard.fetch.recipes import _source_files

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "skills" / "mockyard"


def load_sync():
    spec = importlib.util.spec_from_file_location("sync_skill_docs",
                                                  REPO / "scripts" / "sync_skill_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_references_are_up_to_date():
    stale = load_sync().stale()
    assert not stale, ("skills/mockyard/references/ is out of date; run "
                       f"`uv run python scripts/sync_skill_docs.py`: {stale}")


def test_skill_md_front_matter_and_size():
    text = (SKILL / "SKILL.md").read_text()
    assert text.startswith("---\n")
    front, body = text[4:].split("\n---\n", 1)
    meta = yaml.safe_load(front)
    assert meta["name"] == "mockyard" == SKILL.name
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", meta["name"])
    assert 100 < len(meta["description"]) <= 1024
    for trigger in ("mockyard.yaml", "501", "mockyard up", "mock"):
        assert trigger in meta["description"]
    assert len(body.splitlines()) <= 80
    assert not (REPO / "skills" / "add-a-mock").exists()


def test_skill_files_layout():
    files = skill_files(Docs(REPO / "docs"), SKILL / "SKILL.md")
    assert "SKILL.md" in files and "references/index.md" in files
    assert "references/workflows/start-here.md" in files
    assert "references/plan.md" not in files
    index = files["references/index.md"].decode()
    assert "[workflows/troubleshoot](workflows/troubleshoot.md)" in index
    # links between topics stay relative; others name the repository file
    mocks = files["references/mocks.md"].decode()
    assert "(workflows/add-a-mock.md)" in mocks
    assert "Mockyard repository: `examples/mocks/`" in mocks


@pytest.mark.parametrize(("target", "scope", "expected"), [
    ("claude", "project", "CWD/.claude/skills/mockyard"),
    ("claude", "user", "HOME/.claude/skills/mockyard"),
    ("pi", "project", "CWD/.pi/skills/mockyard"),
    ("pi", "user", "HOME/.pi/agent/skills/mockyard"),
    ("opencode", "project", "CWD/.opencode/skills/mockyard"),
    ("opencode", "user", "HOME/.config/opencode/skills/mockyard"),
])
def test_harness_dirs(tmp_path, target, scope, expected):
    cwd, home = tmp_path / "repo", tmp_path / "home"
    got = harness_dir(target, scope, cwd=cwd, home=home, env={})
    assert got == Path(expected.replace("CWD", str(cwd)).replace("HOME", str(home)))


def test_pi_user_dir_follows_its_environment_variable(tmp_path):
    got = harness_dir("pi", "user", cwd=tmp_path, home=tmp_path,
                      env={"PI_CODING_AGENT_DIR": str(tmp_path / "agentdir")})
    assert got == tmp_path / "agentdir" / "skills" / "mockyard"
    with pytest.raises(DocsError):
        harness_dir("vim", "user", cwd=tmp_path, home=tmp_path, env={})


def docs_tree(root: Path, pages: dict[str, str]) -> Docs:
    for rel, text in pages.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return Docs(root)


def test_install_updates_in_place_and_removes_only_its_own_files(tmp_path):
    root = tmp_path / "docs"
    docs = docs_tree(root, {"a.md": "# A\n\nPage a.\n", "b.md": "# B\n\nPage b.\n",
                            "workflows/start-here.md": "# S\n\nUse this.\n"})
    dest = tmp_path / "skills" / "mockyard"
    first = install(dest, docs)
    assert "SKILL.md" in first.added and "references/a.md" in first.added
    assert json.loads((dest / MANIFEST).read_text())["files"]["references/b.md"]
    (dest / "notes.txt").write_text("mine")              # not the skill's: kept
    (tmp_path / "skills" / "other.txt").write_text("x")  # outside: never touched

    again = install(dest, docs)
    assert not again.changed and "references/a.md" in again.unchanged

    (root / "b.md").unlink()
    (root / "a.md").write_text("# A\n\nPage a, changed.\n")
    third = install(dest, Docs(root))
    assert third.updated == ["references/a.md", "references/index.md"]
    assert third.removed == ["references/b.md"]
    assert (dest / "notes.txt").exists() and (tmp_path / "skills" / "other.txt").exists()
    assert not (dest / "references" / "b.md").exists()


def test_install_refuses_a_foreign_folder(tmp_path):
    (tmp_path / "keep.txt").write_text("x")
    with pytest.raises(DocsError, match="holds no Mockyard skill"):
        write_tree(tmp_path, {"SKILL.md": b"---\nname: mockyard\n---\n"})
    assert (tmp_path / "keep.txt").read_text() == "x"


def test_install_adopts_a_copied_skill_folder(tmp_path):
    dest = tmp_path / "mockyard"
    (dest / "references").mkdir(parents=True)
    (dest / "SKILL.md").write_text("---\nname: mockyard\ndescription: x\n---\n")
    (dest / "references" / "gone.md").write_text("old page")
    result = write_tree(dest, {"SKILL.md": b"---\nname: mockyard\n---\nnew\n",
                               "references/a.md": b"a"})
    assert result.removed == ["references/gone.md"] and result.updated == ["SKILL.md"]


def test_cli_install(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["skill", "install", "--target", "claude", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    dest = tmp_path / ".claude" / "skills" / "mockyard"
    assert doc["dir"] == str(dest) and doc["changed"] and (dest / "SKILL.md").is_file()
    assert (dest / "references" / "workflows" / "troubleshoot.md").is_file()
    assert main(["skill", "install", "--target", "claude"]) == 0
    assert "up to date" in capsys.readouterr().out
    assert main(["skill", "install", "--dir", str(tmp_path / "x" / "mockyard")]) == 0
    assert "written to" in capsys.readouterr().out
    assert main(["skill", "install"]) == 1
    assert "--target" in capsys.readouterr().err


# ------------------------------------------------------------------ packaging


def test_wheel_force_include_sources_exist():
    conf = tomllib.loads((REPO / "pyproject.toml").read_text())
    wheel = conf["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/mockyard", "packages/emulators/src/mockyard_emulators"]
    forced = wheel["force-include"]
    assert forced == {"docs": "mockyard/_docs",
                      "skills/mockyard/SKILL.md": "mockyard/_skill/SKILL.md",
                      "uv.lock": "mockyard/_uv.lock"}
    for src in forced:
        assert (REPO / src).exists()


def test_emulator_image_leaves_packaged_docs_out(tmp_path):
    pkg = tmp_path / "mockyard"
    for rel in ("__init__.py", "_docs/topology.md", "_skill/SKILL.md", "docs/pages.py"):
        (pkg / rel).parent.mkdir(parents=True, exist_ok=True)
        (pkg / rel).write_text("x")
    assert [rel for rel, _ in _source_files(pkg)] == ["__init__.py", "docs/pages.py"]
