"""Image recipes built with `derive.py`: no container build, everything from the cache.

- **emulators** (`localhost/mockyard/emulators:<version>-<inputs hash>`):
  `python:3.12-slim-bookworm` (pinned) plus four layers: the server-side part of Debian's `git`
  package (pinned `.deb` from snapshot.debian.org, unpacked by `debs.py`: `git`,
  `git-http-backend`, the `upload-pack`/`receive-pack` links and the `init` templates; the
  libraries it links against are checked to be in the base), `kubectl` and `kustomize` from
  their release downloads (pinned sha256 per platform), the runtime dependencies from `uv.lock`
  as manylinux/pure wheels unpacked into `/opt/mockyard/site` (on `PYTHONPATH`), and the
  mockyard and mockyard_emulators packages from the source tree.
- **jenkins** (`localhost/mockyard/jenkins:<core>-<inputs hash>`): stock `jenkins/jenkins` LTS
  (core and image in `data/jenkins-plugins.yaml`) plus one layer of pinned plugin files in
  `/usr/share/jenkins/ref/plugins`: the lock's `jenkins-plugin` files, the dependency closure
  `mockyard lock update` resolved from the declared top-level list (`jenkins_plugins.py`).

The tag hash covers every input that is the same for all platforms (base index digest, the
OS packages and the packages with their wheel hashes, tool pins, the source trees, the recipe
version), so one tag names the same build on arm64 and amd64.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import tarfile
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mockyard
import mockyard_emulators
from mockyard.core.runner import CommandRunner
from mockyard.fetch.cache import Cache
from mockyard.fetch.debs import DebSelection, deb_entries, elf_needed, is_elf
from mockyard.fetch.derive import (
    ConfigChanges,
    Entry,
    Layer,
    base_path_metadata,
    derive,
    file_entry,
    source_entry,
)
from mockyard.fetch.errors import FetchError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.layout import ensure_archive
from mockyard.fetch.lock import Lock, LockedFile, LockedImage, packaged_lock
from mockyard.fetch.oci import RegistryClient, parse_reference
from mockyard.fetch.wheels import (
    WheelTarget,
    load_uv_lock,
    runtime_closure,
    select_wheel,
    wheel_entries,
)


def _jenkins_declared() -> Any:
    from mockyard.fetch.jenkins_plugins import load_declared

    return load_declared()


RECIPES = ("emulators", "jenkins")
RECIPE_VERSION = 2  # 2: slim base + git from a pinned .deb (was python:3.12-bookworm)

PYTHON_BASE = (
    "docker.io/library/python:3.12-slim-bookworm"
    "@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
)
PYTHON_BASE_GLIBC = (2, 36)  # Debian bookworm
# Jenkins core, base image and top-level plugins: data/jenkins-plugins.yaml (jenkins_plugins.py).
JENKINS_BASE = _jenkins_declared().image
SUPPORTED_PLATFORMS = ("linux/arm64", "linux/amd64")

SITE = "opt/mockyard/site"
DEFAULT_PATH = "/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"
BIN = "opt/mockyard/bin"
PLUGIN_DIR = "usr/share/jenkins/ref/plugins"


@dataclass(frozen=True)
class DebPin:
    """A Debian binary package pinned per platform: (URL, sha256, size).

    URLs point at snapshot.debian.org's content-addressed `/file/<sha1>/<name>` paths, which
    never change or disappear (unlike `deb.debian.org/debian/pool/...`, where a file is
    removed once a newer version replaces it)."""

    name: str
    version: str
    files: dict[str, tuple[str, str, int]]
    selection: DebSelection
    layer: str = "Debian packages"
    """Packages with the same `layer` go into one image layer (in `OS_PACKAGES` order)."""

    def lock_files(self, platforms: Sequence[str]) -> list[LockedFile]:
        return [LockedFile(name=f"deb:{self.name}", url=self.files[p][0],
                           sha256=self.files[p][1], size=self.files[p][2],
                           purpose="os-package", platform=p, version=self.version)
                for p in platforms]


_SNAPSHOT = "https://snapshot.debian.org/file"
GIT_DEB = DebPin(
    name="git",
    version="1:2.39.5-0+deb12u3",  # bookworm; in the archive since 2025-10-19
    files={
        "linux/arm64": (
            f"{_SNAPSHOT}/b7f900d93bccff52b60c927aa6b558d843eabef3/"
            "git_2.39.5-0%2Bdeb12u3_arm64.deb",
            "435176549a9f5c8bbadaa126b64a036b38ea34ad9f3eb128dc40b8407a5b5620", 7152820),
        "linux/amd64": (
            f"{_SNAPSHOT}/2c939052f7ad1cd1bb8671f79fea6e287f1e4310/"
            "git_2.39.5-0%2Bdeb12u3_amd64.deb",
            "637a85ddd6247fab13bdd0592f2f39aff04ce4dbf0655d3ab553ac359a38ce6f", 7264380),
    },
    # Server side only: plumbing and `merge-tree` are builtins of `git`; http-backend execs
    # `git upload-pack` / `git receive-pack` from the exec path (`/usr/lib/git-core`). No
    # git-remote-http (the emulator is never an HTTP client: no libcurl), no perl/shell
    # commands, no sample hooks (core.hooksPath points at the emulator's own hook).
    selection=DebSelection(
        include=(
            "usr/bin/git",
            "usr/lib/git-core/git",
            "usr/lib/git-core/git-http-backend",
            "usr/lib/git-core/git-upload-pack",
            "usr/lib/git-core/git-receive-pack",
            "usr/share/git-core/templates/*",
            "usr/share/doc/git/copyright",
        ),
        exclude=("usr/share/git-core/templates/hooks", "usr/share/git-core/templates/hooks/*"),
        links={"usr/lib/git-core/git": "../../bin/git"},  # Debian ships two identical copies
    ),
    layer="git (server side)",
)


def _tool_selection(package: str, include: tuple[str, ...]) -> DebSelection:
    return DebSelection(include=(*include, f"usr/share/doc/{package}/copyright"))


def _tool(name: str, version: str, files: dict[str, tuple[str, str, int]],
          include: tuple[str, ...]) -> DebPin:
    return DebPin(name, version, files, _tool_selection(name, include), "debugging tools")


TOOL_DEBS = (
    _tool("curl", "7.88.1-10+deb12u15", {
        "linux/arm64": (f"{_SNAPSHOT}/40ae523f9e46332c9e4000214428f3c955efad27/"
                        "curl_7.88.1-10%2Bdeb12u15_arm64.deb",
                        "880d20cb636d2c36b2f57c58ab284b442a1680365b488d3e696c147c4d84ef25", 309524),
        "linux/amd64": (f"{_SNAPSHOT}/5f00909b0cdc08a212299dcc0b96dd14febb2eb9/"
                        "curl_7.88.1-10%2Bdeb12u15_amd64.deb",
                        "0dd9b6bf7a0bd11af2d68a52ec44c2a223fa7c11f9104c36ce1047e1137d4a8f", 315764),
    }, ("usr/bin/curl",)),
    _tool("libcurl4", "7.88.1-10+deb12u15", {
        "linux/arm64": (f"{_SNAPSHOT}/046d7b00ffe262b4e3fffeb42c4d44f86f76a1ef/"
                        "libcurl4_7.88.1-10%2Bdeb12u15_arm64.deb",
                        "e54bdd269c960b643ded903c3dbde36fe5d4d5f5b6389b47a0344d4a711cf70a", 367496),
        "linux/amd64": (f"{_SNAPSHOT}/524d91597b7d48c3fd0954bec58b434bdc1ed1af/"
                        "libcurl4_7.88.1-10%2Bdeb12u15_amd64.deb",
                        "3042904de01f9c4fbdcf1452b8f81abedcf2b015f9b9deba109063322b5bd68b", 392184),
    }, ("usr/lib/*",)),
    _tool("libbrotli1", "1.0.9-2+deb12u1", {
        "linux/arm64": (f"{_SNAPSHOT}/25131b8561aaf7e2bad7ac7adf1b4634d3c912ee/"
                        "libbrotli1_1.0.9-2%2Bdeb12u1_arm64.deb",
                        "131e62b9708da9aea88be990d275cb5c7b119e40beccf174c23ac8dc7246bb0f", 266740),
        "linux/amd64": (f"{_SNAPSHOT}/748f5d0796d7560856e9597bcf7e9a392a729711/"
                        "libbrotli1_1.0.9-2%2Bdeb12u1_amd64.deb",
                        "e27b3d655fa6fadd7a56f706687e94573c0af68b7d6df394a32a381a3a6c6d8b", 274704),
    }, ("usr/lib/*",)),
    _tool("libnghttp2-14", "1.52.0-1+deb12u3", {
        "linux/arm64": (f"{_SNAPSHOT}/3440c00264f13cf95cea2665fe80a9f48fce1381/"
                        "libnghttp2-14_1.52.0-1%2Bdeb12u3_arm64.deb",
                        "7767833033739adb2e2e374f2c4b36134d9f36fcdfe8e2aab7029bf850146da9", 68976),
        "linux/amd64": (f"{_SNAPSHOT}/e35bcaf0ddc405d51b4ce9db24957bfa3084dc96/"
                        "libnghttp2-14_1.52.0-1%2Bdeb12u3_amd64.deb",
                        "5a5736cee57e51c1baed869979e6ecdbc6495e939e33203d6cfe3b6e5a149e3f", 72404),
    }, ("usr/lib/*",)),
    _tool("libpsl5", "0.21.2-1", {
        "linux/arm64": (f"{_SNAPSHOT}/fc66247e59586f614bb04f3d51c77e081f6a97de/"
                        "libpsl5_0.21.2-1_arm64.deb",
                        "90a68e4a6d9eb95abee32595762dbf67974f13c158e4ce4a05c7c2b54440db73", 58600),
        "linux/amd64": (f"{_SNAPSHOT}/5f166223c231b245d50f3021fbb22d43f683aa04/"
                        "libpsl5_0.21.2-1_amd64.deb",
                        "4f0d35610204e4e754b057748719744114621f2f6f4202d846c314860a981afb", 58684),
    }, ("usr/lib/*",)),
    _tool("librtmp1", "2.4+20151223.gitfa8646d.1-2+b2", {
        "linux/arm64": (f"{_SNAPSHOT}/4763ac90651a0659760fdfd5991bf2e838473a6b/"
                        "librtmp1_2.4%2B20151223.gitfa8646d.1-2%2Bb2_arm64.deb",
                        "a3a1a6e4b02bcd3254e932b1972ed744082fd7dd5cc1545eec3dd3d539ce6c93", 59364),
        "linux/amd64": (f"{_SNAPSHOT}/529016adaf5f7b70271308d4a50070add2c10514/"
                        "librtmp1_2.4%2B20151223.gitfa8646d.1-2%2Bb2_amd64.deb",
                        "e1f69020dc2c466e421ec6a58406b643be8b5c382abf0f8989011c1d3df91c87", 60824),
    }, ("usr/lib/*",)),
    _tool("libssh2-1", "1.10.0-3+deb12u1", {
        "linux/arm64": (f"{_SNAPSHOT}/221cc32952bd290c02161306cc7fde06b5d868ba/"
                        "libssh2-1_1.10.0-3%2Bdeb12u1_arm64.deb",
                        "72db6dc64cb0dd4c8a6b0f1b998063338956a7b3eb8a27125beb27bee0d7cc46", 169420),
        "linux/amd64": (f"{_SNAPSHOT}/dc2f82fddaccf5a450af68a66571647bf3b158d2/"
                        "libssh2-1_1.10.0-3%2Bdeb12u1_amd64.deb",
                        "fff72a194e493f88e100a2567e22472bb4ab828d429c2956965c6f2f134f1b3a", 175976),
    }, ("usr/lib/*",)),
    _tool("libldap-2.5-0", "2.5.13+dfsg-5", {
        "linux/arm64": (f"{_SNAPSHOT}/738f107432409c1362f431734b810ddbea1b913d/"
                        "libldap-2.5-0_2.5.13%2Bdfsg-5_arm64.deb",
                        "71e6ae4291a20db999c62cd0a4f30a92a799c46b99205d5e787d4acd7c343b91", 170832),
        "linux/amd64": (f"{_SNAPSHOT}/b7837c3a177a951bb43644b0e43db78565dcf500/"
                        "libldap-2.5-0_2.5.13%2Bdfsg-5_amd64.deb",
                        "4b6c30f6554149c594628d945edc6003f0eea8d0cc1341638c0e71375db147ed", 183248),
    }, ("usr/lib/*",)),
    _tool("libsasl2-2", "2.1.28+dfsg-10+deb12u1", {
        "linux/arm64": (f"{_SNAPSHOT}/4d831878d3448650a153d4e21fddbb23266b21ff/"
                        "libsasl2-2_2.1.28%2Bdfsg-10%2Bdeb12u1_arm64.deb",
                        "b3686e0815d99e5ca6ce9234e486ca0ecd373d491e34457c3b9cba5c6dbba287", 58272),
        "linux/amd64": (f"{_SNAPSHOT}/0668bbbf6e02a2e644fcd50f8d2482f682aeb4c3/"
                        "libsasl2-2_2.1.28%2Bdfsg-10%2Bdeb12u1_amd64.deb",
                        "d6f20408e2be92ebd9f5e3b1c1935b075efb3f03abb5f48f7b991a0ad3e2d6a5", 59908),
    }, ("usr/lib/*",)),
    _tool("libsasl2-modules-db", "2.1.28+dfsg-10+deb12u1", {
        "linux/arm64": (f"{_SNAPSHOT}/8a0ea1d579d8f8959af16442b7dd3cbc1aacf61d/"
                        "libsasl2-modules-db_2.1.28%2Bdfsg-10%2Bdeb12u1_arm64.deb",
                        "37d5834fa07d30275b75dc1ec2ccf43f9ce55d0885bb846db7cf04c98da30ae5", 20992),
        "linux/amd64": (f"{_SNAPSHOT}/c68bcf5ffd5e7a5d6fe0f40872e840a1dd3573cb/"
                        "libsasl2-modules-db_2.1.28%2Bdfsg-10%2Bdeb12u1_amd64.deb",
                        "6c86ca8fe9a7d652e618874b8753b4b6ec6b42ed7649b3f388e38d0a99047ba5", 20524),
    }, ("usr/lib/*",)),
    _tool("less", "590-2.1~deb12u2", {
        "linux/arm64": (f"{_SNAPSHOT}/0439d75787ce1c180405aeae27a24bc251e994df/"
                        "less_590-2.1~deb12u2_arm64.deb",
                        "eb430d92921f98b163031ee3ac81a96110d1f20bd84f67faab06dad50c75d744", 128172),
        "linux/amd64": (f"{_SNAPSHOT}/42ca21073393937bf507e29a6c18d2c964d49835/"
                        "less_590-2.1~deb12u2_amd64.deb",
                        "3c4ee8ce5e0f625e1169da9584e309c375a8a68e22de5821461d14446825cc1a", 132044),
    }, ("usr/bin/less*",)),
    _tool("procps", "2:4.0.2-3", {
        "linux/arm64": (f"{_SNAPSHOT}/ef64c8e2749dd60f2fda6ab9906118bce6df48d7/"
                        "procps_4.0.2-3_arm64.deb",
                        "94414d947f009b55d50e2adf19d92038998bf7fa9ec553b1b6167fb02b5c1855", 698228),
        "linux/amd64": (f"{_SNAPSHOT}/896704b4f92964528063d13680fcf49d663e85ea/"
                        "procps_4.0.2-3_amd64.deb",
                        "d9d0e75779cb79af869181f17b93c5c263a2b89cac6a0193c436160a4483ddc1", 708712),
    }, ("bin/*", "usr/bin/*")),
    _tool("libproc2-0", "2:4.0.2-3", {
        "linux/arm64": (f"{_SNAPSHOT}/b88e694af19d68079967066d69a2580bc899c9cd/"
                        "libproc2-0_4.0.2-3_arm64.deb",
                        "d2d31e0f862dd60a813e245024d00cf47deb6465fd42122543824652487224be", 60116),
        "linux/amd64": (f"{_SNAPSHOT}/1e08d97cb586ff155ec9e64e0d9b6a22bc30b8a5/"
                        "libproc2-0_4.0.2-3_amd64.deb",
                        "e82ba5d01929eafb8b9954606a3c38b0332a987c2b3432388b4ee7365e54deae", 62804),
    }, ("lib/*",)),
)
"""Debugging comfort for `kubectl exec` into the emulator Pod: `curl` (with the libraries
`libcurl4` needs that the slim base lacks), `less` and `procps` (`ps`, `top`, `free`,
`pgrep`, `kill`, `watch`, ...). Debian bookworm, the versions apt resolves against
`python:3.12-slim-bookworm` on 2026-11-13; about 7.5 MB unpacked. Only the binaries,
libraries and copyright files are unpacked (no man pages, `/etc` defaults or init scripts)."""
OS_PACKAGES = (GIT_DEB, *TOOL_DEBS)
HOOK_COMMANDS = ("sh", "cat", "mv")
"""What the GHES post-receive hook runs (ghes/hooks.py); must be in the base image."""
_LIB_DIRS = {"linux/arm64": ("usr/lib/aarch64-linux-gnu", "lib/aarch64-linux-gnu"),
             "linux/amd64": ("usr/lib/x86_64-linux-gnu", "lib/x86_64-linux-gnu")}

KUBECTL_VERSION = "v1.31.14"
KUBECTL_SHA256 = {
    "linux/arm64": "3abb0c2d7121e1833831f56fd857a93de386e76d14b64baf86220d0afe495209",
    "linux/amd64": "8791ec7c8966b61420d55103a5fb948de9f0ca3d7306d789734975ad9704bdb0",
}
KUSTOMIZE_VERSION = "v5.8.3"
KUSTOMIZE_SHA256 = {
    "linux/arm64": "9867b76482cfc6d25b546abc1d2b5a32bd137505aba640649b4b378f64f6d68f",
    "linux/amd64": "cb9e31198d3f63b44848bd0afc4c8efc56e6cfef9c93a4a39a211940e6decd61",
}


def kubectl_url(platform: str) -> str:
    return f"https://dl.k8s.io/release/{KUBECTL_VERSION}/bin/linux/{_arch(platform)}/kubectl"


def kustomize_url(platform: str) -> str:
    v = KUSTOMIZE_VERSION
    return (f"https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2F{v}/"
            f"kustomize_{v}_linux_{_arch(platform)}.tar.gz")


def _arch(platform: str) -> str:
    if platform not in SUPPORTED_PLATFORMS:
        raise FetchError(f"recipes support {', '.join(SUPPORTED_PLATFORMS)}, not {platform}")
    return platform.split("/")[1]


def default_source_dir() -> Path:
    return Path(mockyard.__file__).resolve().parent


def default_emulators_dir() -> Path:
    return Path(mockyard_emulators.__file__).resolve().parent


PACKAGED_UV_LOCK = "_uv.lock"
"""Mockyard's own `uv.lock` inside an installed wheel (pyproject.toml force-include)."""


def default_uv_lock(workspace: Path | None = None) -> Path:
    """Mockyard's own `uv.lock`, which pins the emulator image's Python dependencies: the
    repository's file in a source checkout, the copy shipped in the wheel otherwise. Never the
    consumer project's `uv.lock` (`workspace` is accepted for callers and not used)."""
    source = default_source_dir()
    project = source.parent.parent  # src/mockyard -> project root
    if source.parent.name == "src" and (project / "pyproject.toml").is_file():
        candidate = project / "uv.lock"
        if candidate.is_file():
            return candidate
    return source / PACKAGED_UV_LOCK


@dataclass
class BuildContext:
    client: RegistryClient
    lock: Lock = field(default_factory=packaged_lock)
    uv_lock: Path | None = None
    source_dir: Path = field(default_factory=default_source_dir)
    emulators_dir: Path = field(default_factory=default_emulators_dir)
    version: str = mockyard.__version__

    @property
    def fetcher(self) -> Fetcher:
        return self.client.fetcher

    @property
    def cache(self) -> Cache:
        return self.client.cache


@dataclass
class BuiltImage:
    recipe: str
    name: str
    platform: str
    manifest_digest: str
    config_digest: str
    size: int
    layers: list[dict[str, Any]]
    inputs_hash: str
    seconds: float
    details: dict[str, Any] = field(default_factory=dict)
    cache: Cache | None = field(default=None, repr=False, compare=False)

    @property
    def archive(self) -> Path:
        """A loadable archive of the image (`image build --load`), written on first use: the
        nodes pull the image from the cache through the registry proxy, not from an archive."""
        if self.cache is None:
            raise FetchError(f"{self.name}: built without a cache, no archive")
        return ensure_archive(self.cache, self.manifest_digest, self.platform, [self.name])

    def to_dict(self) -> dict[str, Any]:
        return {"recipe": self.recipe, "name": self.name, "platform": self.platform,
                "manifest_digest": self.manifest_digest, "config_digest": self.config_digest,
                "archive": str(self.archive), "size": self.size, "layers": self.layers,
                "inputs_hash": self.inputs_hash, "seconds": round(self.seconds, 2),
                **self.details}


# ------------------------------------------------------------------------------- inputs


DOC_DIRS = ("_docs", "_skill", PACKAGED_UV_LOCK)
"""What an installed wheel carries beyond the source tree (pyproject.toml force-include): the
docs for `mockyard docs`, the skill, and Mockyard's `uv.lock`. The emulator image does not need
them, and leaving them out keeps the image tag the same for a docs-only change and the same
from a checkout as from an installed wheel."""


def _source_files(source_dir: Path) -> list[tuple[str, Path]]:
    out = []
    for p in sorted(source_dir.rglob("*")):
        rel = p.relative_to(source_dir).as_posix()
        if "__pycache__" in rel.split("/") or p.suffix in (".pyc", ".pyo") or p.name == ".DS_Store":
            continue
        if rel.split("/", 1)[0] in DOC_DIRS:  # documentation of an installed wheel
            continue
        if p.is_symlink():
            raise FetchError(f"symlink in the package source tree: {p}")
        if p.is_file():
            out.append((rel, p))
    return out


def source_tree_digest(source_dir: Path) -> str:
    h = hashlib.sha256()
    for rel, p in _source_files(source_dir):
        h.update(rel.encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def _python_version(config: dict[str, Any]) -> tuple[int, int, int]:
    for item in (config.get("config") or {}).get("Env") or []:
        if item.startswith("PYTHON_VERSION="):
            parts = [int(x) for x in item.split("=", 1)[1].split(".")[:3] if x.isdigit()]
            parts += [0] * (3 - len(parts))
            return parts[0], parts[1], parts[2]
    return 3, 12, 0


def _base_env(config: dict[str, Any], key: str) -> str | None:
    for item in (config.get("config") or {}).get("Env") or []:
        k, _, v = item.partition("=")
        if k == key:
            return v
    return None


def _target(platform: str, python: tuple[int, int, int] = (3, 12, 0)) -> WheelTarget:
    return WheelTarget.for_platform(platform, python, PYTHON_BASE_GLIBC)


def wheel_plan(uv_lock: Path, platform: str,
               python: tuple[int, int, int] = (3, 12, 0)) -> list[tuple[str, str, Any]]:
    """(package, version, Wheel) for every runtime dependency on `platform`."""
    packages = load_uv_lock(uv_lock)
    target = _target(platform, python)
    return [(p.name, p.version, select_wheel(p, target))
            for p in runtime_closure(packages, "mockyard", target)]


def emulators_inputs_hash(ctx: BuildContext) -> str:
    uv = ctx.uv_lock or default_uv_lock(Path.cwd())
    packages = load_uv_lock(uv)
    closure = sorted({p.name for plat in SUPPORTED_PLATFORMS
                      for p in runtime_closure(packages, "mockyard", _target(plat))})
    spec = {
        "recipe": ["emulators", RECIPE_VERSION],
        "base": PYTHON_BASE,
        "packages": [[n, packages[n].version, sorted(w.sha256 for w in packages[n].wheels)]
                     for n in closure],
        "os_packages": [[d.name, d.version, sorted(f[1] for f in d.files.values()),
                         list(d.selection.include), list(d.selection.exclude),
                         sorted(d.selection.links.items()), d.layer] for d in OS_PACKAGES],
        "tools": [KUBECTL_VERSION, KUBECTL_SHA256, KUSTOMIZE_VERSION, KUSTOMIZE_SHA256],
        "source": [source_tree_digest(d) for d in (ctx.source_dir, ctx.emulators_dir)],
        "version": ctx.version,
    }
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]


def emulators_name(ctx: BuildContext) -> str:
    return f"localhost/mockyard/emulators:{ctx.version}-{emulators_inputs_hash(ctx)}"


def recipe_inputs(recipe: str, *, platforms: Sequence[str], uv_lock: Path | None,
                  lock: Lock | None = None) -> Lock:
    """Lock entries a recipe needs (to merge into an environment lock for fetch and bundles).

    Image platform digests are left for `lock update` to fill in."""
    if recipe == "emulators":
        base = parse_reference(PYTHON_BASE)
        files: list[LockedFile] = []
        for p in platforms:
            for deb in OS_PACKAGES:
                files += deb.lock_files([p])
            files.append(LockedFile(name="kubectl", url=kubectl_url(p), sha256=KUBECTL_SHA256[p],
                                    purpose="tool", platform=p, version=KUBECTL_VERSION))
            files.append(LockedFile(name="kustomize", url=kustomize_url(p),
                                    sha256=KUSTOMIZE_SHA256[p], purpose="tool", platform=p,
                                    version=KUSTOMIZE_VERSION))
            if uv_lock is not None:
                for name, version, wheel in wheel_plan(uv_lock, p):
                    pure = wheel.filename.endswith("-none-any.whl")
                    files.append(LockedFile(name=f"wheel:{name}", url=wheel.url,
                                            sha256=wheel.sha256, size=wheel.size,
                                            purpose="python-wheel",
                                            platform=None if pure else p, version=version))
        merged = Lock(images=[LockedImage(ref=base.tagged, digest=base.digest)])
        return merged.merge(Lock(files=_dedupe(files)))
    if recipe == "jenkins":
        base = parse_reference(JENKINS_BASE)
        plugins = (lock.files_for("jenkins-plugin") if lock else []) or \
            packaged_lock().files_for("jenkins-plugin")
        return Lock(images=[LockedImage(ref=base.tagged, digest=base.digest)], files=plugins)
    raise FetchError(f"unknown recipe {recipe!r}", hint=f"recipes: {', '.join(RECIPES)}")


def _dedupe(files: list[LockedFile]) -> list[LockedFile]:
    seen: dict[tuple[str, str], LockedFile] = {}
    for f in files:
        seen.setdefault(f.key(), f)
    return list(seen.values())


# -------------------------------------------------------------------------------- builds


def _kustomize_binary(path: Path) -> bytes:
    with tarfile.open(path, "r:gz") as tf:
        for ti in tf:
            if ti.isfile() and ti.name.rsplit("/", 1)[-1] == "kustomize":
                f = tf.extractfile(ti)
                if f:
                    return f.read()
    raise FetchError(f"no kustomize binary in {kustomize_url('linux/arm64')} archive")


def _dist_info(version: str) -> list[Entry]:
    meta = (f"Metadata-Version: 2.1\nName: mockyard\nVersion: {version}\n"
            "Summary: Mock-first, multi-cluster CI/CD test environment\n").encode()
    d = f"{SITE}/mockyard-{version}.dist-info"
    return [file_entry(f"{d}/METADATA", meta), file_entry(f"{d}/INSTALLER", b"mockyard-recipe\n")]


def _candidates(path: str, platform: str) -> list[str]:
    """Where a soname (no `/`) or an absolute path (the ELF interpreter, a command) can live
    in a merged-/usr Debian image (`/lib`, `/lib64`, `/bin` are links into `/usr`)."""
    if "/" not in path:
        return [f"{d}/{path}" for d in _LIB_DIRS[platform]] + [f"usr/lib/{path}",
                                                                f"usr/local/lib/{path}"]
    p = path.strip("/")
    return [p] + ([f"usr/{p}"] if p.split("/", 1)[0] in ("lib", "lib64", "bin", "sbin") else [])


def check_runtime_needs(cache: Cache, base: Any, entries: Sequence[Entry],
                        platform: str) -> dict[str, list[str]]:
    """Every library and interpreter the ELF files in `entries` need, and the hook's commands,
    must be in the base image or in `entries`. Returns {binary: needed} for the report."""
    shipped = {e.path for e in entries}
    wants: dict[str, list[str]] = {}  # need -> who
    report: dict[str, list[str]] = {}
    for e in entries:
        if e.kind != "file":
            continue
        data = e.data if e.data is not None else e.source.read_bytes() if e.source else b""
        if not is_elf(data):
            continue
        info = elf_needed(data, what=f"/{e.path}")
        if info.platform != platform:
            raise FetchError(f"/{e.path} is a {info.platform} binary, building for {platform}")
        needs = [*info.needed, *([info.interpreter] if info.interpreter else [])]
        report[e.path] = needs
        for n in needs:
            wants.setdefault(n, []).append(f"/{e.path}")
    for cmd in HOOK_COMMANDS:
        wants.setdefault(f"/usr/bin/{cmd}", []).append("the GHES post-receive hook")
    cands = {n: _candidates(n, platform) for n in wants}
    meta = base_path_metadata(cache, base.manifest, [c for cs in cands.values() for c in cs])
    missing = [n for n, cs in cands.items()
               if not any(meta.get(c) is not None or c in shipped for c in cs)]
    if missing:
        detail = "; ".join(f"{n} (needed by {', '.join(wants[n])})" for n in sorted(missing))
        raise FetchError(f"the emulator base image lacks {detail}",
                         hint="add the Debian package that provides it to OS_PACKAGES")
    return report


_DEB_MEMO_VERSION = 1


def cached_deb_entries(cache: Cache, path: Path, sha256: str, selection: DebSelection,
                       what: str) -> list[Entry]:
    """`deb_entries`, memoised under `<cache>/derived/debs/`: the selected files are stored as
    blobs, so a warm build does not decompress the package again."""
    key = hashlib.sha256(json.dumps(
        [_DEB_MEMO_VERSION, sha256, list(selection.include), list(selection.exclude),
         sorted(selection.links.items())]).encode()).hexdigest()
    memo = cache.derived_dir / "debs" / f"{key}.json"
    if memo.is_file():
        rows = json.loads(memo.read_text())
        if all(not r["digest"] or cache.has(r["digest"]) for r in rows):
            return [Entry(r["path"], r["kind"], source=cache.path(r["digest"])
                          if r["digest"] else None, mode=r["mode"], uid=r["uid"], gid=r["gid"],
                          target=r["target"]) for r in rows]
    entries = deb_entries(path, selection, what=what)
    rows = []
    for e in (x.normalized() for x in entries):
        digest = cache.put_bytes(e.data) if e.kind == "file" and e.data is not None else ""
        rows.append({"path": e.path, "kind": e.kind, "mode": e.mode, "uid": e.uid,
                     "gid": e.gid, "target": e.target, "digest": digest})
    memo.parent.mkdir(parents=True, exist_ok=True)
    tmp = memo.with_name(f".{memo.name}.tmp")
    tmp.write_text(json.dumps(rows))
    tmp.replace(memo)
    return entries


_MERGED_USR = ("bin", "sbin", "lib", "lib64")


def merged_usr(cache: Cache, base: Any, entries: Sequence[Entry]) -> list[Entry]:
    """Move `/bin/x`, `/lib/x`, ... to `/usr/bin/x`, ... where the base links those top-level
    directories into `/usr` (Debian 12 is merged-/usr; a layer must not write through a link,
    and some packages still ship `/bin/ps` or `/lib/<triplet>/...`)."""
    meta = base_path_metadata(cache, base.manifest, _MERGED_USR)
    moved = {d for d in _MERGED_USR if (m := meta.get(d)) is not None and m.kind == "symlink"
             and m.target.strip("/").removeprefix("./") == f"usr/{d}"}
    out = []
    for e in entries:
        top, _, rest = e.path.partition("/")
        if top in moved and rest:
            e = dataclasses.replace(e, path=f"usr/{e.path}")
        out.append(e)
    return out


def os_package_layers(ctx: BuildContext, base: Any,
                      platform: str) -> tuple[list[Layer], dict[str, Any]]:
    """One layer per `DebPin.layer` group; checks the ELF needs of all of them together."""
    groups: dict[str, tuple[list[Entry], list[str]]] = {}
    for deb in OS_PACKAGES:
        url, sha, size = deb.files[platform]
        path = ctx.fetcher.download(url, sha256=sha, size=size,
                                    what=f"{deb.name} {deb.version} {platform} (.deb)")
        entries, names = groups.setdefault(deb.layer, ([], []))
        entries += merged_usr(ctx.cache, base, cached_deb_entries(
            ctx.cache, path, sha, deb.selection, f"{deb.name}_{deb.version}"))
        names.append(f"{deb.name} {deb.version}")
    every = [e for entries, _ in groups.values() for e in entries]
    needs = check_runtime_needs(ctx.cache, base, every, platform)
    layers = [Layer(tuple(entries), f"mockyard: {label}: Debian {', '.join(names)}")
              for label, (entries, names) in groups.items()]
    return layers, {"os_packages": [n for _, names in groups.values() for n in names],
                    "elf_needs": needs}


def build_emulators(ctx: BuildContext, platform: str) -> BuiltImage:
    start = time.monotonic()
    _arch(platform)
    base = ctx.client.pull(PYTHON_BASE, platform)
    python = _python_version(base.config)
    py_short = f"{python[0]}.{python[1]}"
    if py_short != "3.12":
        raise FetchError(f"base image has Python {py_short}, the recipe expects 3.12")

    os_layers, os_details = os_package_layers(ctx, base, platform)
    kubectl = ctx.fetcher.download(kubectl_url(platform), sha256=KUBECTL_SHA256[platform],
                                   what=f"kubectl {KUBECTL_VERSION} {platform}")
    kustomize_tgz = ctx.fetcher.download(kustomize_url(platform),
                                         sha256=KUSTOMIZE_SHA256[platform],
                                         what=f"kustomize {KUSTOMIZE_VERSION} {platform}")
    tools = Layer(
        (source_entry("usr/local/bin/kubectl", kubectl, 0o755),
         file_entry("usr/local/bin/kustomize", _kustomize_binary(kustomize_tgz), 0o755)),
        f"mockyard: kubectl {KUBECTL_VERSION}, kustomize {KUSTOMIZE_VERSION}",
    )

    uv_lock = ctx.uv_lock or default_uv_lock(Path.cwd())
    plan = wheel_plan(uv_lock, platform, python)
    dep_entries: list[Entry] = []
    selected = []
    for name, version, wheel in plan:
        path = ctx.fetcher.download(wheel.url, sha256=wheel.sha256, size=wheel.size,
                                    what=wheel.filename)
        dep_entries += wheel_entries(path, SITE, bin_dir=BIN, python="/usr/local/bin/python3")
        selected.append({"package": name, "version": version, "wheel": wheel.filename})
    deps = Layer(tuple(dep_entries),
                 f"mockyard: {len(plan)} runtime wheels from uv.lock into /{SITE}")

    app_entries = [source_entry(f"{SITE}/{package}/{rel}", p)
                   for package, tree in (("mockyard", ctx.source_dir),
                                         ("mockyard_emulators", ctx.emulators_dir))
                   for rel, p in _source_files(tree)]
    app_entries += _dist_info(ctx.version)
    app = Layer(tuple(app_entries), f"mockyard {ctx.version} packages from the source tree")

    name = emulators_name(ctx)
    inputs_hash = name.rsplit("-", 1)[1]
    derived = derive(
        ctx.cache, base, [*os_layers, tools, deps, app],
        ConfigChanges(
            env={"PYTHONPATH": f"/{SITE}", "PYTHONDONTWRITEBYTECODE": "1",
                 "PATH": f"/{BIN}:" + (_base_env(base.config, "PATH") or DEFAULT_PATH),
                 "MOCKYARD_IMAGE": name},
            workdir="/opt/mockyard",
            labels={"org.opencontainers.image.title": "mockyard emulators",
                    "org.opencontainers.image.version": ctx.version,
                    "io.mockyard.inputs": inputs_hash},
        ),
        base_name=parse_reference(PYTHON_BASE).tagged,
    )
    ctx.cache.record_ref(name, derived.manifest_digest)
    return BuiltImage(
        "emulators", name, platform, derived.manifest_digest, derived.config_digest,
        derived.size,
        [{"comment": layer.comment, "size": b.size, "digest": b.digest}
         for layer, b in zip([*os_layers, tools, deps, app], derived.layers, strict=True)],
        inputs_hash, time.monotonic() - start,
        {"wheels": selected, "python": ".".join(map(str, python)), **os_details}, ctx.cache,
    )


def jenkins_inputs_hash(plugins: Sequence[LockedFile]) -> str:
    spec = {"recipe": ["jenkins", RECIPE_VERSION], "base": JENKINS_BASE,
            "plugins": sorted([p.name, p.version or "", p.sha256 or ""] for p in plugins)}
    return hashlib.sha256(json.dumps(spec).encode()).hexdigest()[:12]


def build_jenkins(ctx: BuildContext, platform: str) -> BuiltImage:
    start = time.monotonic()
    _arch(platform)
    plugins = ctx.lock.files_for("jenkins-plugin")
    if not plugins:
        raise FetchError("the lock has no jenkins-plugin files",
                         hint="seed the lock from the packaged default (`mockyard lock update`)")
    unpinned = [p.name for p in plugins if not p.sha256]
    if unpinned:
        raise FetchError(f"jenkins plugins without sha256: {', '.join(unpinned)}",
                         hint="run `mockyard lock update`")
    def get(p: LockedFile) -> Path:
        return ctx.fetcher.download(p.url, sha256=p.sha256, size=p.size,
                                    what=f"jenkins plugin {p.name} {p.version}")

    with ThreadPoolExecutor(max_workers=6) as ex:
        paths = list(ex.map(get, plugins))
    base = ctx.client.pull(JENKINS_BASE, platform)
    entries = [source_entry(f"{PLUGIN_DIR}/{p.name}.jpi", path, 0o644, uid=1000, gid=0)
               for p, path in zip(plugins, paths, strict=True)]
    layer = Layer(tuple(entries), f"mockyard: {len(plugins)} pinned Jenkins plugins")
    inputs_hash = jenkins_inputs_hash(plugins)
    tag = parse_reference(JENKINS_BASE).tag or "lts"
    name = f"localhost/mockyard/jenkins:{tag.split('-', 1)[0]}-{inputs_hash}"
    derived = derive(
        ctx.cache, base, [layer],
        ConfigChanges(labels={"io.mockyard.inputs": inputs_hash}),
        base_name=parse_reference(JENKINS_BASE).tagged,
    )
    ctx.cache.record_ref(name, derived.manifest_digest)
    return BuiltImage(
        "jenkins", name, platform, derived.manifest_digest, derived.config_digest,
        derived.size,
        [{"comment": layer.comment, "size": derived.layers[0].size,
          "digest": derived.layers[0].digest}],
        inputs_hash, time.monotonic() - start, {"plugins": len(plugins)}, ctx.cache,
    )


def build(ctx: BuildContext, recipe: str, platform: str) -> BuiltImage:
    if recipe == "emulators":
        return build_emulators(ctx, platform)
    if recipe == "jenkins":
        return build_jenkins(ctx, platform)
    raise FetchError(f"unknown recipe {recipe!r}", hint=f"recipes: {', '.join(RECIPES)}")


def load_archive(archive: Path, engine: str, runner: CommandRunner | None = None) -> list[str]:
    """`podman|docker load -i archive`; returns the loaded names."""
    if engine not in ("podman", "docker"):
        raise FetchError(f"unknown container engine {engine!r}")
    res = (runner or CommandRunner()).run([engine, "load", "-i", str(archive)], timeout=1800)
    return [line.split(":", 1)[1].strip() for line in res.stdout.splitlines()
            if line.startswith("Loaded image")]
