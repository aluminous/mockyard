"""Python runtime dependencies from `uv.lock`, as wheels for a Linux target image.

`runtime_closure` walks the dependency graph of the project package (no extras, markers
evaluated for the target), `select_wheel` picks the most specific compatible wheel by its
filename tags (CPython ABI, abi3, pure Python; manylinux by glibc version), and
`wheel_entries` turns a wheel into layer entries below a site directory. No pip, no build,
nothing executed: wheels are zip files, installed by unpacking.
"""

from __future__ import annotations

import re
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mockyard.fetch.derive import Entry, file_entry
from mockyard.fetch.errors import FetchError

_LEGACY_MANYLINUX = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}


@dataclass(frozen=True)
class Wheel:
    url: str
    sha256: str
    size: int | None

    @property
    def filename(self) -> str:
        return self.url.rsplit("/", 1)[-1]

    def tags(self) -> set[tuple[str, str, str]]:
        stem = self.filename[:-4] if self.filename.endswith(".whl") else self.filename
        parts = stem.split("-")
        if len(parts) < 5:
            raise FetchError(f"not a wheel file name: {self.filename}")
        py, abi, plat = parts[-3:]
        return {(p, a, pl) for p in py.split(".") for a in abi.split(".") for pl in plat.split(".")}


@dataclass
class UvPackage:
    name: str
    version: str
    dependencies: list[dict[str, Any]] = field(default_factory=list)
    optional: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    wheels: list[Wheel] = field(default_factory=list)
    editable: bool = False


@dataclass(frozen=True)
class WheelTarget:
    """The interpreter and platform the wheels must run on."""

    python: tuple[int, int, int] = (3, 12, 0)
    arch: str = "aarch64"  # manylinux machine name: aarch64, x86_64
    glibc: tuple[int, int] = (2, 36)  # Debian bookworm

    @classmethod
    def for_platform(cls, platform: str, python: tuple[int, int, int],
                     glibc: tuple[int, int]) -> WheelTarget:
        arch = platform.split("/")[1]
        machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(arch)
        if machine is None:
            raise FetchError(f"no wheel platform mapping for {platform}")
        return cls(python, machine, glibc)

    def marker_env(self) -> dict[str, str]:
        major, minor, micro = self.python
        return {
            "python_version": f"{major}.{minor}",
            "python_full_version": f"{major}.{minor}.{micro}",
            "sys_platform": "linux",
            "platform_system": "Linux",
            "platform_machine": self.arch,
            "os_name": "posix",
            "implementation_name": "cpython",
            "platform_python_implementation": "CPython",
            "extra": "",
        }

    def supported_tags(self) -> list[tuple[str, str, str]]:
        """Compatible (python, abi, platform) tags, most preferred first."""
        major, minor, _ = self.python
        cp = f"cp{major}{minor}"
        plats = [f"manylinux_{self.glibc[0]}_{g}_{self.arch}" for g in range(self.glibc[1], 4, -1)]
        tags: list[tuple[str, str, str]] = []
        tags += [(cp, cp, p) for p in plats]
        tags += [(f"cp{major}{m}", "abi3", p) for m in range(minor, 1, -1) for p in plats]
        tags += [(cp, "none", p) for p in plats]
        older = [f"py{major}{m}" for m in range(minor - 1, -1, -1)]
        pys = [f"py{major}{minor}", f"py{major}", *older]
        tags += [(py, "none", p) for py in pys for p in plats]
        tags += [(cp, "none", "any")] + [(py, "none", "any") for py in pys]
        return tags


def _normalize_platform_tag(tag: str) -> str:
    for legacy, (gmaj, gmin) in _LEGACY_MANYLINUX.items():
        if tag.startswith(legacy + "_"):
            return f"manylinux_{gmaj}_{gmin}_{tag[len(legacy) + 1:]}"
    return tag


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def load_uv_lock(path: Path) -> dict[str, UvPackage]:
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise FetchError(f"{path} does not exist", hint="run `uv lock` in the project") from None
    except tomllib.TOMLDecodeError as e:
        raise FetchError(f"{path} is not valid TOML: {e}") from None
    out: dict[str, UvPackage] = {}
    for p in data.get("package", []):
        wheels = []
        for w in p.get("wheels", []):
            h = str(w.get("hash", ""))
            if not h.startswith("sha256:"):
                continue
            wheels.append(Wheel(w["url"], h[7:], w.get("size")))
        source = p.get("source") or {}
        out[normalize_name(p["name"])] = UvPackage(
            name=normalize_name(p["name"]),
            version=str(p.get("version", "")),
            dependencies=list(p.get("dependencies", [])),
            optional={k: list(v) for k, v in (p.get("optional-dependencies") or {}).items()},
            wheels=wheels,
            editable="editable" in source or "virtual" in source,
        )
    return out


def runtime_closure(
    packages: dict[str, UvPackage], root: str, target: WheelTarget
) -> list[UvPackage]:
    """Every package the root needs at run time on `target` (root excluded), sorted."""
    env = target.marker_env()
    root_key = normalize_name(root)
    if root_key not in packages:
        raise FetchError(f"package {root!r} is not in uv.lock")
    seen: dict[str, UvPackage] = {}
    visited: set[tuple[str, tuple[str, ...]]] = set()
    todo: list[tuple[str, tuple[str, ...]]] = [(root_key, ())]
    while todo:
        name, extras = todo.pop()
        if (name, extras) in visited:
            continue
        visited.add((name, extras))
        pkg = packages.get(name)
        if pkg is None:
            raise FetchError(f"uv.lock references {name!r} but has no entry for it")
        deps = list(pkg.dependencies)
        for extra in extras:
            deps += pkg.optional.get(extra, [])
        if name != root_key:
            seen[name] = pkg
        for dep in deps:
            marker = dep.get("marker")
            if marker and not eval_marker(marker, env):
                continue
            dep_name = normalize_name(dep["name"])
            dep_extras = tuple(sorted(dep.get("extra", [])))
            if dep_name != root_key:
                todo.append((dep_name, dep_extras))
    return [seen[k] for k in sorted(seen)]


def select_wheel(pkg: UvPackage, target: WheelTarget) -> Wheel:
    rank = {t: i for i, t in enumerate(target.supported_tags())}
    best: tuple[int, Wheel] | None = None
    for w in pkg.wheels:
        tags = {(p, a, _normalize_platform_tag(pl)) for p, a, pl in w.tags()}
        scores = [rank[t] for t in tags if t in rank]
        if scores and (best is None or min(scores) < best[0]):
            best = (min(scores), w)
    if best is None:
        avail = ", ".join(sorted(w.filename for w in pkg.wheels)) or "none (sdist only)"
        raise FetchError(
            f"{pkg.name} {pkg.version} has no wheel for CPython "
            f"{target.python[0]}.{target.python[1]} on manylinux {target.arch} "
            f"(glibc {target.glibc[0]}.{target.glibc[1]}); wheels in uv.lock: {avail}",
            hint="pin a version with a compatible wheel (uv lock), or drop the dependency; the "
            "image recipe never builds from source",
        )
    return best[1]


# ------------------------------------------------------------------------- wheel unpacking


def wheel_entries(path: Path, site: str, *, bin_dir: str, python: str) -> list[Entry]:
    """Layer entries for a wheel unpacked into `site` (purelib and platlib together)."""
    site = site.strip("/")
    entries: list[Entry] = []
    with zipfile.ZipFile(path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        dist_infos = {i.filename.split("/", 1)[0] for i in infos
                      if i.filename.split("/", 1)[0].endswith(".dist-info")}
        if len(dist_infos) != 1:
            raise FetchError(f"{path.name}: expected one .dist-info directory")
        data_dir = next(iter(dist_infos))[: -len(".dist-info")] + ".data"
        for info in sorted(infos, key=lambda i: i.filename):
            name = info.filename
            if name.startswith("/") or ".." in name.split("/") or "\\" in name:
                raise FetchError(f"{path.name}: unsafe path {name!r} in wheel")
            mode = 0o755 if (info.external_attr >> 16) & 0o111 else 0o644
            data = zf.read(info)
            if name.startswith(data_dir + "/"):
                kind, _, rest = name[len(data_dir) + 1:].partition("/")
                if kind in ("purelib", "platlib"):
                    entries.append(file_entry(f"{site}/{rest}", data, mode))
                elif kind == "scripts":
                    if data.startswith(b"#!python"):
                        data = b"#!" + python.encode() + data[len(b"#!python"):]
                    entries.append(file_entry(f"{bin_dir.strip('/')}/{rest}", data, 0o755))
                # headers / data: not needed at run time
                continue
            entries.append(file_entry(f"{site}/{name}", data, mode))
    return entries


# ------------------------------------------------------------------------------- markers

_TOKEN_RE = re.compile(
    r"\s*(?:(?P<str>'[^']*'|\"[^\"]*\")|(?P<op>===|==|!=|<=|>=|~=|<|>)|(?P<lp>\()|(?P<rp>\))"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_.]*))"
)
_VERSION_VARS = {"python_version", "python_full_version", "implementation_version"}


def _tokens(text: str) -> list[tuple[str, str]]:
    pos, out = 0, []
    text = text.strip()
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m or m.end() == pos:
            raise FetchError(f"cannot parse marker {text!r} at {text[pos:]!r}")
        kind = m.lastgroup or ""
        out.append((kind, m.group(kind)))
        pos = m.end()
    return out


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _compare(left: str, op: str, right: str, versions: bool) -> bool:
    if op in ("in", "not in"):
        return (left in right) == (op == "in")
    if versions:
        a, b = _version_tuple(left), _version_tuple(right)
        n = max(len(a), len(b))
        a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    else:
        a, b = left, right  # type: ignore[assignment]
    if op == "~=" and versions:
        return a >= b and a[: len(_version_tuple(right)) - 1] == b[: len(_version_tuple(right)) - 1]
    return {
        "==": a == b, "===": a == b, "!=": a != b,
        "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b,
    }[op]


def eval_marker(marker: str, env: dict[str, str]) -> bool:
    """Evaluate a PEP 508 environment marker (the subset uv writes into uv.lock)."""
    toks = _tokens(marker)
    pos = 0

    def peek() -> tuple[str, str] | None:
        return toks[pos] if pos < len(toks) else None

    def take() -> tuple[str, str]:
        nonlocal pos
        if pos >= len(toks):
            raise FetchError(f"incomplete marker {marker!r}")
        pos += 1
        return toks[pos - 1]

    def value() -> tuple[str, bool]:
        kind, text = take()
        if kind == "str":
            return text[1:-1], False
        if kind == "word":
            if text not in env:
                raise FetchError(f"unknown marker variable {text!r} in {marker!r}")
            return env[text], text in _VERSION_VARS
        raise FetchError(f"unexpected {text!r} in marker {marker!r}")

    def atom() -> bool:
        if peek() and peek()[0] == "lp":  # type: ignore[index]
            take()
            result = disj()
            if take()[0] != "rp":
                raise FetchError(f"missing ')' in marker {marker!r}")
            return result
        left, lv = value()
        kind, op = take()
        if kind == "word" and op == "not":
            take()
            op = "not in"
        elif kind == "word" and op == "in":
            op = "in"
        elif kind != "op":
            raise FetchError(f"expected an operator in marker {marker!r}")
        right, rv = value()
        return _compare(left, op, right, lv or rv)

    def conj() -> bool:
        result = atom()
        while peek() == ("word", "and"):
            take()
            result = atom() and result
        return result

    def disj() -> bool:
        result = conj()
        while peek() == ("word", "or"):
            take()
            result = conj() or result
        return result

    out = disj()
    if pos != len(toks):
        raise FetchError(f"trailing tokens in marker {marker!r}")
    return out
