# The agent skill and `mockyard docs`

Mockyard's documentation reaches coding agents three ways, all from this `docs/` folder: the
`mockyard docs` command, the `mockyard` agent skill, and the skill's `references/` copy. There
is one source; everything else is generated from it.

## `mockyard docs`

```sh
mockyard docs                          # topics with a one-line summary, workflows first
mockyard docs topics                   # the same
mockyard docs workflows/start-here     # print a page (Markdown); `start-here` works too
mockyard docs topology#egress          # print one section (the heading's anchor)
mockyard docs topology --full          # a large page whole instead of its table of contents
mockyard docs topology --grep kubeconfigs   # matching lines, under the command for their section
mockyard docs search egress block      # sections containing the words: topic#section, line
mockyard docs --search egress block    # the same
mockyard docs --json ...               # the same as JSON
```

**Large pages.** A reference page over 24 KB (`topology`, `mocks`, `ghes`, `dev-bridge`,
`performance`, `FIDELITY`) prints its title, its introduction and a table of contents: each
section with the exact `mockyard docs <topic>#<anchor>` that prints it and its length in lines,
then how to search the page. `--full` prints the page. Agents read such pages in slices anyway
(`sed -n`, `head`), and above about 30 KB some harnesses move a command's output into a file
the agent may not be allowed to read; the table of contents turns the slice into one exact
command. Workflow pages always print whole, and link the sections of large pages they rely on.
Large pages keep their introduction short (it is printed whole, up to 1.6 KB) and put what a
reader needs first, such as a complete example, in the first section.

The title's anchor (`mockyard docs topology#topology-file-mockyardyaml`) prints only the
introduction, on any page; a search hit in an introduction names that command.

**Searching one page.** `mockyard docs <topic> --grep <pattern>` prints the page's lines
matching a case-insensitive regular expression (or plain text), code blocks included, grouped
under the command that prints each section, then a count; it exits 1 when nothing matches.
With `#<anchor>` it searches that section only. Piping the table of contents into `grep` finds
only headings, so when the output of a large page is not a terminal, a note on stderr says it
is the table of contents and names `--grep`.

**Names that are not topics.** Several words are a search (`mockyard docs mock capture`). A
name that clearly means a page prints that page with a note on stderr: `record`, `capture`,
`proxy` and `workflows/record` show `workflows/add-a-mock#a-record-through-the-proxy`;
`mock` the add-a-mock workflow; `workflows/<reference topic>` the topic; `debug`, `doctor`
the troubleshoot workflow; `test` the testing page (the full list: `ALIASES` in
`src/mockyard/docs/pages.py`). Anything else exits 2 and names the closest topics. A command
that is not one (`mockyard record`, `mockyard check`) exits 2 naming the command to use, and
`mockyard --help`, `mockyard mock --help` and `mockyard docs --help` end with the page to
start from.

Printed pages are the files unchanged except for links: a link to another page reads
`` (`mockyard docs <topic>`) ``, a link to anything else names the file in the Mockyard
repository. Line numbers in search hits are the page's own.

**Topics** are `docs/*.md` and `docs/workflows/*.md`. A page whose first line is
`<!-- mockyard-docs: internal -->` is not a topic (the plan, the skill plan, assumptions,
engineering notes: pages about building Mockyard). Pages in other folders
(`docs/poc-findings/`) are not topics either. A topic's summary is the first sentence of the
page's first paragraph, so start every page with a sentence that says what it is for.

**Packaging.** The wheel carries the emulators' package (`packages/emulators/`), `docs/` as `mockyard/_docs/` and the skill's `SKILL.md` as
`mockyard/_skill/SKILL.md` (hatchling `force-include` in `pyproject.toml`); an installed
Mockyard reads those, a source checkout or editable install reads the repository's `docs/`
and `skills/mockyard/SKILL.md`. The emulator image leaves `_docs/` and `_skill/` out, so a
docs-only change does not change its tag.

## The skill

`skills/mockyard/` is an [Agent Skills](https://agentskills.io/specification) folder:

| File | Source |
|---|---|
| `SKILL.md` | written by hand: what Mockyard is, the situation-to-workflow table, how to read a topic, the done-checks, the safety rules |
| `references/<topic>.md`, `references/index.md` | generated from `docs/` (every topic, same layout, so links between pages work); never edit them |

`scripts/sync_skill_docs.py` regenerates `references/`; a unit test fails when they are out of
date. They are committed so the folder works when copied straight from the repository.

## `mockyard skill install`

```sh
mockyard skill install --target claude              # .claude/skills/mockyard/ here
mockyard skill install --target pi --scope user     # ~/.pi/agent/skills/mockyard/
mockyard skill install --dir path/to/skills/mockyard
mockyard skill install --target opencode --json
```

It writes `SKILL.md` and `references/` generated from the docs of the installed version, plus
`.mockyard-skill.json` (version and file hashes). Re-running updates the folder in place and
prints what was added, updated or removed. It deletes only files of the skill it wrote before,
never anything outside the skill folder, and refuses a non-empty folder that holds no Mockyard
skill. Project scope writes below the current directory: run it from the repository root.

| `--target` | `--scope project` | `--scope user` | Evidence |
|---|---|---|---|
| `claude` (Claude Code) | `.claude/skills/mockyard/` | `~/.claude/skills/mockyard/` | Claude Code docs, "Choose where skills load" (code.claude.com/docs/en/skills): personal `~/.claude/skills/<skill-name>/SKILL.md`, project `.claude/skills/<skill-name>/SKILL.md`; `description` recommended, the opening `---` must be the first line |
| `pi` | `.pi/skills/mockyard/` | `$PI_CODING_AGENT_DIR/skills/mockyard/`, default `~/.pi/agent/skills/mockyard/` | pi 1.5.0 package: `dist/core/skills.js` loads `join(agentDir, "skills")` and `resolve(cwd, ".pi", "skills")`; `dist/config.js` `getAgentDir()` is `$PI_CODING_AGENT_DIR` or `~/.pi/agent`; `docs/skills.md`: a skill without `description` is not loaded. Checked: pi's own `loadSkills()` finds the installed skill in both folders, with no diagnostics |
| `opencode` | `.opencode/skills/mockyard/` | `~/.config/opencode/skills/mockyard/` | opencode docs (opencode.ai/docs/skills): global `~/.config/opencode/skills`, project `.opencode/skills`, searched from the current directory up to the project root; skills without a `description` are not advertised |

Not verified: the opencode paths were taken from its documentation only (opencode was not
installed here). pi and opencode also read `.agents/skills/` and Claude Code's
`.claude/skills/`; `--dir` writes anywhere else.
