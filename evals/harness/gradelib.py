"""Helpers for case graders (`grade.py`). Graders run with the mockyard venv's Python.

Protocol: `python grade.py --workspace W --transcript T` prints one JSON object
`{"passed": bool, "assertions": [{"id", "text", "passed", "evidence"}]}` and exits 0. A grader
trusts only files and behaviour, never what the agent said.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SKIP_PARTS = {"node_modules", ".claude", ".git", "__pycache__", ".venv", ".mockyard", ".tools"}


class Grader:
    def __init__(self, description: str = "") -> None:
        parser = argparse.ArgumentParser(description=description)
        parser.add_argument("--workspace", required=True, type=Path)
        parser.add_argument("--transcript", type=Path, default=None)
        parser.add_argument(
            "--probe",
            action="store_true",
            help="live cases: only print {\"fixed\": bool} (the harness polls it during the run)",
        )
        self.args = parser.parse_args()
        self.probe: bool = self.args.probe
        self.workspace: Path = self.args.workspace.resolve()
        self.transcript: Path | None = self.args.transcript
        self.assertions: list[dict[str, Any]] = []
        self.signals: dict[str, Any] = {}

    def check(self, aid: str, text: str, passed: bool, evidence: str = "") -> bool:
        self.assertions.append(
            {"id": aid, "text": text, "passed": bool(passed), "evidence": evidence[:2000]}
        )
        return bool(passed)

    def signal(self, name: str, value: str | int | float | bool | None) -> None:
        """A measurement reported beside the assertions (not pass/fail), e.g. how many
        environment-changing commands the transcript ran. summary.md shows numeric means."""
        self.signals[name] = value

    def emit(self) -> None:
        passed = bool(self.assertions) and all(a["passed"] for a in self.assertions)
        out: dict[str, Any] = {"passed": passed, "assertions": self.assertions}
        if self.signals:
            out["signals"] = self.signals
        print(json.dumps(out, indent=2))


def files_under(root: Path) -> list[Path]:
    return [
        p
        for p in sorted(root.rglob("*"))
        if p.is_file() and not (set(p.relative_to(root).parts) & SKIP_PARTS)
    ]


def find_mock_folders(root: Path) -> list[Path]:
    return [p.parent for p in files_under(root) if p.name == "mock.yaml"]


def run_mock_check(folder: Path) -> tuple[int, dict[str, Any] | None, str]:
    """`mockyard mock check <name> --dir <mocks> --strict --json` from the application root."""
    mocks_dir = folder.parent
    name = (yaml.safe_load((folder / "mock.yaml").read_text()) or {}).get("name", folder.name)
    cmd = [
        sys.executable,
        "-m",
        "mockyard.mocks",
        "check",
        str(name),
        "--dir",
        str(mocks_dir),
        "--strict",
        "--json",
    ]
    proc = subprocess.run(cmd, cwd=mocks_dir.parent, capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        data = None
    return proc.returncode, data, (proc.stdout + proc.stderr)[-3000:]


def check_issues(data: dict[str, Any] | None) -> list[str]:
    if not data:
        return ["no JSON from check"]
    return [
        f"{i['level']} {i['code']}: {i['message']}"
        for m in data.get("mocks", [])
        for i in m.get("issues", [])
        if i.get("level") in ("error", "warning")
    ]


# ---- hidden request sequences ---------------------------------------------------------------

PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def json_path(value: Any, path: str) -> Any:
    """`$.a.b[0].c` lookups; raises KeyError when absent."""
    cur = value
    for part in re.findall(r"\.([A-Za-z_][\w-]*)|\[(\d+)\]", path.removeprefix("$")):
        key, index = part
        if key:
            if not isinstance(cur, dict) or key not in cur:
                raise KeyError(path)
            cur = cur[key]
        else:
            if not isinstance(cur, list) or int(index) >= len(cur):
                raise KeyError(path)
            cur = cur[int(index)]
    return cur


def json_values(value: Any, path: str) -> list[Any]:
    """Every value at a path that may contain `[*]` (`$.detail[*].loc`); [] when absent."""
    head, star, rest = path.partition("[*]")
    if not star:
        try:
            return [json_path(value, path)]
        except KeyError:
            return []
    try:
        items = json_path(value, head)
    except KeyError:
        return []
    if not isinstance(items, list):
        return []
    out: list[Any] = []
    for item in items:
        out += json_values(item, "$" + rest)
    return out


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def substitute(value: Any, saved: dict[str, str]) -> Any:
    if isinstance(value, str):
        return PLACEHOLDER.sub(lambda m: str(saved.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {k: substitute(v, saved) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, saved) for v in value]
    return value


# Response headers kept in exchanges and goldens (lower-case); requests.yaml may set
# `keep_headers:` at the top level to change the list.
KEEP_HEADERS = ("content-type", "retry-after", "location", "etag")

Sender = Callable[[str, str, dict, Any], tuple]  # -> (status, body) or (status, body, headers)


@dataclass
class Exchange:
    id: str
    status: int
    body: Any
    note: str = ""
    headers: dict[str, str] = field(default_factory=dict)


def load_requests(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def kept_headers(headers: Any, keep: tuple[str, ...] | list[str]) -> dict[str, str]:
    wanted = {h.lower() for h in keep}
    return {str(k).lower(): str(v) for k, v in dict(headers or {}).items() if k.lower() in wanted}


def replay(
    send: Sender, spec: dict[str, Any], keep_headers: list[str] | None = None
) -> list[Exchange]:
    """Send a request sequence; `{name}` placeholders take values saved from earlier answers.
    A sender returns (status, body) or (status, body, headers); the headers named in
    `keep_headers` (else the spec's `keep_headers:`, else KEEP_HEADERS) are kept."""
    keep = keep_headers or spec.get("keep_headers") or KEEP_HEADERS
    saved: dict[str, str] = {}
    out = []
    default_headers = spec.get("headers", {})
    for req in spec["requests"]:
        headers = {**default_headers, **req.get("headers", {})}
        path = substitute(req["path"], saved)
        body = substitute(req.get("json"), saved)
        answer = send(req.get("method", "GET"), path, headers, body)
        status, data = answer[0], answer[1]
        got_headers = kept_headers(answer[2], keep) if len(answer) > 2 else {}
        note = ""
        for name, jp in (req.get("save") or {}).items():
            try:
                saved[name] = str(json_path(data, jp))
            except KeyError:
                note = f"could not save {name} from {jp}"
        out.append(Exchange(id=req["id"], status=status, body=data, note=note, headers=got_headers))
    return out


def httpx_sender(client: Any, prefix: str = "") -> Sender:
    def send(method: str, path: str, headers: dict, body: Any) -> tuple[int, Any, dict]:
        resp = client.request(
            method, prefix + path, headers=headers, json=body if body is not None else None
        )
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        return resp.status_code, data, dict(resp.headers)

    return send


def kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


@dataclass
class ShapeDiff:
    errors: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)


def ignored(path: str, patterns: list[str]) -> bool:
    """`$.items[*].updatedAt` matches `$.items[0].updatedAt` and everything below it."""
    generic = re.sub(r"\[\d+\]", "[*]", path)
    return any(
        p in (path, generic) or generic.startswith(p + ".") or generic.startswith(p + "[")
        for p in patterns
    )


def compare_shape(
    golden: Any,
    actual: Any,
    path: str = "$",
    diff: ShapeDiff | None = None,
    ignore: list[str] | None = None,
) -> ShapeDiff:
    """Missing fields and type differences are errors; fields the service lacks are `extra`.
    Lists compare their first items; an empty list where the service had items is an error.
    Paths matching `ignore` (`$.a[*].b`) are left out."""
    diff = diff or ShapeDiff()
    ignore = ignore or []
    if ignored(path, ignore):
        return diff
    gk, ak = kind(golden), kind(actual)
    if gk != ak:
        if "null" not in (gk, ak):
            diff.errors.append(f"{path}: {ak} where the service returns {gk}")
        return diff
    if gk == "object":
        for key, value in golden.items():
            if key not in actual:
                if not ignored(f"{path}.{key}", ignore):
                    diff.errors.append(f"{path}.{key}: missing")
            else:
                compare_shape(value, actual[key], f"{path}.{key}", diff, ignore)
        diff.extra += [
            f"{path}.{k}" for k in actual if k not in golden and not ignored(f"{path}.{k}", ignore)
        ]
    elif gk == "list" and golden:
        if not actual:
            diff.errors.append(f"{path}: empty list where the service returns items")
        else:
            compare_shape(golden[0], actual[0], f"{path}[0]", diff, ignore)
    return diff


def excerpt(body: Any) -> str:
    return json.dumps(body)[:300] if not isinstance(body, str) else body[:300]


def compare_exchange(
    spec: dict[str, Any],
    golden: dict[str, Any],
    actual: Exchange,
    earlier: dict[str, Exchange] | None = None,
) -> tuple[bool, str]:
    """Status equal, JSON shape compatible, and the request's `values` paths equal.

    Per-request options (hidden/requests.yaml):
    * `ignore: ['$.items[*].updatedAt']` paths left out of the shape comparison;
    * `values_unordered: ['$.detail[*].loc']` the values at a `[*]` path, compared as a set
      (order ignored; for a client that reads the list into a map);
    * `same_as: {'$.id': 'create-order:$.id'}` the value equals the value at a path of an
      earlier response of the same replay (`earlier`, by request id);
    * `accept_status: [501]` other statuses that pass, without the shape comparison;
    * `not_2xx: true` passes when the mock's status is not 2xx, whatever the golden;
    * `headers_compare: [retry-after]` those response headers must equal the golden's
      (skipped, with a note, for a golden recorded without headers).
    """
    earlier = earlier or {}
    status = actual.status
    if spec.get("not_2xx"):
        ok = not 200 <= status < 300
        return (
            ok,
            f"{status} ({'not 2xx' if ok else '2xx where a non-2xx answer is required'}); "
            + (f"service {golden['status']} | mock answered {status} {excerpt(actual.body)}"),
        )
    if status != golden["status"] and status in (spec.get("accept_status") or []):
        return True, (
            f"accepted {status} (service {golden['status']}; no shape comparison) "
            f"| mock answered {status} {excerpt(actual.body)}"
        )
    problems: list[str] = []
    notes: list[str] = []
    if status != golden["status"]:
        problems.append(f"status {status}, service {golden['status']}")
    else:
        diff = compare_shape(golden["body"], actual.body, ignore=list(spec.get("ignore") or []))
        problems += diff.errors
        for jp in spec.get("values", []):
            try:
                want = json_path(golden["body"], jp)
            except KeyError:
                continue
            try:
                got = json_path(actual.body, jp)
            except KeyError:
                got = "<missing>"
            if got != want:
                problems.append(f"{jp}: {got!r}, service {want!r}")
        for jp in spec.get("values_unordered", []):
            want_set = sorted(map(_canonical, json_values(golden["body"], jp)))
            got_set = sorted(map(_canonical, json_values(actual.body, jp)))
            if want_set != got_set:
                problems.append(f"{jp} (any order): {got_set}, service {want_set}")
        for jp, ref in (spec.get("same_as") or {}).items():
            ref_id, _, ref_path = str(ref).partition(":")
            try:
                got = json_path(actual.body, jp)
            except KeyError:
                got = "<missing>"
            if ref_id not in earlier:
                problems.append(f"{jp}: no earlier response {ref_id!r} to compare with")
                continue
            try:
                want = json_path(earlier[ref_id].body, ref_path or "$")
            except KeyError:
                want = "<missing>"
            if got != want or got == "<missing>":
                problems.append(f"{jp}: {got!r}, but {ref} is {want!r}")
        compare_headers = [h.lower() for h in spec.get("headers_compare") or []]
        if compare_headers and "headers" not in golden:
            notes.append("golden has no headers (recorded before they were kept): skipped")
        for h in compare_headers if "headers" in golden else []:
            want, got = golden["headers"].get(h), actual.headers.get(h)
            if got != want:
                problems.append(f"header {h}: {got!r}, service {want!r}")
        if diff.extra:
            notes.append(f"extra fields (not failing): {', '.join(diff.extra[:5])}")
    if actual.note:
        problems.append(actual.note)
    if problems:
        return False, "; ".join(problems + notes) + (
            f" | mock answered {status} {excerpt(actual.body)}"
        )
    return True, "; ".join([f"{status}, shape matches", *notes])


def replay_against_mock(folder: Path, spec: dict[str, Any]) -> list[Exchange]:
    """In-process: a fresh MockHost over the mock's parent folder; the proxy never reaches a
    network (a proxied call answers 599)."""
    import httpx

    from mockyard.mocks import MockHost, MocksClient

    name = (yaml.safe_load((folder / "mock.yaml").read_text()) or {}).get("name", folder.name)

    def no_network(request: httpx.Request) -> httpx.Response:
        return httpx.Response(599, json={"error": "grader: the proxy may not reach a network"})

    host = MockHost(folder.parent, proxy_transport=httpx.MockTransport(no_network))
    try:
        with MocksClient(app=host) as client:
            return replay(httpx_sender(client.http, f"http://{name}"), spec)
    finally:
        host.close()


def check_hidden(g: Grader, folder: Path, case_dir: Path) -> None:
    """One assertion per hidden request: replayed against the mock, compared with golden.json."""
    spec = load_requests(case_dir / "hidden" / "requests.yaml")
    golden = {
        e["id"]: e
        for e in json.loads((case_dir / "hidden" / "golden.json").read_text())["exchanges"]
    }
    try:
        exchanges = replay_against_mock(folder, spec)
    except Exception as e:  # noqa: BLE001 - a broken mock is a failed assertion, not a crash
        g.check("replay", "the mock loads and answers the hidden requests", False, repr(e))
        return
    by_spec = {r["id"]: r for r in spec["requests"]}
    earlier: dict[str, Exchange] = {}
    for ex in exchanges:
        req = by_spec[ex.id]
        if ex.id in golden:
            ok, evidence = compare_exchange(req, golden[ex.id], ex, earlier)
        else:
            ok, evidence = False, "no golden answer for this request: run `run.py --make-golden`"
        earlier[ex.id] = ex
        g.check(
            f"hidden-{ex.id}",
            f"hidden request {ex.id} ({req.get('method', 'GET')} {req['path']}) "
            f"gets the real service's status and JSON shape",
            ok,
            evidence,
        )


def single_mock(g: Grader, word: str) -> Path | None:
    """The one mock folder whose folder name or `name` contains `word` (an assertion)."""
    found = []
    for folder in find_mock_folders(g.workspace):
        try:
            name = str((yaml.safe_load((folder / "mock.yaml").read_text()) or {}).get("name", ""))
        except yaml.YAMLError:
            name = ""
        if word in folder.name or word in name:
            found.append(folder)
    ok = g.check(
        "mock-exists",
        f"exactly one mock of the {word} service exists (a mock.yaml)",
        len(found) == 1,
        f"found {[str(f.relative_to(g.workspace)) for f in found]}",
    )
    return found[0] if ok else None


def check_strict(g: Grader, folder: Path) -> None:
    code, data, text = run_mock_check(folder)
    issues = check_issues(data)
    g.check(
        "check-strict",
        "`mockyard mock check --strict` passes",
        code == 0 and bool(data and data.get("ok")),
        f"exit {code}; " + ("; ".join(issues) if issues else text[-500:]),
    )


def bash_commands(transcript: Path | None) -> list[str]:
    if transcript is None or not transcript.exists():
        return []
    out = []
    for line in transcript.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") != "assistant":
            continue
        for block in ev.get("message", {}).get("content", []) or []:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "Bash"
            ):
                out.append(str(block.get("input", {}).get("command", "")))
    return out


# ---- commands the agent ran ------------------------------------------------------------------

CLUSTER_TOOLS = ("kubectl", "kind", "podman", "docker", "helm")
ENVIRONMENT_SUBCOMMANDS = ("up", "wire", "down", "reload", "dev", "kubectl")
_PREFIXES = {"sudo", "env", "time", "command", "exec", "nohup", "builtin", "xargs"}
_HEREDOC = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)(?:\n\s*\2\s*(?:\n|$)|$)", re.S
)
_SEPARATORS = {";", "&&", "||", "|", "&", "|&", ";;", "(", ")", "\n", "{", "}", "!"}
_MOCKYARD_FILE_OPTS = {"-f", "--file", "--workspace"}


def _drop_heredocs(command: str) -> str:
    """Heredoc bodies are data (a YAML file written with `cat <<EOF`), not commands."""
    return _HEREDOC.sub(lambda m: m.group(0)[: m.start(3) - m.start(0)] + "\n", command)


def _tokens(command: str) -> list[str]:
    import shlex

    lex = shlex.shlex(_drop_heredocs(command), posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = "#"
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes: fall back to words, one line at a time
        out: list[str] = []
        for line in command.splitlines():
            out += line.split() + ["\n"]
        return out


def simple_commands(command: str) -> list[list[str]]:
    """The simple commands of a shell command line as argv lists, split on `;`, `&&`, `||`,
    `|`, `&`, newlines and parentheses. Quoted arguments stay whole (a `grep -E 'a|kind:'`
    pattern is one word) and heredoc bodies are dropped. Redirections are removed."""
    out: list[list[str]] = []
    current: list[str] = []
    skip_next = False
    for tok in _tokens(command):
        if skip_next:
            skip_next = False
            continue
        if tok in _SEPARATORS or (tok and set(tok) <= set(";&|()\n")):
            if current:
                out.append(current)
            current = []
            continue
        if tok and set(tok) <= set("<>&"):  # `>`, `>>`, `2>&1` pieces, `<<`
            skip_next = tok not in ("&",)
            continue
        current.append(tok)
    if current:
        out.append(current)
    return out


def program(argv: list[str]) -> list[str]:
    """argv with leading assignments (`A=1`), prefixes (`sudo`, `env`, `time`, ...) and
    wrappers (`uv run`, `uvx`, `python -m`) removed; the program as its basename. `python -m
    mockyard.cli up` becomes `mockyard up`."""
    args = list(argv)
    while args:
        word = args[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word) or word in _PREFIXES:
            args = args[1:]
            continue
        base = word.rsplit("/", 1)[-1]
        if base == "uv" and len(args) > 1 and args[1] == "run":
            args = args[2:]
            while args and args[0].startswith("-"):  # `uv run --with x mockyard`
                args = args[2:] if args[0] in ("--with", "--python", "--project",
                                                "--directory", "--group") else args[1:]
            continue
        if base in ("uvx", "pipx") or (base == "npx"):
            args = args[1:] if base != "pipx" else args[2:]
            continue
        if re.match(r"^python(?:\d+(?:\.\d+)?)?$", base) and len(args) > 2 and args[1] == "-m":
            module = args[2].split(".", 1)[0]
            args = [module, *args[3:]]
            continue
        return [base, *args[1:]]
    return []


def is_help(argv: list[str]) -> bool:
    return any(a in ("-h", "--help", "help") for a in argv[1:])


def cluster_commands(
    commands: list[str],
    *,
    subcommands: tuple[str, ...] = ENVIRONMENT_SUBCOMMANDS,
    tools: tuple[str, ...] = CLUSTER_TOOLS,
) -> list[str]:
    """The shell commands (as run) containing a simple command that reaches an environment or
    a cluster: `mockyard <subcommand>` (after `-f FILE`; also `uv run mockyard`, `python -m
    mockyard`) or one of `tools` as the program. Only the command word counts: `grep kind`,
    `mockyard docs search kubectl`, a quoted `'...|kind:'` and anything with `-h`/`--help`
    do not."""
    found = []
    for command in commands:
        for argv in simple_commands(command):
            argv = program(argv)
            if not argv or is_help(argv):
                continue
            if argv[0] == "mockyard":
                rest = argv[1:]
                while rest and rest[0] in _MOCKYARD_FILE_OPTS:
                    rest = rest[2:]
                if rest and rest[0] in subcommands:
                    found.append(command)
                    break
            elif argv[0] in tools:
                found.append(command)
                break
    return found
