#!/usr/bin/env python3
"""Derive an image by appending one layer, without a container build (PoC).

    append_layer.py derive BASE_REF NEW_NAME [--files DIR:DEST ...] [--uid N --gid N]
                    [--entrypoint JSON] [--cmd JSON] [--env K=V ...] [--workdir P]
                    [--out ARCHIVE] [--format oci|docker|both] [--digest-names]
    append_layer.py hello BASE_REF NEW_NAME --out ARCHIVE    # built-in demo app under /opt/app
    append_layer.py find BASE_REF PATH...                    # does the image contain PATH?

The base image comes from the curl-oci cache (pulled if missing). The new layer is a
reproducible gzip tar built in pure Python: entries sorted, mtime fixed (SOURCE_DATE_EPOCH or
0), numeric owner as given (default 0:0), no user/group names, modes normalised (0755 dirs and
executables, 0644 other files). Config gets the new diff_id, a history entry and the optional
Entrypoint/Cmd/Env/WorkingDir; the manifest gets the new layer descriptor with the media type
that matches the base manifest (OCI or Docker v2).
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oci_pull as oci  # noqa: E402

LAYER_TYPES = {
    oci.OCI_MANIFEST: "application/vnd.oci.image.layer.v1.tar+gzip",
    oci.DOCKER_MANIFEST: "application/vnd.docker.image.rootfs.diff.tar.gzip",
}


def build_layer(entries: list[tuple[str, bytes | None, int]], uid: int, gid: int,
                mtime: int) -> tuple[bytes, str]:
    """entries: (path inside image without leading '/', content or None for dir, mode).
    Returns (gzip bytes, diff_id). Parent directories are added automatically."""
    files = {}
    for path, data, mode in entries:
        path = path.strip("/")
        parts = path.split("/")
        for i in range(1, len(parts)):
            # Implicit parents are root:root 0755. NOTE: a tar entry for a directory that
            # already exists in the base replaces its metadata (owner/mode/mtime) in the merged
            # view, so a production version should copy the base's metadata for existing dirs.
            files.setdefault("/".join(parts[:i]), (None, 0o755, 0, 0))
        files[path] = (data, mode, uid, gid)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for path in sorted(files):
            data, mode, o_uid, o_gid = files[path]
            ti = tarfile.TarInfo(path)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = mtime, o_uid, o_gid, "", ""
            if data is None:
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tf.addfile(ti)
            else:
                ti.size, ti.mode = len(data), mode
                tf.addfile(ti, io.BytesIO(data))
    raw_bytes = raw.getvalue()
    diff_id = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    gz = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz, mtime=mtime, compresslevel=6) as g:
        g.write(raw_bytes)
    return gz.getvalue(), diff_id


def collect_dir(src: Path, dest: str) -> list[tuple[str, bytes | None, int]]:
    out = []
    for p in sorted(src.rglob("*")):
        rel = dest.strip("/") + "/" + p.relative_to(src).as_posix()
        if p.is_symlink():
            raise SystemExit(f"symlinks not supported in the PoC: {p}")
        if p.is_dir():
            out.append((rel, None, 0o755))
        else:
            out.append((rel, p.read_bytes(), 0o755 if os.access(p, os.X_OK) else 0o644))
    return out


def derive(base: oci.Pulled, cache: oci.Cache, entries, *, uid=0, gid=0, entrypoint=None,
           cmd=None, env=(), workdir=None, comment="mockyard append_layer") -> str:
    """Append one layer to `base`; store layer/config/manifest in the cache; return manifest digest."""
    mtime = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))
    created = datetime.fromtimestamp(mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    layer, diff_id = build_layer(entries, uid, gid, mtime)
    layer_digest = cache.put_bytes(layer)

    cfg = copy.deepcopy(base.config)
    cfg["rootfs"]["diff_ids"].append(diff_id)
    cfg.setdefault("history", []).append({"created": created, "created_by": comment})
    cfg["created"] = created
    c = cfg.setdefault("config", {})
    if entrypoint is not None:
        c["Entrypoint"] = entrypoint
        c["Cmd"] = cmd  # docker semantics: a new Entrypoint resets Cmd
    elif cmd is not None:
        c["Cmd"] = cmd
    if env:
        cur = dict(e.split("=", 1) for e in c.get("Env") or [])
        for e in env:
            k, v = e.split("=", 1)
            cur[k] = v
        c["Env"] = [f"{k}={v}" for k, v in cur.items()]
    if workdir:
        c["WorkingDir"] = workdir
    # Sanity: non-empty history entries must equal the number of layers.
    nonempty = sum(1 for h in cfg["history"] if not h.get("empty_layer"))
    if nonempty != len(cfg["rootfs"]["diff_ids"]):
        print(f"warning: history has {nonempty} non-empty entries for "
              f"{len(cfg['rootfs']['diff_ids'])} layers", file=sys.stderr)
    cfg_bytes = json.dumps(cfg, separators=(",", ":"), sort_keys=True).encode()
    cfg_digest = cache.put_bytes(cfg_bytes)

    m = copy.deepcopy(base.manifest)
    mtype = m.get("mediaType", oci.OCI_MANIFEST)
    m["config"] = {**m["config"], "digest": cfg_digest, "size": len(cfg_bytes)}
    m["layers"].append({"mediaType": LAYER_TYPES[mtype], "digest": layer_digest, "size": len(layer)})
    if mtype == oci.OCI_MANIFEST:
        ann = dict(m.get("annotations") or {})
        ann["org.opencontainers.image.base.name"] = base.ref.tagged()
        ann["org.opencontainers.image.base.digest"] = base.manifest_digest
        m["annotations"] = ann
    return cache.put_bytes(json.dumps(m, separators=(",", ":"), sort_keys=True).encode())


HELLO_PY = b'''import sys
from mockyard_hello import greet
print(greet(sys.argv[1:] or ["world"]))
'''
HELLO_PKG = b'''import platform
def greet(names):
    return "hello " + ", ".join(names) + " from appended layer (python " + platform.python_version() + ")"
'''


def find_paths(cache: oci.Cache, manifest: dict, wanted: list[str]) -> dict[str, str | None]:
    """Walk layers in order, honouring whiteouts; report final presence/type of each path."""
    wanted = [w.strip("/") for w in wanted]
    state: dict[str, str | None] = {w: None for w in wanted}
    for d in manifest["layers"]:
        with tarfile.open(cache.path(d["digest"]), "r:*") as tf:
            for ti in tf:
                name = ti.name.lstrip("./").rstrip("/")
                base = os.path.basename(name)
                parent = os.path.dirname(name)
                if base.startswith(".wh."):
                    target = os.path.join(parent, base[4:])
                    for w in wanted:
                        if base == ".wh..wh..opq" and w.startswith(parent + "/"):
                            state[w] = None
                        elif w == target or w.startswith(target + "/"):
                            state[w] = None
                    continue
                if name in state:
                    state[name] = ("symlink->" + ti.linkname) if ti.issym() else \
                        ("hardlink->" + ti.linkname) if ti.islnk() else \
                        "dir" if ti.isdir() else f"file mode {oct(ti.mode)}"
    return state


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("derive", "hello"):
        p = sub.add_parser(name)
        p.add_argument("base")
        p.add_argument("new_name")
        p.add_argument("--platform", default="linux/arm64")
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--format", choices=["oci", "docker", "both"], default="oci")
        p.add_argument("--digest-names", action="store_true",
                       help="also name the image NEW_NAME@<manifest digest> in the archive")
        if name == "derive":
            p.add_argument("--files", action="append", default=[], help="SRC_DIR:DEST")
            p.add_argument("--uid", type=int, default=0)
            p.add_argument("--gid", type=int, default=0)
            p.add_argument("--entrypoint", type=json.loads)
            p.add_argument("--cmd", type=json.loads)
            p.add_argument("--env", action="append", default=[])
            p.add_argument("--workdir")
    fp = sub.add_parser("find")
    fp.add_argument("base")
    fp.add_argument("paths", nargs="+")
    fp.add_argument("--platform", default="linux/arm64")
    a = ap.parse_args(argv)
    cache = oci.Cache()
    base = oci.pull(a.base, a.platform, cache)
    if a.cmd == "find":
        for k, v in find_paths(cache, base.manifest, a.paths).items():
            print(f"/{k}: {v or 'absent'}")
        return 0
    if a.cmd == "hello":
        entries = [("opt/app/hello.py", HELLO_PY, 0o644),
                   ("opt/app/lib/mockyard_hello/__init__.py", HELLO_PKG, 0o644)]
        md = derive(base, cache, entries, entrypoint=["python3", "/opt/app/hello.py"],
                    cmd=["appended-layer"], env=["PYTHONPATH=/opt/app/lib"], workdir="/opt/app")
    else:
        entries = []
        for spec in a.files:
            src, dest = spec.split(":", 1)
            entries += collect_dir(Path(src), dest)
        md = derive(base, cache, entries, uid=a.uid, gid=a.gid, entrypoint=a.entrypoint,
                    cmd=a.cmd, env=a.env, workdir=a.workdir)
    names = [a.new_name] + ([a.new_name.rsplit(":", 1)[0] + "@" + md] if a.digest_names else [])
    oci.write_archive(a.out, cache, md, names, a.format)
    print(json.dumps({"base": str(base.ref), "base_manifest": base.manifest_digest,
                      "manifest": md, "names": names, "archive": str(a.out)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
