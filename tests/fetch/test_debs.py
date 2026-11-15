"""`.deb` unpacking (ar container, data.tar) with hostile inputs, and the ELF needs reader."""

from __future__ import annotations

import io
import lzma
import struct
import tarfile
from pathlib import Path

import pytest

from mockyard.fetch.debs import DebSelection, ar_members, deb_entries, elf_needed, is_elf
from mockyard.fetch.errors import FetchError

# --------------------------------------------------------------------------------- builders


def ar(members: list[tuple[str, bytes]], *, magic: bytes = b"!<arch>\n") -> bytes:
    out = bytearray(magic)
    for name, data in members:
        out += (f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}".encode() + b"`\n")
        out += data + (b"\n" if len(data) % 2 else b"")
    return bytes(out)


Member = tuple[str, str, bytes | str]  # (type, name, content or link target)


def data_tar(members: list[Member], *, mode: int = 0o644, uid: int = 0) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tf:
        for kind, name, content in members:
            ti = tarfile.TarInfo(name)
            ti.uid, ti.gid, ti.mode = uid, uid, mode
            if kind == "file":
                assert isinstance(content, bytes)
                ti.size = len(content)
                tf.addfile(ti, io.BytesIO(content))
                continue
            ti.type = {"dir": tarfile.DIRTYPE, "sym": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE,
                       "chr": tarfile.CHRTYPE, "blk": tarfile.BLKTYPE,
                       "fifo": tarfile.FIFOTYPE}[kind]
            if kind == "dir":
                ti.mode = 0o755
            if kind in ("sym", "hard"):
                assert isinstance(content, str)
                ti.linkname = content
            tf.addfile(ti)
    return buf.getvalue()


def deb(tmp_path: Path, members: list[Member], *, name: str = "p.deb", **kw: object) -> Path:
    body = ar([("debian-binary", b"2.0\n"), ("control.tar.xz", lzma.compress(data_tar([]))),
               ("data.tar.xz", lzma.compress(data_tar(members, **kw)))])  # type: ignore[arg-type]
    path = tmp_path / name
    path.write_bytes(body)
    return path


GOOD: list[Member] = [
    ("dir", "./", b""),
    ("dir", "./usr/", b""),
    ("dir", "./usr/bin/", b""),
    ("file", "./usr/bin/tool", b"\x7fELF tool"),
    ("dir", "./usr/lib/tool/", b""),
    ("file", "./usr/lib/tool/tool", b"\x7fELF tool"),
    ("hard", "./usr/lib/tool/copy", "./usr/bin/tool"),
    ("sym", "./usr/lib/tool/alias", "tool"),
    ("sym", "./usr/lib/tool/abs", "/usr/bin/tool"),
    ("file", "./usr/share/doc/tool/copyright", b"GPL\n"),
    ("dir", "./usr/share/tool/empty/", b""),
    ("file", "./usr/share/tool/sample.hook", b"#!/bin/perl\n"),
]


def select(*include: str, **kw: object) -> DebSelection:
    return DebSelection(include=include, **kw)  # type: ignore[arg-type]


# ------------------------------------------------------------------------------- happy path


def test_selected_members_become_entries(tmp_path: Path) -> None:
    path = deb(tmp_path, GOOD, mode=0o4755)  # setuid bits must not survive
    entries = deb_entries(path, select("usr/bin/tool", "usr/lib/tool/*", "usr/share/tool/*",
                                       exclude=("*.hook",),
                                       links={"usr/lib/tool/tool": "../../bin/tool"}))
    by = {e.path: e for e in entries}
    assert sorted(by) == ["usr/bin/tool", "usr/lib/tool/abs", "usr/lib/tool/alias",
                          "usr/lib/tool/copy", "usr/lib/tool/tool", "usr/share/tool/empty"]
    assert by["usr/bin/tool"].kind == "file" and by["usr/bin/tool"].mode == 0o755
    assert by["usr/lib/tool/copy"].data == b"\x7fELF tool"  # hard link -> copy of the content
    assert (by["usr/lib/tool/tool"].kind, by["usr/lib/tool/tool"].target) == (
        "symlink", "../../bin/tool")
    assert by["usr/lib/tool/abs"].target == "/usr/bin/tool"  # absolute: inside the image
    assert by["usr/share/tool/empty"].kind == "dir"
    assert [e.path for e in entries] == sorted(e.path for e in entries)
    again = deb_entries(path, select("usr/bin/tool", "usr/lib/tool/*", "usr/share/tool/*",
                                     exclude=("*.hook",),
                                     links={"usr/lib/tool/tool": "../../bin/tool"}))
    assert again == entries


def test_selection_must_match_and_links_must_be_identical(tmp_path: Path) -> None:
    path = deb(tmp_path, GOOD)
    with pytest.raises(FetchError, match="matches nothing for usr/bin/gone"):
        deb_entries(path, select("usr/bin/tool", "usr/bin/gone"))
    with pytest.raises(FetchError, match="not identical"):
        deb_entries(path, select("usr/bin/tool", "usr/share/doc/tool/copyright",
                                 links={"usr/share/doc/tool/copyright": "../../../bin/tool"}))
    with pytest.raises(FetchError, match="not a selected regular file"):
        deb_entries(path, select("usr/bin/tool", links={"usr/lib/tool/tool": "../../bin/tool"}))
    with pytest.raises(FetchError, match="escapes the root"):
        deb_entries(path, select("usr/bin/tool", links={"usr/bin/tool": "../../../x"}))


# --------------------------------------------------------------------------- hostile ar


@pytest.mark.parametrize(("body", "message"), [
    (b"not an archive", "bad magic"),
    (b"!<arch>\nshort", "truncated ar member header"),
    (ar([("debian-binary", b"2.0\n")])[:-3], "truncated"),
    (ar([("debian-binary", b"2.0\n")]).replace(b"4         `\n", b"4x        `\n"),
     "invalid size"),
    (ar([("debian-binary", b"2.0\n")]).replace(b"`\n", b"!!", 1), "corrupt ar member header"),
    (ar([("debian-binary", b"2.0\n"), ("../evil", b"x")]), "unsafe ar member name"),
    (ar([("debian-binary", b"2.0\n"), ("a/b", b"x")]), "unsafe ar member name"),
    (ar([("debian-binary", b"2.0\n"), ("data.tar.xz", b"x"), ("data.tar.xz", b"y")]),
     "duplicate ar member"),
    (ar([("control.tar.xz", b"x")]), "first ar member is not debian-binary"),
    (ar([("debian-binary", b"3.0\n")]), "unsupported .deb format"),
    (ar([("debian-binary", b"2.0\n"), ("control.tar.xz", b"")]), "expected one data.tar"),
    (ar([("debian-binary", b"2.0\n"), ("data.tar.lz4", b"")]), "unsupported compression"),
    (ar([("debian-binary", b"2.0\n"), ("data.tar.xz", b"garbage")]), "corrupt xz"),
])
def test_hostile_ar_containers_are_refused(tmp_path: Path, body: bytes, message: str) -> None:
    path = tmp_path / "bad.deb"
    path.write_bytes(body)
    with pytest.raises(FetchError, match=message):
        deb_entries(path, select("*"))


def test_ar_parser_aligns_odd_members() -> None:
    members = ar_members(io.BytesIO(ar([("a", b"odd"), ("b/", b"even")])))
    assert [(m.name, m.size) for m in members] == [("a", 3), ("b", 4)]


# ------------------------------------------------------------------------- hostile data


@pytest.mark.parametrize(("member", "message"), [
    (("file", "/etc/passwd", b"x"), "unsafe path"),
    (("file", "./usr/../../etc/passwd", b"x"), "unsafe path"),
    (("file", "usr\\bin\\x", b"x"), "unsafe path"),
    (("sym", "./usr/bin/up", "../../../../etc/shadow"), "escapes the root"),
    (("sym", "./x", ".."), "escapes the root"),
    (("hard", "./usr/bin/h", "../../etc/passwd"), "unsafe path"),
    (("hard", "./usr/bin/h", "./usr/bin/missing"), "hard link"),
    (("hard", "./usr/bin/h", "/etc/passwd"), "unsafe path"),
    (("chr", "./dev/null", b""), "device node"),
    (("blk", "./dev/sda", b""), "device node"),
    (("fifo", "./run/pipe", b""), "device node or FIFO"),
])
def test_hostile_members_are_refused(tmp_path: Path, member: Member, message: str) -> None:
    # Refused even when not selected: the whole data tar is checked.
    path = deb(tmp_path, [("file", "./usr/bin/tool", b"t"), member])
    with pytest.raises(FetchError, match=message):
        deb_entries(path, select("usr/bin/tool"))


def test_zstd_needs_a_python_with_compression_zstd(tmp_path: Path) -> None:
    path = tmp_path / "z.deb"
    path.write_bytes(ar([("debian-binary", b"2.0\n"), ("data.tar.zst", b"\x28\xb5\x2f\xfd")]))
    try:
        import compression.zstd  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        with pytest.raises(FetchError, match="Python >= 3.14"):
            deb_entries(path, select("*"))
    else:
        with pytest.raises(FetchError, match="corrupt zstd"):
            deb_entries(path, select("*"))


# ------------------------------------------------------------------------------------- ELF


def elf(machine: int = 183, *, needed: tuple[str, ...] = ("libz.so.1", "libc.so.6"),
        interp: str | None = "/lib/ld-linux-aarch64.so.1", dynamic: bool = True) -> bytes:
    """A minimal ELF64 LE: one PT_LOAD covering the file (vaddr = offset + 0x400000)."""
    base = 0x400000
    strtab = b"\0" + b"".join(n.encode() + b"\0" for n in needed)
    interp_b = (interp.encode() + b"\0") if interp else b""
    phnum = 1 + bool(interp) + bool(dynamic)
    ph_off = 64
    data_off = ph_off + 56 * phnum
    interp_off = data_off
    str_off = interp_off + len(interp_b)
    dyn_off = str_off + len(strtab)
    dyn = b""
    pos = 1
    for n in needed:
        dyn += struct.pack("<qQ", 1, pos)
        pos += len(n) + 1
    dyn += struct.pack("<qQ", 5, base + str_off) + struct.pack("<qQ", 0, 0)
    total = dyn_off + (len(dyn) if dynamic else 0)
    hdr = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    hdr += struct.pack("<HHIQQQIHHHHHH", 3, machine, 1, 0, ph_off, 0, 0, 64, 56, phnum, 64,
                       0, 0)
    phs = struct.pack("<IIQQQQQQ", 1, 5, 0, base, base, total, total, 0x1000)
    if interp:
        phs += struct.pack("<IIQQQQQQ", 3, 4, interp_off, base + interp_off, 0,
                           len(interp_b), len(interp_b), 1)
    if dynamic:
        phs += struct.pack("<IIQQQQQQ", 2, 6, dyn_off, base + dyn_off, 0, len(dyn), len(dyn), 8)
    body = hdr + phs + interp_b + strtab + (dyn if dynamic else b"")
    assert len(body) == total
    return body


def test_elf_needed_reads_sonames_and_interpreter() -> None:
    info = elf_needed(elf())
    assert info.platform == "linux/arm64"
    assert info.interpreter == "/lib/ld-linux-aarch64.so.1"
    assert info.needed == ("libz.so.1", "libc.so.6")
    amd = elf_needed(elf(62, interp="/lib64/ld-linux-x86-64.so.2"))
    assert amd.platform == "linux/amd64"
    static = elf_needed(elf(interp=None, dynamic=False))
    assert static.needed == () and static.interpreter is None


@pytest.mark.parametrize(("data", "message"), [
    (b"#!/bin/sh\n" + bytes(64), "not an ELF"),
    (b"\x7fELF" + bytes([1, 1]) + bytes(58), "little-endian ELF64"),
    (elf(machine=8), "unsupported ELF machine"),
    (elf()[:100], "corrupt ELF program headers|outside the file"),
])
def test_elf_needed_rejects_what_it_cannot_read(data: bytes, message: str) -> None:
    with pytest.raises(FetchError, match=message):
        elf_needed(data)
    assert is_elf(data) == data.startswith(b"\x7fELF")
