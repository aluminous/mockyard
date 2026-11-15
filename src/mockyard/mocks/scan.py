"""``mockyard mock scan``: propose ``client_calls`` entries from an application's source.

A line-oriented heuristic, not a parser. It recognises common HTTP clients (Python requests,
httpx, aiohttp, urllib; JS/TS fetch and axios; Go net/http and resty-style clients; Java/Kotlin
RestTemplate, WebClient, OkHttp and java.net.http), extracts the method and the first URL
argument, and turns f-strings, template literals, concatenation and printf-style formats into
``{param}`` templates. Every proposal carries a confidence and the reason; anything it cannot
resolve is listed as such. The author must verify each entry by reading the code.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mockyard.mocks.spec import MockConfig, MockSpecError, normalize_template

LANGUAGES = {
    ".py": "python",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js",
    ".go": "go",
    ".java": "java", ".kt": "java", ".kts": "java",
}
TEXT_SUFFIXES = {
    *LANGUAGES, ".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".properties", ".tf", ".md", ".txt", ".sh",
}
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
    "target", "vendor", ".mockyard", ".tools", ".tox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", "coverage", ".next",
}
LIMITS = [
    "SDK or generated clients (OpenAPI/gRPC generators, internal wrapper libraries) are not "
    "recognised: open the files listed under 'mentions' and follow the wrappers.",
    "URLs built in another function, file or configuration show up as unresolved (path null).",
    "Only the first 4 lines of a call are read; methods chosen at runtime are not resolved.",
    "The scan cannot tell which service a call goes to: calls to other services are included.",
    "Path parameter names are guessed from the expression; rename them to match the service.",
]
_LEVELS = ("low", "medium", "high")
_HTTP_IMPORT = {
    "python": re.compile(
        r"^\s*(?:import|from)\s+(requests|httpx|aiohttp|urllib3|urllib)\b", re.M
    ),
    "js": re.compile(
        r"""(?:require\(|from\s+)["'](axios|node-fetch|ky|got|undici)["']|\bfetch\("""
    ),
    "go": re.compile(r'"net/http"|"github\.com/go-resty/resty'),
    "java": re.compile(
        r"import\s+(?:org\.springframework\.web\.(?:client|reactive)|okhttp3|java\.net\.http)"
    ),
}
_KNOWN_RECEIVER = re.compile(
    r"^(requests|httpx|aiohttp|urllib3|axios|http|resty|restTemplate|webClient)$", re.I
)
_CLIENTISH = re.compile(r"client|session|http|api|rest|axios|request|\bc$|\bs$", re.I)
_VERBS = "get|post|put|patch|delete|head|options"


@dataclass
class Proposal:
    method: str | None
    path: str | None
    source: str
    confidence: str
    reason: str
    code: str
    language: str
    notes: list[str] = field(default_factory=list)

    def entry(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "source": self.source,
                "note": f"scan ({self.confidence}): {self.reason}; verify"}


# --------------------------------------------------------------------------- expressions

_STRING = re.compile(
    r"""(?P<prefix>[fFrRbBuU]{0,2})(?P<q>\"\"\"|'''|"|'|`)(?P<body>(?:\\.|(?!(?P=q)).)*)(?P=q)""",
    re.S,
)
_WRAPPERS = re.compile(
    r"^(?:fmt\.Sprintf|fmt\.Sprint|String\.format|URI\.create|URI|new\s+URL|URL|"
    r"UriComponentsBuilder\.fromUriString|url\.Parse|java\.net\.URI\.create|"
    r"url|uri|buildUrl|buildUri|urlOf)\s*\("
)
_CONSTANT = re.compile(
    # Kotlin `const val X = "..."` (top level or companion object), Java `static final String`
    r"""(?:\bconst\s+val\s+([A-Za-z_]\w*)\s*(?::\s*String\s*)?|"""
    r"""\bstatic\s+final\s+String\s+([A-Za-z_]\w*)\s*)=\s*"([^"\\$]*)\"""",
)


def string_constants(text: str) -> dict[str, str]:
    """Plain string constants a file declares (no templates in their values)."""
    return {m.group(1) or m.group(2): m.group(3) for m in _CONSTANT.finditer(text)}


def _param_name(expr: str) -> str:
    keys = re.findall(r"""\[\s*["'](\w+)["']\s*\]""", expr)
    if keys:
        return keys[-1]
    idents = [i for i in re.findall(r"[A-Za-z_]\w*", expr)
              if i not in ("str", "quote", "encodeURIComponent", "String", "self", "this", "it")]
    return idents[-1] if idents else "param"


def _convert_literal(
    prefix: str, quote: str, body: str, language: str, consts: dict[str, str] | None = None
) -> str:
    out = body
    if language == "java" and consts:  # `$BASE` / `${BASE}` of a same-file constant
        out = re.sub(r"\$\{\s*([A-Za-z_]\w*)\s*\}|\$([A-Za-z_]\w*)",
                     lambda m: consts.get(m.group(1) or m.group(2), m.group(0)), out)
    if "f" in prefix.lower():  # Python f-string
        out = re.sub(r"\{([^{}]+)\}", lambda m: "{" + _param_name(m.group(1).split("!")[0]
                                                               .split(":")[0]) + "}", out)
    if quote == "`" and language == "js" or language == "java":
        out = re.sub(r"\$\{([^{}]+)\}", lambda m: "{" + _param_name(m.group(1)) + "}", out)
    if language == "java":
        out = re.sub(r"\$([A-Za-z_]\w*)", r"{\1}", out)
    out = re.sub(r"%[-+0-9.]*[sdvqxf]", "{param}", out)
    out = out.replace("{}", "{param}")
    return out


def _split_args(text: str) -> list[str]:
    """Top-level comma split of an argument list (strings and brackets respected)."""
    args, depth, cur, i = [], 0, "", 0
    while i < len(text):
        sm = _STRING.match(text, i) if text[i] in "\"'`" else None
        if sm:
            cur += sm.group(0)
            i = sm.end()
            continue
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            args.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    if cur.strip():
        args.append(cur.strip())
    return args


def first_argument(
    text: str, start: int, language: str, consts: dict[str, str] | None = None
) -> tuple[str | None, list[str]]:
    """Template of the expression starting at ``text[start]`` (up to a top-level ``,``/``)``).
    ``consts``: string constants of the file, substituted where they are used."""
    notes: list[str] = []
    parts: list[str] = []
    i = start
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\n":
            i += 1
        m = _STRING.match(text, i)
        if m and len(m.group("prefix")) <= 2:
            literal = _convert_literal(m.group("prefix"), m.group("q"), m.group("body"),
                                       language, consts)
            if consts and literal != _convert_literal(m.group("prefix"), m.group("q"),
                                                      m.group("body"), language):
                notes.append("constant(s) of the same file substituted")
            parts.append(literal)
            i = m.end()
        else:
            j, depth = i, 0
            while j < n:
                ch = text[j]
                sm = _STRING.match(text, j) if ch in "\"'`" else None
                if sm:
                    j = sm.end()
                    continue
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and ch in ",+;\n":
                    break
                j += 1
            expr = text[i:j].strip()
            if not expr:
                break
            if consts and expr in consts:
                parts.append(consts[expr])
                notes.append(f"constant {expr} of the same file substituted")
                i = j
                while i < n and text[i] in " \t":
                    i += 1
                if i < n and text[i] == "+":
                    i += 1
                    continue
                break
            wrapped = _WRAPPERS.match(expr)
            if wrapped:
                inner, inner_notes = first_argument(expr, wrapped.end(), language, consts)
                if inner is not None:
                    if "{param}" in inner and expr.startswith(("fmt.Sprintf", "String.format")):
                        for arg in _split_args(expr[wrapped.end():].rstrip(")"))[1:]:
                            inner = inner.replace("{param}", "{" + _param_name(arg) + "}", 1)
                    parts.append(inner)
                    notes += inner_notes
                    notes.append(f"unwrapped {expr.split('(')[0]}()")
                    i = j
                    continue
            parts.append("{" + _param_name(expr) + "}")
            i = j
        while i < n and text[i] in " \t":
            i += 1
        if i < n and text[i] == "+":
            i += 1
            continue
        if language == "python" and i < n and _STRING.match(text, i):
            continue  # implicit concatenation
        break
    if not parts:
        return None, notes
    return "".join(parts), notes


def to_path(template: str | None) -> tuple[str | None, list[str]]:
    """Strip origin/base/query from a URL template; None when no path is recognisable."""
    notes: list[str] = []
    if template is None:
        return None, ["URL expression not recognised"]
    url = template
    m = re.match(r"^https?://([^/]+)", url)
    if m:
        notes.append(f"absolute URL to {m.group(1)}")
        url = url[m.end():] or "/"
    lead = re.match(r"^\{(\w+)\}(?=/)", url)
    if lead:
        notes.append(f"base URL from {lead.group(1)}")
        url = url[lead.end():]
    if "?" in url:
        url = url.split("?", 1)[0]
        notes.append("query string dropped")
    if re.fullmatch(r"\{\w+\}", url):
        return None, notes + [f"the whole URL is the variable {url[1:-1]}: built elsewhere"]
    if not url.startswith("/"):
        if "/" not in url:
            return None, notes + ["no path in the argument"]
        notes.append("relative path (base URL configured on the client)")
        url = "/" + url
    return url, notes


# ------------------------------------------------------------------------------ patterns

@dataclass
class _Rule:
    regex: re.Pattern[str]
    language: str
    kind: str  # "verb" (method from group 'verb'), "lit" (method literal arg), custom


_RULES = [
    # Python: requests/httpx/aiohttp/clients: <recv>.get("/x")
    _Rule(re.compile(rf"(?P<recv>[A-Za-z_][\w.]*(?:\(\))?)\.(?P<verb>{_VERBS})\("), "python",
          "verb"),
    _Rule(re.compile(r"(?P<recv>[A-Za-z_][\w.]*)\.(?:request|stream|build_request)\(\s*"
                     r"[\"'](?P<lit>[A-Za-z]+)[\"']\s*,"), "python", "lit"),
    _Rule(re.compile(r"\b(?:urllib\.request\.)?(?P<recv>Request|urlopen)\("), "python", "urllib"),
    # JS/TS
    _Rule(re.compile(r"\b(?P<recv>fetch)\("), "js", "fetch"),
    _Rule(re.compile(rf"(?P<recv>[A-Za-z_$][\w.$]*)\.(?P<verb>{_VERBS})\("), "js", "verb"),
    # Go
    _Rule(re.compile(r"\b(?P<recv>http)\.(?P<verb>Get|Post|Head|PostForm)\("), "go", "verb"),
    _Rule(re.compile(r"\bhttp\.NewRequest(?:WithContext)?\("), "go", "newrequest"),
    _Rule(re.compile(r"(?P<recv>[A-Za-z_][\w.]*(?:\(\))?)\.(?P<verb>Get|Post|Put|Patch|Delete"
                     r"|Head)\("), "go", "verb"),
    # Java / Kotlin
    _Rule(re.compile(r"(?P<recv>[A-Za-z_][\w.]*)\.(?P<verb>get|post|put|patch|delete)"
                     r"For(?:Object|Entity|Location)\("), "java", "verb"),
    _Rule(re.compile(r"\.(?P<verb>get|post|put|patch|delete)\(\)\s*\.uri\("), "java", "webclient"),
    _Rule(re.compile(r"(?P<recv>[A-Za-z_][\w.]*)\.exchange\("), "java", "exchange"),
    _Rule(re.compile(r"(?:(?P<recv>[A-Za-z_]\w*(?:\(\))?))?\.url\("), "java", "okhttp"),
    _Rule(re.compile(r"\bURI\.create\("), "java", "javanet"),
]


def _lower(level: str, steps: int = 1) -> str:
    return _LEVELS[max(0, _LEVELS.index(level) - steps)]


def _method_nearby(text: str, language: str, kind: str) -> str | None:
    if kind in ("fetch", "urllib"):
        m = re.search(r"""method\s*[:=]\s*["'`](\w+)["'`]""", text)
        return m.group(1).upper() if m else "GET"
    if kind == "exchange":
        m = re.search(r"HttpMethod\.(\w+)", text)
        return m.group(1).upper() if m else None
    if kind == "okhttp":
        m = re.search(r"\.(post|put|patch|delete|get|head)\(", text[text.find(".url(") + 5:])
        return m.group(1).upper() if m else "GET"
    if kind == "javanet":
        m = re.search(r"\.(POST|PUT|DELETE|GET|HEAD)\(|\.method\(\s*\"(\w+)\"", text)
        return (m.group(1) or m.group(2)).upper() if m else "GET"
    return None


def _scan_file(
    path: Path, rel: str, language: str, focus: list[str], local: str
) -> list[Proposal]:
    """``rel`` is reported; ``local`` (relative to the scan root) decides test-ness."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    imports_http = bool(_HTTP_IMPORT[language].search(text))
    in_test = bool(re.search(r"(^|/)(tests?|__tests__|spec)(/|$)|(^|/)test_|_test\.|\.test\.|"
                             r"\.spec\.|Test\.(java|kt)$", local))
    mentions_focus = not focus or any(f.lower() in text.lower() for f in focus)
    consts = string_constants(text) if language == "java" else {}
    mock_server = in_test and "MockWebServer" in text
    out: list[Proposal] = []
    seen: set[tuple[int, int]] = set()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("#", "//", "*", "/*")):
            continue
        window = "\n".join(lines[idx: idx + 4])
        for rule in _RULES:
            if rule.language != language:
                continue
            for m in rule.regex.finditer(window):
                if m.start() >= len(line):  # calls starting on later lines: their own turn
                    break
                key = (idx, m.end())
                if key in seen:
                    continue
                seen.add(key)
                if mock_server and rule.kind == "okhttp" and m.group("recv") and \
                        not m.group("recv").endswith("()"):
                    continue  # `server.url("/")`: the test's own MockWebServer, not a call
                proposal = _proposal(rule, m, window, language, imports_http, consts)
                if proposal is None:
                    continue
                method, raw_path, confidence, reason, notes = proposal
                if in_test:
                    confidence = _lower(confidence)
                    notes.append("in a test file: may call the application itself")
                if not mentions_focus:
                    confidence = _lower(confidence)
                    notes.append(f"file does not mention {' / '.join(focus)}")
                out.append(Proposal(method, raw_path, f"{rel}:{idx + 1}", confidence, reason,
                                    stripped[:160], language, notes))
    return out


def _proposal(
    rule: _Rule, m: re.Match[str], window: str, language: str, imports_http: bool,
    consts: dict[str, str] | None = None,
) -> tuple[str | None, str | None, str, str, list[str]] | None:
    recv = (m.groupdict().get("recv") or "").removesuffix("()")
    arg_text = window[m.end():]  # the window starts with the matched line
    kind = rule.kind
    method: str | None
    if kind == "verb":
        method = m.group("verb").upper()
    elif kind == "lit":
        method = m.group("lit").upper()
    elif kind == "newrequest":
        mm = re.match(r"\s*(?:\w+\s*,\s*)?(?:\"(\w+)\"|http\.Method(\w+))\s*,", arg_text)
        if not mm:
            return None
        method = (mm.group(1) or mm.group(2)).upper()
        arg_text = arg_text[mm.end():]
    elif kind == "webclient":
        method = m.group("verb").upper()
    else:
        method = _method_nearby(window, language, kind)
    template, arg_notes = first_argument(arg_text, 0, language, consts)
    path, path_notes = to_path(template)
    notes = arg_notes + path_notes
    looks_like_url = template is not None and (
        "/" in template or template.startswith("{") and template.endswith("}")
    )
    if not looks_like_url:
        return None  # dict.get("key"), map lookups, ...
    if template is not None and re.fullmatch(r"\{\w+\}", template) and kind == "verb" and (
        not _KNOWN_RECEIVER.match(recv.split(".")[-1]) and not _CLIENTISH.search(recv)
    ):
        return None  # x.get(var) on a non-client receiver: too weak to report
    known = bool(_KNOWN_RECEIVER.match(recv.split(".")[-1])) or kind in (
        "fetch", "newrequest", "webclient", "urllib", "lit", "javanet", "okhttp", "exchange"
    ) or (kind == "verb" and language == "java")
    clientish = bool(_CLIENTISH.search(recv))
    label = {
        "lit": f"{recv}.request(\"{method}\")",
        "urllib": f"urllib {recv}()",
        "fetch": "fetch()",
        "newrequest": "http.NewRequest()",
        "webclient": f"WebClient .{(method or '').lower()}().uri()",
        "exchange": f"{recv}.exchange()",
        "okhttp": "OkHttp Request.Builder().url()",
        "javanet": "java.net.http URI.create()",
    }.get(kind) or f"{recv}.{m.groupdict().get('verb')}()"
    if known:
        confidence, reason = "high", f"{label}: HTTP client call"
    elif clientish and imports_http:
        confidence, reason = "high", f"{label} in a file that imports an HTTP client"
    elif clientish or imports_http:
        confidence, reason = "medium", f"{label}: receiver looks like an HTTP client"
    else:
        confidence, reason = "low", f"{label}: generic .{method.lower() if method else ''}() call"
    if path is None:
        confidence = "low"
        reason += "; path unresolved"
    elif "{" in path:
        reason += "; path template built from variables"
    else:
        reason += "; literal path"
    if method is None:
        confidence = _lower(confidence)
        notes.append("method not found near the call")
    return method, path, confidence, reason, notes


# ------------------------------------------------------------------------------ scanning


def _walk(root: Path) -> list[Path]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if (here / "mock.yaml").is_file():  # never scan mocks themselves
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        files += [here / f for f in sorted(filenames)]
    return files


def scan(
    root: Path,
    *,
    name: str | None = None,
    hints: list[str] | None = None,
    relative_to: Path | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    if not root.exists():
        raise MockSpecError(f"{root} does not exist; pass the application's source directory")
    base = (relative_to or Path.cwd()).resolve()
    focus = [f for f in [name, *(hints or [])] if f]
    files = [root] if root.is_file() else _walk(root)
    proposals: list[Proposal] = []
    mentions: list[dict[str, Any]] = []
    scanned = 0

    def rel(p: Path) -> str:
        try:
            return p.relative_to(base).as_posix()
        except ValueError:
            return p.as_posix()

    for path in files:
        suffix = path.suffix.lower() if path.suffix else path.name.lower()
        language = LANGUAGES.get(suffix)
        if language:
            scanned += 1
            local = path.relative_to(root).as_posix() if path != root else path.name
            proposals += _scan_file(path, rel(path), language, focus, local)
        if focus and (suffix in TEXT_SUFFIXES or path.name.startswith((".env", "Dockerfile"))):
            try:
                text_lines = path.read_text(errors="replace").splitlines()
            except OSError:
                continue
            hits = [i + 1 for i, t in enumerate(text_lines)
                    if any(f.lower() in t.lower() for f in focus)]
            if hits:
                mentions.append({"file": rel(path), "lines": hits[:20]})
    order = {"high": 0, "medium": 1, "low": 2}
    proposals.sort(key=lambda p: (p.path is None, order[p.confidence], p.source))
    resolved = [p for p in proposals if p.path and p.method]
    unique: dict[tuple[str, str, str], Proposal] = {}
    for p in resolved:
        unique.setdefault((p.method or "", normalize_template(p.path or "/"), p.source), p)
    found = list(unique.values())
    unresolved = [p for p in proposals if not (p.path and p.method)]
    with_calls = {p.source.rsplit(":", 1)[0] for p in proposals}
    silent = [m["file"] for m in mentions if m["file"] not in with_calls
              and Path(m["file"]).suffix.lower() in LANGUAGES]
    # the SDK caveat only when it may explain something: nothing found, or source files that
    # mention the service but hold no call the scan recognised
    limits = [x for x in LIMITS if not x.startswith("SDK") or not found or silent]
    return {
        "ok": True,
        "root": rel(root),
        "files_scanned": scanned,
        "focus": focus,
        "proposals": [asdict(p) for p in found],
        "unresolved": [asdict(p) for p in unresolved],
        "mentions": mentions,
        "cannot_see": limits,
    }


# ------------------------------------------------------------------------------ --write


def merge_into(folder: Path, proposals: list[dict[str, Any]]) -> dict[str, Any]:
    """Add proposals not already in ``client_calls`` (method + path template), keeping every
    hand-written entry and the file's comments."""
    entries = [{"method": p["method"], "path": p["path"], "source": p["source"],
                "note": f"scan ({p['confidence']}): {p['reason']}; verify"} for p in proposals]
    return add_client_calls(folder, entries)


def add_client_calls(folder: Path, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Add ``client_calls`` entries whose method + path template is not listed yet, keeping
    every existing entry and the file's comments."""
    config = MockConfig.load(folder)
    have = {(c.method, normalize_template(c.path)) for c in config.client_calls}
    new = []
    for e in entries:
        key = (e["method"], normalize_template(e["path"]))
        if key not in have:
            have.add(key)
            new.append(e)
    yaml_path = folder / "mock.yaml"
    text = yaml_path.read_text()
    if not new:
        return {"added": [], "changed": False, "comments_kept": True}
    new_text = _insert_calls(text, new)
    kept = True
    try:
        reparsed = MockConfig.parse(yaml.safe_load(new_text), where="mock.yaml",
                                    folder_name=folder.name)
        ok = len(reparsed.client_calls) == len(config.client_calls) + len(new)
    except (MockSpecError, yaml.YAMLError, AttributeError):
        ok = False
    if not ok:  # unusual layout (e.g. a non-empty flow list): plain dump, comments lost
        raw = yaml.safe_load(text)
        raw["client_calls"] = list(raw.get("client_calls") or []) + new
        new_text = yaml.safe_dump(raw, sort_keys=False)
        kept = False
    yaml_path.write_text(new_text)
    return {"added": new, "changed": True, "comments_kept": kept}


def _flow(entry: dict[str, Any]) -> str:
    return yaml.safe_dump(entry, default_flow_style=True, width=10_000, sort_keys=False).strip()


def _insert_calls(text: str, entries: list[dict[str, Any]]) -> str:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    header = next((i for i, ln in enumerate(lines) if re.match(r"^client_calls\s*:", ln)), None)
    if header is None:
        return "".join(lines) + "client_calls:\n" + "".join(f"  - {_flow(e)}\n" for e in entries)
    rest = lines[header].split(":", 1)[1].split("#", 1)[0].strip()
    if rest == "[]":
        comment = lines[header].split("#", 1)[1] if "#" in lines[header] else None
        lines[header] = "client_calls:" + (f"  #{comment}" if comment else "\n")
        block = [f"  - {_flow(e)}\n" for e in entries]
        return "".join(lines[: header + 1] + block + lines[header + 1:])
    if rest:
        return text  # flow list with entries: caller falls back to a plain dump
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
    block = [f"{indent}- {_flow(e)}\n" for e in entries]
    return "".join(lines[: last + 1] + block + lines[last + 1:])
