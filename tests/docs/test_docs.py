"""`mockyard docs`: topics, lookup, sections, link rewriting, search; and the real docs/."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import httpx
import pytest

import mockyard
from mockyard.cli import main
from mockyard.docs import pages
from mockyard.docs.pages import INTERNAL_MARK, Docs, DocsError, docs_root, slug

REPO = Path(__file__).resolve().parents[2]


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "docs"
    write(root, "topology.md", "# Topology\n\nA topology file declares `a: b. c` things. More.\n"
          "\n## Keys\n\nSee [mocks](mocks.md#the-helper) and [here](#keys) and\n"
          "[examples](../examples/topologies/) and [web](https://example.com/x.md) and\n"
          "![img](pic.png) and [plan](plan.md).\n\n```yaml\n# not a heading\n```\n"
          "\n### Egress block\n\negress mode block stops traffic.\n")
    write(root, "mocks.md", "# Mocks\n\nA **project mock** stands in for a service.\n\n"
          "## The helper\n\nUse `Mock`.\n\n## The helper\n\nAgain.\n")
    write(root, "plan.md", INTERNAL_MARK + "\n# Plan\n\nInternal.\n")
    write(root, "poc-findings/x.md", "# PoC\n\nNot a topic.\n")
    write(root, "workflows/troubleshoot.md", "# Troubleshoot\n\nUse this when it breaks.\n")
    write(root, "workflows/start-here.md", "# Start here\n\nUse this page first.\n")
    write(root, "workflows/zeta.md", "# Zeta\n\nAn extra workflow.\n")
    return root


def test_topics_workflows_first_in_reading_order_and_exclusions(tree):
    docs = Docs(tree)
    assert docs.names() == ["workflows/start-here", "workflows/troubleshoot", "workflows/zeta",
                            "mocks", "topology"]
    kinds = {p.name: p.kind for p in docs.pages}
    assert kinds["workflows/zeta"] == "workflow" and kinds["mocks"] == "reference"


def test_titles_and_summaries(tree):
    docs = Docs(tree)
    topo = docs.find("topology")
    assert topo.title == "Topology"
    # the full stop inside the code span does not end the sentence
    assert topo.summary == "A topology file declares `a: b. c` things."
    assert docs.find("mocks").summary == "A project mock stands in for a service."


def test_find_is_forgiving(tree):
    docs = Docs(tree)
    assert docs.find("TOPOLOGY").name == "topology"
    assert docs.find("topology.md").name == "topology"
    assert docs.find("docs/topology.md").name == "topology"
    assert docs.find("start-here").name == "workflows/start-here"
    assert docs.find("plan") is None
    assert docs.find("nope") is None
    assert docs.closest("topolgy") == ["topology"]
    assert "workflows/start-here" in docs.closest("start")


def test_sections_skip_code_fences_and_number_duplicates(tree):
    page = Docs(tree).find("topology")
    assert [(s.level, s.anchor) for s in page.sections] == [
        (1, "topology"), (2, "keys"), (3, "egress-block")]
    keys = page.section("keys")
    assert page.lines[keys.start - 1] == "## Keys" and keys.end == len(page.lines)
    mocks = Docs(tree).find("mocks")
    assert [s.anchor for s in mocks.sections] == ["mocks", "the-helper", "the-helper-1"]
    with pytest.raises(DocsError, match="no section 'kes'.*closest: keys"):
        page.section("kes")


def test_slug_matches_github_anchors():
    assert slug("Recordings (`recordings.yaml`)") == "recordings-recordingsyaml"
    assert slug("A running environment (`mockyard status`)") == \
        "a-running-environment-mockyard-status"
    assert slug("Images: the registry proxy") == "images-the-registry-proxy"


def test_render_rewrites_links_and_keeps_line_numbers(tree):
    docs = Docs(tree)
    page = docs.find("topology")
    out = docs.render(page)
    assert out.count("\n") == len(page.lines)
    assert "See mocks (`mockyard docs mocks#the-helper`)" in out
    assert "here (`mockyard docs topology#keys`)" in out
    assert "examples (Mockyard repository: `examples/topologies/`)" in out
    assert "plan (Mockyard repository: `docs/plan.md`)" in out
    assert "[web](https://example.com/x.md)" in out and "![img](pic.png)" in out
    section = docs.render(page, page.section("egress-block"))
    assert section.splitlines()[0] == "### Egress block"


def test_search_ranks_sections_and_reports_file_lines(tree):
    docs = Docs(tree)
    hits = docs.search("egress block")
    assert hits[0]["topic"] == "topology" and hits[0]["anchor"] == "egress-block"
    line = hits[0]["line"]
    assert "egress mode block" in docs.find("topology").lines[line - 1]
    assert docs.search("zzz-nothing") == []


def test_docs_root_prefers_packaged_copy(tmp_path, monkeypatch):
    pkg = tmp_path / "site" / "mockyard"
    write(pkg / "_docs", "workflows/start-here.md", "# Start\n\nx.\n")
    monkeypatch.setattr(mockyard, "__file__", str(pkg / "__init__.py"))
    assert pages.docs_root() == pkg / "_docs"


def test_docs_root_in_a_source_checkout():
    assert docs_root() == REPO / "docs"


# ------------------------------------------------------------------ CLI


def run(capsys, *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main(list(argv))
    return code, capsys.readouterr().out


def test_cli_list_page_section_search(capsys):
    code, out = run(capsys, "docs")
    assert code == 0 and "workflows/start-here" in out and "topology" in out
    assert out.index("workflows/start-here") < out.index("Reference:")
    code, out = run(capsys, "docs", "start-here")
    assert code == 0 and out.startswith("# Start here")
    code, out = run(capsys, "docs", "topology#egress")
    assert code == 0 and out.startswith("## Egress\n")
    code, out = run(capsys, "docs", "--search", "Pulling", "image")
    assert code == 0 and re.search(r"^\S+#\S+  \(line \d+, ", out, re.M)


def test_cli_json(capsys):
    code, out = run(capsys, "docs", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["version"] == mockyard.__version__
    names = [t["name"] for t in doc["topics"]]
    assert names[:5] == ["workflows/start-here", "workflows/new-environment",
                         "workflows/edit-topology", "workflows/add-a-mock",
                         "workflows/troubleshoot"]
    assert all(t["summary"] for t in doc["topics"])
    code, out = run(capsys, "docs", "workflows/troubleshoot", "--json")
    page = json.loads(out)
    assert code == 0 and page["topic"] == "workflows/troubleshoot" and "# Troubleshoot" in \
        page["text"]
    code, out = run(capsys, "docs", "--search", "egress", "--json")
    assert code == 0 and json.loads(out)["hits"]


def test_cli_unknown_topic_exits_2_with_closest(capsys):
    code, out = run(capsys, "docs", "topolgy")
    err = capsys.readouterr().err
    assert code == 2
    code, out = run(capsys, "docs", "topolgy", "--json")
    doc = json.loads(out)
    assert code == 2 and doc["closest"] == ["topology"] and "topology" in doc["topics"]
    code, _ = run(capsys, "docs", "topology#no-such-section")
    assert code == 2
    del err


# ------------------------------------------------------------------ the real docs/


REAL = Docs(REPO / "docs")
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")


def test_real_topics():
    names = REAL.names()
    for internal in ("plan", "skill-plan", "assumptions"):
        assert internal not in names
    assert not any(n.startswith("poc-findings") for n in names)
    assert not (REPO / "docs" / "agents").exists()


@pytest.mark.parametrize("name", [n for n in REAL.names() if n.startswith("workflows/")])
def test_workflow_pages_shape(name):
    page = REAL.find(name)
    assert page.summary.startswith("Use this"), page.summary
    assert any(s.title == "Done when" for s in page.sections), name
    if name != "workflows/add-a-mock":  # moved as a whole from docs/agents/
        assert len(page.lines) <= 120, (name, len(page.lines))


@pytest.mark.parametrize("name", REAL.names())
def test_relative_links_resolve(name):
    page = REAL.find(name)
    for line in page.lines:
        for target in LINK.findall(line):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue
            path, _, anchor = target.partition("#")
            dest = page.path if not path else (page.path.parent / path)
            assert dest.exists(), f"{name}: broken link {target}"
            other = REAL.page_for_file(dest)
            if anchor and other is not None:
                other.section(anchor)  # raises if the anchor does not exist


def test_the_runtime_page_example_runs(tmp_path, monkeypatch):
    """Agents copy it: the GHES emulator mounted beside the admin API answers under its prefix."""
    code = re.search(r"## Running\n\n```python\n(.*?)```",
                     (REPO / "docs" / "runtime.md").read_text(), re.S)[1]
    shutil.copytree(REPO / "fixtures" / "ghes" / "config", tmp_path / ".mockyard/dev/config")
    monkeypatch.chdir(tmp_path)
    names = {}
    exec(re.sub(r"(?m)^serve\(.*$", "", code), names)
    with names["BackgroundServer"](names["app"]) as srv:
        assert httpx.get(f"{srv.url}/ghes/api/v3/meta", trust_env=False).json()[
            "installed_version"] == "3.16.0"


def test_workflow_commands_name_real_topics():
    """`mockyard docs <topic>` references in the workflow pages and the skill resolve."""
    texts = [REAL.find(n).text for n in REAL.names() if n.startswith("workflows/")]
    texts.append((REPO / "skills" / "mockyard" / "SKILL.md").read_text())
    for text in texts:
        for ref in re.findall(r"mockyard docs ([a-z][\w/-]*(?:#[\w-]+)?)", text):
            name, _, anchor = ref.partition("#")
            if name in ("topics", "search"):  # `mockyard docs topics`, `docs search <words>`
                continue
            page = REAL.find(name)
            assert page is not None, ref
            if anchor:
                page.section(anchor)


# ------------------------------------------------------------------ discoverability
# Each wrong invocation below was made by an agent without the skill
# (evals/results/2026-11-14-smoke/analysis.md); each now works or names the right command.


def test_docs_topics_lists_the_topics(capsys):
    code, out = run(capsys, "docs", "topics")
    assert code == 0 and "workflows/start-here" in out and "Reference:" in out


def test_docs_search_words_is_a_search(capsys):
    code, out = run(capsys, "docs", "search", "topology")
    assert code == 0 and re.search(r"^\S+#\S+  \(line \d+, ", out, re.M)
    capsys.readouterr()
    assert main(["docs", "search"]) == 2
    assert "mockyard docs search <words>" in capsys.readouterr().err


def test_several_words_are_a_search(capsys):
    code, out = run(capsys, "docs", "mock", "capture")
    assert code == 0 and "mocks#capture" in out


@pytest.mark.parametrize("wrong, shown", [
    ("workflows/record", "## A. Record through the proxy"),
    ("record", "## A. Record through the proxy"),
    ("capture", "## A. Record through the proxy"),
    ("mock", "# Add a mock for a dependency"),
    ("workflows/topology", "# Topology file"),
    ("topology-check", "## Checking a topology"),
])
def test_workflow_like_names_show_the_right_page(capsys, wrong, shown):
    code, out = run(capsys, "docs", wrong)
    err = capsys.readouterr().err
    assert code == 0 and out.startswith(shown), out[:200]
    del err


def test_aliases_all_resolve():
    for alias, target in pages.ALIASES.items():
        name, _, anchor = target.partition("#")
        page = REAL.find(name)
        assert page is not None, (alias, target)
        if anchor:
            page.section(anchor)


def test_section_aliases_all_resolve(capsys):
    for page_name, aliases in pages.SECTION_ALIASES.items():
        page = REAL.find(page_name)
        assert page is not None, page_name
        for alias, anchor in aliases.items():
            assert page.section(alias) == page.section(anchor), (page_name, alias)
    code, out = run(capsys, "docs", "topology#images")
    assert code == 0 and out.startswith("## Images and the registry proxy"), out[:200]


def test_mistaken_command_names_the_right_one(capsys):
    assert main(["record", "--help"]) == 2
    err = capsys.readouterr().err
    assert "mockyard mock new <name> --proxy <base-url>" in err
    assert "mockyard docs workflows/add-a-mock#a-record-through-the-proxy" in err


@pytest.mark.parametrize("argv, pointer", [
    (["--help"], "Start here: `mockyard docs workflows/start-here`"),
    (["mock", "--help"], "Start here: `mockyard docs workflows/add-a-mock`"),
    (["docs", "--help"], "Start here: `mockyard docs workflows/start-here`"),
])
def test_help_ends_with_the_start_here_pointer(capsys, argv, pointer):
    with pytest.raises(SystemExit):
        main(argv)
    out = capsys.readouterr().out.rstrip().splitlines()
    assert out[-1].startswith(pointer), out[-1]


# ------------------------------------------------------------------ large pages


def test_large_reference_page_prints_its_table_of_contents(capsys):
    code, out = run(capsys, "docs", "mocks")
    assert code == 0 and len(out) < 4000
    assert "mockyard docs mocks --full" in out
    assert "mockyard docs mocks#recordings-recordingsyaml" in out
    code, full = run(capsys, "docs", "mocks", "--full")
    assert code == 0 and full == REAL.render(REAL.find("mocks"))
    code, section = run(capsys, "docs", "mocks#faults")
    assert code == 0 and section.startswith("## Faults")
    code, out = run(capsys, "docs", "mocks", "--json")
    doc = json.loads(out)
    assert doc["toc_only"] and doc["toc"][0]["command"].startswith("mockyard docs mocks#")


def test_which_pages_are_large():
    large = {p.name for p in REAL.pages if REAL.is_large(p)}
    assert {"mocks", "topology"} <= large
    assert not any(n.startswith("workflows/") for n in large)  # workflows always print whole
    for p in REAL.pages:
        if p.name not in large:
            assert len(p.text.encode()) <= pages.LARGE_PAGE_BYTES or p.kind == "workflow"


def test_workflow_links_to_large_pages_name_a_section():
    """A workflow that sends the reader to a large page names the section."""
    large = {p.name for p in REAL.pages if REAL.is_large(p)}
    for name in REAL.names():
        if not name.startswith("workflows/"):
            continue
        text = REAL.render(REAL.find(name))
        for ref in re.findall(r"mockyard docs ([a-z][\w/-]*(?:#[\w-]+)?)", text):
            topic, _, anchor = ref.partition("#")
            assert topic not in large or anchor, f"{name}: `mockyard docs {ref}` has no section"


# ------------------------------------------------------------------ introductions, footer, --grep


def test_topology_toc_lists_the_example_first(capsys):
    code, out = run(capsys, "docs", "topology")
    rows = [ln for ln in out.splitlines() if ln.startswith("mockyard docs topology#")]
    assert code == 0 and rows[0].startswith("mockyard docs topology#example ")
    code, example = run(capsys, "docs", "topology#example")
    assert code == 0 and "kubeconfigs:" in example and "current_context:" in example


def test_toc_prints_the_introduction_in_whole_sentences(capsys):
    code, out = run(capsys, "docs", "topology")
    # the summary of the topic list stops at the colon; the table of contents does not
    assert "declares one Mockyard environment: its Kind clusters" in out
    assert "which hub services the other clusters can call." in out


def test_toc_cuts_a_long_introduction_at_a_paragraph(tmp_path, monkeypatch):
    root = tmp_path / "docs"
    write(root, "workflows/start-here.md", "# Start\n\nUse this.\n")
    long = " ".join(["A long sentence about the page."] * 80)
    write(root, "big.md", f"# Big\n\nFirst paragraph. It ends here.\n\n{long}\n\n## One\n\n"
          + "x\n" * (pages.LARGE_PAGE_BYTES // 2))
    docs = Docs(root)
    page = docs.find("big")
    toc = docs.render_toc(page)
    assert "First paragraph. It ends here.\n" in toc and "A long sentence" not in toc
    assert "the whole introduction: `mockyard docs big#big`" in toc


@pytest.mark.parametrize("name", [p.name for p in REAL.pages if REAL.is_large(p)])
def test_large_pages_keep_their_introduction_short_and_end_with_how_to_search(name):
    page = REAL.find(name)
    text, cut = REAL.intro_text(page)
    assert text and not cut, f"{name}: introduction over {pages.INTRO_MAX_BYTES} bytes"
    toc = REAL.render_toc(page).rstrip().splitlines()
    assert f"mockyard docs {name} --grep <pattern>" in toc[-1]
    assert f"mockyard docs {name} --full | grep <pattern>" in toc[-1]
    assert "mockyard docs search <words>" in toc[-1]


def test_title_anchor_prints_only_the_introduction(capsys):
    page = REAL.find("topology")
    title = page.sections[0].anchor
    code, out = run(capsys, "docs", f"topology#{title}")
    assert code == 0 and out.startswith("# Topology file")
    assert "## " not in out and len(out) < 2000
    assert out.rstrip().endswith("(introduction only; its table of contents: "
                                 "`mockyard docs topology`)")
    code, out = run(capsys, "docs", f"topology#{title}", "--json")
    doc = json.loads(out)
    assert doc["section"] == title and not doc["toc_only"]
    assert doc["lines"] == [1, page.section("example").start - 1]


def test_title_anchor_on_a_small_page(tree, capsys, monkeypatch):
    monkeypatch.setattr(pages, "docs_root", lambda: tree)
    code, out = run(capsys, "docs", "topology#topology")
    assert code == 0 and "## Keys" not in out and "A topology file declares" in out
    assert "(introduction only; the whole page: `mockyard docs topology`)" in out


def test_search_hit_in_an_introduction_names_the_intro_command(capsys):
    hits = REAL.search("declares one Mockyard environment")
    hit = next(h for h in hits if h["topic"] == "topology")
    title = REAL.find("topology").sections[0].anchor
    assert hit["intro"] and hit["command"] == f"mockyard docs topology#{title}"
    code, out = run(capsys, "docs", "search", "declares", "one", "Mockyard", "environment")
    assert code == 0 and f"topology#{title}  (line 3, introduction of " in out
    code, intro = run(capsys, "docs", f"topology#{title}")
    assert "declares one Mockyard environment" in intro and len(intro) < 2000


def test_toc_to_a_pipe_notes_it_is_not_the_page(capsys, monkeypatch):
    capsys.readouterr()
    assert main(["docs", "topology"]) == 0  # capsys's stdout is not a terminal
    err = capsys.readouterr().err
    assert "table of contents" in err and "mockyard docs topology --grep <pattern>" in err
    monkeypatch.setattr("mockyard.docs.cli._isatty", lambda stream: True)
    assert main(["docs", "topology"]) == 0
    assert capsys.readouterr().err == ""
    monkeypatch.undo()
    assert main(["docs", "topology", "--full"]) == 0  # the page itself: no note
    assert capsys.readouterr().err == ""
    assert main(["docs", "topology", "--json"]) == 0
    assert capsys.readouterr().err == ""


def test_grep_prints_matching_lines_under_their_section_command(capsys):
    code, out = run(capsys, "docs", "topology", "--grep", "KUBECONFIGS:")
    lines = out.splitlines()
    assert code == 0 and lines[0] == "mockyard docs topology#example  (Example)"
    n = REAL.find("topology").section("example").start
    assert re.match(r"  (\d+): kubeconfigs:$", lines[1])
    assert int(lines[1].split(":")[0]) > n
    assert re.match(r"\d+ matching lines? in \d+ sections?; ", lines[-1])
    # a regular expression; one that does not compile is plain text
    code, out = run(capsys, "docs", "topology", "--grep", r"node_port:\s+30080")
    assert code == 0 and "node_port: 30080" in out
    code, out = run(capsys, "docs", "topology", "--grep", "-f <file>")
    assert code == 0 and "topology#topology-file-mockyardyaml  (introduction)" in out
    code, out = run(capsys, "docs", "topology", "--grep", "(unbalanced")
    assert code == 1


def test_grep_takes_grep_s_ignore_case_flag(capsys):
    """pipelib: `docs topology --grep -i jenkins` was an argparse error."""
    code, out = run(capsys, "docs", "topology", "--grep", "-i", "jenkins")
    assert code == 0 and "mockyard docs topology#jenkins" in out


def test_grep_within_a_section_and_nothing_found(capsys):
    code, out = run(capsys, "docs", "topology#keys", "--grep", "kubeconfigs")
    assert code == 0
    assert all(ln.startswith(("mockyard docs topology#keys", "  ")) for ln in
               out.splitlines()[:-1])
    code, out = run(capsys, "docs", "topology", "--grep", "zz-no-such-text")
    assert code == 1 and "mockyard docs search <words>" in out
    code, out = run(capsys, "docs", "topology", "--grep", "kubeconfigs", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["ok"] and doc["count"] >= 1
    assert doc["sections"][0]["command"] == "mockyard docs topology#example"
    assert doc["sections"][0]["matches"][0]["line"] > 0
    code, out = run(capsys, "docs", "topology", "--grep", "zz-no-such-text", "--json")
    assert code == 1 and json.loads(out)["ok"] is False


def test_grep_without_a_topic_searches_every_page(capsys):
    capsys.readouterr()
    assert main(["docs", "--grep", "egress"]) == 0
    captured = capsys.readouterr()
    assert re.search(r"^\S+#\S+  \(line \d+, ", captured.out, re.M)
    assert "--grep needs a topic" in captured.err
