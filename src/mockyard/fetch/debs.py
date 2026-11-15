"""Debian packages unpacked into layer entries, in pure Python (no dpkg, nothing executed).

A `.deb` is an `ar` archive: `debian-binary` (`2.0`), `control.tar.*`, `data.tar.*`. Only the
data tar is read, and only the members a recipe selects (`DebSelection`): the package's
maintainer scripts never run, so a selection must not depend on them (git's do nothing a
server-side git needs).

The input is treated as hostile even though it is pinned by sha256: `ar` headers are checked
strictly (magic, sizes, names, duplicates, truncation), and data members are refused when they
are absolute, contain `..` or a backslash, are device nodes or FIFOs, are hard links to
anything but an earlier regular file of the package, or are symbolic links whose relative
target climbs above the root. setuid/setgid/sticky bits are dropped.

`elf_needed` reads an ELF file's `DT_NEEDED` sonames and `PT_INTERP` so a recipe can check, at
build time, that every library a shipped binary links against is in the base image.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import lzma
import posixpath
import struct
import tarfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from mockyard.fetch.derive import Entry, dir_entry, file_entry, symlink_entry
from mockyard.fetch.errors import FetchError

AR_MAGIC = b"!<arch>\n"
_AR_HEADER = 60
_MAX_MEMBERS = 16


@dataclass(frozen=True)
class ArMember:
    name: str
    offset: int  # of the member's data in the file
    size: int


def ar_members(f: BinaryIO, *, what: str = "archive") -> list[ArMember]:
    """The members of a (System V / GNU, no symbol table needed) `ar` archive."""
    f.seek(0, io.SEEK_END)
    total = f.tell()
    f.seek(0)
    if f.read(len(AR_MAGIC)) != AR_MAGIC:
        raise FetchError(f"{what}: not an ar archive (bad magic)")
    pos = len(AR_MAGIC)
    out: list[ArMember] = []
    seen: set[str] = set()
    while pos < total:
        f.seek(pos)
        header = f.read(_AR_HEADER)
        if len(header) != _AR_HEADER:
            raise FetchError(f"{what}: truncated ar member header at offset {pos}")
        if header[58:60] != b"`\n":
            raise FetchError(f"{what}: corrupt ar member header at offset {pos}")
        raw_name = header[0:16].decode("ascii", "replace").rstrip(" ")
        name = raw_name[:-1] if raw_name.endswith("/") else raw_name
        size_text = header[48:58].decode("ascii", "replace").strip()
        if not size_text.isdigit():
            raise FetchError(f"{what}: ar member {raw_name!r} has an invalid size {size_text!r}")
        size = int(size_text)
        start = pos + _AR_HEADER
        if start + size > total:
            raise FetchError(f"{what}: ar member {name!r} is truncated")
        if not name or "/" in name or name in (".", "..") or "\\" in name:
            raise FetchError(f"{what}: unsafe ar member name {raw_name!r}")
        if name in seen:
            raise FetchError(f"{what}: duplicate ar member {name!r}")
        seen.add(name)
        out.append(ArMember(name, start, size))
        if len(out) > _MAX_MEMBERS:
            raise FetchError(f"{what}: too many ar members for a .deb")
        pos = start + size + (size & 1)  # members are 2-byte aligned
    return out


def _read_member(f: BinaryIO, m: ArMember) -> bytes:
    f.seek(m.offset)
    data = f.read(m.size)
    if len(data) != m.size:
        raise FetchError(f"ar member {m.name!r} is truncated")
    return data


def _decompress(name: str, data: bytes) -> bytes:
    if name.endswith(".xz"):
        try:
            return lzma.decompress(data)
        except lzma.LZMAError as e:
            raise FetchError(f"{name}: corrupt xz data: {e}") from None
    if name.endswith(".gz"):
        import gzip

        try:
            return gzip.decompress(data)
        except (OSError, EOFError) as e:
            raise FetchError(f"{name}: corrupt gzip data: {e}") from None
    if name.endswith(".zst"):
        try:
            from compression import zstd  # type: ignore[import-not-found]  # Python >= 3.14
        except ImportError:
            raise FetchError(f"{name}: zstd-compressed packages need Python >= 3.14",
                             hint="pin a package built with xz (Debian's default)") from None
        try:
            return bytes(zstd.decompress(data))
        except Exception as e:  # noqa: BLE001 (zstd.ZstdError)
            raise FetchError(f"{name}: corrupt zstd data: {e}") from None
    if name.endswith(".tar"):
        return data
    raise FetchError(f"unsupported compression for {name!r}")


def deb_data_tar(path: Path) -> bytes:
    """The uncompressed `data.tar` of a binary package."""
    what = path.name
    with path.open("rb") as f:
        members = ar_members(f, what=what)
        if not members or members[0].name != "debian-binary":
            raise FetchError(f"{what}: first ar member is not debian-binary")
        version = _read_member(f, members[0]).strip()
        if not version.startswith(b"2."):
            raise FetchError(f"{what}: unsupported .deb format {version!r}")
        data = [m for m in members if m.name.startswith("data.tar")]
        if len(data) != 1:
            raise FetchError(f"{what}: expected one data.tar member, found {len(data)}")
        return _decompress(data[0].name, _read_member(f, data[0]))


@dataclass(frozen=True)
class DebSelection:
    """Which members of a package go into the image.

    `include` / `exclude` are `fnmatch` patterns over the normalised path (no leading `/`;
    `*` also matches `/`). Every include pattern must match something, so a package update that
    moves a file fails the build instead of silently dropping it. `links` replaces regular files
    with symbolic links (path -> relative target); each replaced file must be byte-identical to
    the file the link resolves to, which must itself be selected (Debian ships `git` twice)."""

    include: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    links: Mapping[str, str] = field(default_factory=dict)

    def wants(self, path: str) -> bool:
        return (any(fnmatch.fnmatchcase(path, p) for p in self.include)
                and not any(fnmatch.fnmatchcase(path, p) for p in self.exclude))


def _member_path(name: str, what: str) -> str | None:
    raw = name
    while name.startswith("./"):
        name = name[2:]
    if name in ("", "."):
        return None  # the root directory entry
    if name.startswith("/") or "\\" in name:
        raise FetchError(f"{what}: unsafe path {raw!r} in package")
    parts = name.rstrip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise FetchError(f"{what}: unsafe path {raw!r} in package")
    return "/".join(parts)


def _check_link_target(path: str, target: str, what: str) -> None:
    if not target or "\0" in target or "\\" in target:
        raise FetchError(f"{what}: symlink /{path} has an invalid target {target!r}")
    if target.startswith("/"):
        return  # absolute: resolved inside the image's root at run time
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    if resolved == ".." or resolved.startswith("../"):
        raise FetchError(f"{what}: symlink /{path} -> {target} escapes the root")


def _iter_members(tf: tarfile.TarFile, what: str) -> Iterator[tuple[str, tarfile.TarInfo]]:
    for ti in tf:
        path = _member_path(ti.name, what)
        if path is None:
            continue
        if ti.ischr() or ti.isblk() or ti.isfifo() or ti.isdev():
            raise FetchError(f"{what}: device node or FIFO /{path} in package")
        if not (ti.isreg() or ti.isdir() or ti.issym() or ti.islnk()):
            raise FetchError(f"{what}: unsupported member type for /{path}")
        yield path, ti


def deb_entries(path: Path, selection: DebSelection, *, what: str | None = None) -> list[Entry]:
    """Layer entries for the selected members of the package at `path`."""
    what = what or path.name
    data = deb_data_tar(path)
    files: dict[str, bytes] = {}
    out: dict[str, Entry] = {}
    matched: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
        for p, ti in _iter_members(tf, what):
            content: bytes | None = None
            if ti.isreg():
                f = tf.extractfile(ti)
                content = f.read() if f else b""
                files[p] = content
            elif ti.islnk():
                target = _member_path(ti.linkname, what)
                if target is None or target not in files:
                    raise FetchError(f"{what}: hard link /{p} -> {ti.linkname!r} does not name "
                                     "an earlier regular file of the package")
                content = files[target]
                files[p] = content
            elif ti.issym():
                _check_link_target(p, ti.linkname, what)
            if not selection.wants(p):
                continue
            matched.update(pat for pat in selection.include if fnmatch.fnmatchcase(p, pat))
            if p in out:
                raise FetchError(f"{what}: duplicate member /{p}")
            mode = ti.mode & 0o777
            if ti.isdir():
                out[p] = dir_entry(p, mode, ti.uid, ti.gid)
            elif ti.issym():
                out[p] = symlink_entry(p, ti.linkname, ti.uid, ti.gid)
            else:
                assert content is not None
                out[p] = file_entry(p, content, mode, ti.uid, ti.gid)
    missing = [pat for pat in selection.include if pat not in matched]
    if missing:
        raise FetchError(f"{what}: selection matches nothing for {', '.join(missing)}",
                         hint="the package layout changed: update the recipe's selection")
    for link, target in selection.links.items():
        _check_link_target(link, target, what)
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(link), target))
        cur, dest = out.get(link), out.get(resolved)
        if cur is None or cur.kind != "file":
            raise FetchError(f"{what}: links: /{link} is not a selected regular file")
        if dest is None or dest.kind != "file" or dest.data != cur.data:
            raise FetchError(f"{what}: links: /{link} is not identical to /{resolved}")
        out[link] = symlink_entry(link, target, cur.uid, cur.gid)
    return [out[k] for k in sorted(out)]


def entries_digest(entries: Sequence[Entry]) -> str:
    """A stable digest of entries (paths, kinds, modes, owners, link targets, contents)."""
    h = hashlib.sha256()
    for e in entries:
        h.update(f"{e.path}\0{e.kind}\0{e.mode}\0{e.uid}\0{e.gid}\0{e.target}\0"
                 f"{e.content_digest()}\n".encode())
    return h.hexdigest()


# ------------------------------------------------------------------------------------- ELF

ELF_MACHINES = {183: "linux/arm64", 62: "linux/amd64"}


@dataclass(frozen=True)
class ElfInfo:
    platform: str
    interpreter: str | None
    needed: tuple[str, ...]


def is_elf(data: bytes) -> bool:
    return data[:4] == b"\x7fELF"


def elf_needed(data: bytes, *, what: str = "binary") -> ElfInfo:
    """`PT_INTERP` and `DT_NEEDED` of a little-endian ELF64 file (aarch64, x86_64)."""
    if not is_elf(data) or len(data) < 64:
        raise FetchError(f"{what}: not an ELF file")
    if data[4] != 2 or data[5] != 1:
        raise FetchError(f"{what}: only little-endian ELF64 is supported")
    machine = struct.unpack_from("<H", data, 18)[0]
    platform = ELF_MACHINES.get(machine)
    if platform is None:
        raise FetchError(f"{what}: unsupported ELF machine {machine}")
    phoff, = struct.unpack_from("<Q", data, 32)
    phentsize, phnum = struct.unpack_from("<HH", data, 54)
    if phentsize < 56 or phoff + phentsize * phnum > len(data):
        raise FetchError(f"{what}: corrupt ELF program headers")
    loads: list[tuple[int, int, int]] = []  # (vaddr, offset, filesz)
    dynamic: tuple[int, int] | None = None
    interp: str | None = None
    for i in range(phnum):
        base = phoff + i * phentsize
        p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz = struct.unpack_from(
            "<IIQQQQ", data, base)
        if p_offset + p_filesz > len(data):
            raise FetchError(f"{what}: ELF segment outside the file")
        if p_type == 1:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == 2:
            dynamic = (p_offset, p_filesz)
        elif p_type == 3:
            interp = data[p_offset:p_offset + p_filesz].split(b"\0", 1)[0].decode()
    if dynamic is None:
        return ElfInfo(platform, interp, ())  # statically linked

    def file_offset(vaddr: int) -> int:
        for v, off, size in loads:
            if v <= vaddr < v + size:
                return off + (vaddr - v)
        raise FetchError(f"{what}: ELF address {vaddr:#x} is not in a loaded segment")

    needed_offsets: list[int] = []
    strtab: int | None = None
    off, size = dynamic
    for pos in range(off, off + size - 15, 16):
        tag, val = struct.unpack_from("<qQ", data, pos)
        if tag == 0:
            break
        if tag == 1:
            needed_offsets.append(val)
        elif tag == 5:
            strtab = val
    if needed_offsets and strtab is None:
        raise FetchError(f"{what}: ELF DT_NEEDED without DT_STRTAB")
    names = []
    if strtab is not None:
        start = file_offset(strtab)
        for o in needed_offsets:
            end = data.find(b"\0", start + o)
            if end < 0:
                raise FetchError(f"{what}: unterminated ELF string")
            names.append(data[start + o:end].decode())
    return ElfInfo(platform, interp, tuple(names))
