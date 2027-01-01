from __future__ import annotations

import argparse
import dataclasses
import gzip
import io
import json
import re
import tarfile
import zipfile
from pathlib import Path

import pytest

from mockyard.fetch import cli, recipes
from mockyard.fetch.cache import Cache, sha256_bytes
from mockyard.fetch.curl import Curl
from mockyard.fetch.debs import DebSelection
from mockyard.fetch.doctor import curl_backend, mask_proxy
from mockyard.fetch.errors import FetchError
from mockyard.fetch.fetcher import Fetcher
from mockyard.fetch.lock import Lock, LockedFile, save_lock
from mockyard.fetch.oci import RegistryClient

from .fakeregistry import FakeServer, add_image
from .test_debs import deb, elf


def _members(client: RegistryClient, digest: str) -> dict[str, tarfile.TarInfo]:
    raw = gzip.decompress(client.cache.read_bytes(digest))
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        return {m.name: m for m in tf.getmembers()}


def test_jenkins_recipe_adds_plugin_layer(server: FakeServer, client: RegistryClient,
                                          monkeypatch: pytest.MonkeyPatch):
    img = add_image(server.state, "jenkins/jenkins", "2.426.1-lts-jdk17",
                    dirs={"usr": (0o755, 0, 0), "usr/share": (0o755, 0, 0),
                          "usr/share/jenkins": (0o755, 0, 0),
                          "usr/share/jenkins/ref": (0o755, 1000, 0),
                          "usr/share/jenkins/ref/plugins": (0o755, 1000, 0)})
    monkeypatch.setattr(recipes, "JENKINS_BASE",
                        f"{server.host}/jenkins/jenkins:2.426.1-lts-jdk17@{img.index_digest}")
    plugins = []
    for name in ("git", "workflow-job"):
        data = f"jpi {name}".encode()
        server.state.files[f"{name}.hpi"] = data
        plugins.append(LockedFile(name=name, version="1.0", url=f"{server.url}/files/{name}.hpi",
                                  sha256=sha256_bytes(data), purpose="jenkins-plugin"))
    ctx = recipes.BuildContext(client=client, lock=Lock(files=plugins))
    built = recipes.build_jenkins(ctx, "linux/arm64")
    assert built.name.startswith("localhost/mockyard/jenkins:2.426.1-")
    members = _members(client, built.layers[0]["digest"])
    jpi = members["usr/share/jenkins/ref/plugins/git.jpi"]
    assert (jpi.uid, jpi.gid, jpi.mode) == (1000, 0, 0o644)
    assert members["usr/share/jenkins/ref"].uid == 1000  # base metadata kept
    again = recipes.build_jenkins(ctx, "linux/arm64")
    assert again.manifest_digest == built.manifest_digest and again.archive == built.archive


def _wheel(name: str, files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{name}-1.0.dist-info/METADATA", f"Name: {name}\n")
        for k, v in files.items():
            zf.writestr(k, v)
    return buf.getvalue()


BASE_LIBS = {"usr/lib/aarch64-linux-gnu/libz.so.1": b"z", "usr/lib/aarch64-linux-gnu/libc.so.6":
             b"c", "usr/lib/ld-linux-aarch64.so.1": b"ld", "usr/bin/sh": b"sh",
             "usr/bin/cat": b"cat", "usr/bin/mv": b"mv"}


def _emulator_inputs(server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
                     base_files: dict[str, bytes] | None = None,
                     git_binary: bytes | None = None) -> recipes.BuildContext:
    """A fake slim base, a fake git .deb, kubectl/kustomize and one wheel, all served locally."""
    img = add_image(server.state, "library/python", "3.12-slim-bookworm",
                    platforms=("linux/arm64",),
                    layer_files=dict(BASE_LIBS if base_files is None else base_files),
                    dirs={"usr": (0o755, 0, 0), "usr/local": (0o755, 0, 0),
                          "usr/local/bin": (0o755, 0, 0), "usr/bin": (0o755, 0, 0),
                          "usr/lib": (0o755, 0, 0)},
                    symlinks={"lib": "usr/lib", "bin": "usr/bin"})
    monkeypatch.setattr(recipes, "PYTHON_BASE",
                        f"{server.host}/library/python:3.12-slim-bookworm@{img.index_digest}")
    monkeypatch.setattr(recipes, "_python_version", lambda cfg: (3, 12, 9))
    git_elf = git_binary if git_binary is not None else elf()
    core = "./usr/lib/git-core"
    pkg = deb(tmp_path, [("file", "./usr/bin/git", git_elf),
                         ("file", f"{core}/git", git_elf),
                         ("file", f"{core}/git-http-backend", elf(needed=("libz.so.1",))),
                         ("sym", f"{core}/git-upload-pack", "git"),
                         ("file", f"{core}/git-remote-http", elf(needed=("libcurl.so",))),
                         ("file", "./usr/share/perl5/Git.pm", b"perl"),
                         ("file", "./bin/ps", elf(needed=("libc.so.6",))),  # not merged-/usr
                         ("dir", "./usr/share/git-core/templates/branches/", b"")],
              name="git.deb", mode=0o755)
    server.state.files["git.deb"] = pkg.read_bytes()
    pin = recipes.DebPin("git", "1:2.39.5-0+deb12u3", {"linux/arm64": (
        f"{server.url}/files/git.deb", sha256_bytes(pkg.read_bytes())[7:], pkg.stat().st_size)},
        DebSelection(include=("usr/bin/git", "usr/lib/git-core/git",
                              "usr/lib/git-core/git-http-backend",
                              "usr/lib/git-core/git-upload-pack",
                              "usr/share/git-core/templates/*", "bin/ps"),
                     links={"usr/lib/git-core/git": "../../bin/git"}))
    monkeypatch.setattr(recipes, "OS_PACKAGES", (pin,))
    kubectl = b"\x7fELF kubectl"
    kz = io.BytesIO()
    with tarfile.open(fileobj=kz, mode="w:gz") as tf:
        ti = tarfile.TarInfo("kustomize")
        ti.size = 10
        tf.addfile(ti, io.BytesIO(b"kustomize!"))
    server.state.files["kubectl"] = kubectl
    server.state.files["kustomize.tgz"] = kz.getvalue()
    monkeypatch.setattr(recipes, "kubectl_url", lambda p: f"{server.url}/files/kubectl")
    monkeypatch.setattr(recipes, "kustomize_url", lambda p: f"{server.url}/files/kustomize.tgz")
    monkeypatch.setattr(recipes, "KUBECTL_SHA256", {"linux/arm64": sha256_bytes(kubectl)[7:]})
    monkeypatch.setattr(recipes, "KUSTOMIZE_SHA256",
                        {"linux/arm64": sha256_bytes(kz.getvalue())[7:]})
    whl = _wheel("lib", {"lib/__init__.py": b"x=1\n"})
    server.state.files["lib-1.0-py3-none-any.whl"] = whl
    whl_url = f"{server.url}/files/lib-1.0-py3-none-any.whl"
    (tmp_path / "uv.lock").write_text(f'''
version = 1
[[package]]
name = "mockyard"
version = "0.0.1"
source = {{ editable = "." }}
dependencies = [{{ name = "lib" }}]
[[package]]
name = "lib"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "{whl_url}", hash = "{sha256_bytes(whl)}", size = {len(whl)} }}]
''')
    src = tmp_path / "src" / "mockyard"
    (src / "sub").mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text("__version__ = '0.0.1'\n")
    (src / "sub" / "m.py").write_text("y = 2\n")
    (src / "__pycache__").mkdir(exist_ok=True)
    (src / "__pycache__" / "x.pyc").write_bytes(b"junk")
    emulators = tmp_path / "emulators" / "mockyard_emulators"
    emulators.mkdir(parents=True, exist_ok=True)
    (emulators / "e.py").write_text("z = 1\n")
    return recipes.BuildContext(client=client_for(server, tmp_path / "cache-a"),
                                uv_lock=tmp_path / "uv.lock", source_dir=src,
                                emulators_dir=emulators)


def client_for(server: FakeServer, root: Path) -> RegistryClient:
    return RegistryClient(Fetcher(Cache(root), curl=Curl(connect_timeout=5), offline=False,
                                  attempts=2, backoff=0.01), mirrors={})


def test_emulators_recipe_layers(server: FakeServer, tmp_path: Path,
                                 monkeypatch: pytest.MonkeyPatch):
    ctx = _emulator_inputs(server, tmp_path, monkeypatch)
    client = ctx.client
    src = ctx.source_dir
    built = recipes.build_emulators(ctx, "linux/arm64")
    git, tools, deps, app = (_members(client, layer["digest"]) for layer in built.layers)
    assert git["usr/bin/git"].mode == 0o755 and git["usr/bin/git"].isfile()
    assert git["usr/lib/git-core/git"].issym()
    assert git["usr/lib/git-core/git"].linkname == "../../bin/git"
    assert git["usr/lib/git-core/git-upload-pack"].linkname == "git"
    assert git["usr/share/git-core/templates/branches"].isdir()
    # not selected: the HTTP client side (libcurl) and perl
    assert "usr/lib/git-core/git-remote-http" not in git and "usr/share/perl5/Git.pm" not in git
    assert git["usr/bin"].mode == 0o755  # parent dirs keep the base's metadata
    # /bin is a link to usr/bin in the base: the package's /bin/ps lands in /usr/bin
    assert "usr/bin/ps" in git and not any(n.startswith("bin") for n in git)
    assert built.details["elf_needs"]["usr/lib/git-core/git-http-backend"] == [
        "libz.so.1", "/lib/ld-linux-aarch64.so.1"]
    assert built.details["os_packages"] == ["git 1:2.39.5-0+deb12u3"]
    assert tools["usr/local/bin/kubectl"].mode == 0o755
    assert tools["usr/local/bin/kustomize"].size == 10
    assert "opt/mockyard/site/lib/__init__.py" in deps
    assert "opt/mockyard/site/mockyard/sub/m.py" in app
    assert "opt/mockyard/site/mockyard_emulators/e.py" in app
    assert not any("__pycache__" in n for n in app)
    assert "opt/mockyard/site/mockyard-0.0.1.dist-info/METADATA" in app
    cfg = client.cache.read_json(built.config_digest)["config"]
    assert "PYTHONPATH=/opt/mockyard/site" in cfg["Env"]
    assert built.name == f"localhost/mockyard/emulators:0.0.1-{built.inputs_hash}"
    assert built.details["wheels"] == [{"package": "lib", "version": "1.0",
                                        "wheel": "lib-1.0-py3-none-any.whl"}]
    # Reproducible: the same inputs give the same digest, warm (memoised .deb extraction)
    # and in a fresh cache.
    assert recipes.build_emulators(ctx, "linux/arm64").manifest_digest == built.manifest_digest
    fresh = recipes.BuildContext(client=client_for(server, tmp_path / "cache-b"),
                                 uv_lock=ctx.uv_lock, source_dir=src,
                                 emulators_dir=ctx.emulators_dir)
    again = recipes.build_emulators(fresh, "linux/arm64")
    assert again.manifest_digest == built.manifest_digest
    assert [x["digest"] for x in again.layers] == [x["digest"] for x in built.layers]
    # Source change -> new tag; a different package pin -> new tag.
    (src / "sub" / "m.py").write_text("y = 3\n")
    name = recipes.emulators_name(ctx)
    assert name != built.name
    (ctx.emulators_dir / "e.py").write_text("z = 2\n")
    assert recipes.emulators_name(ctx) not in (name, built.name)
    name = recipes.emulators_name(ctx)
    pin = recipes.OS_PACKAGES[0]
    monkeypatch.setattr(recipes, "OS_PACKAGES", (dataclasses.replace(pin, version="2"),))
    assert recipes.emulators_name(ctx) != name


@pytest.mark.parametrize(("drop", "needed_by"), [
    ("usr/lib/aarch64-linux-gnu/libz.so.1", "libz.so.1 (needed by /usr/bin/git, "
     "/usr/lib/git-core/git-http-backend)"),
    ("usr/lib/ld-linux-aarch64.so.1", "/lib/ld-linux-aarch64.so.1"),
    ("usr/bin/mv", "/usr/bin/mv (needed by the GHES post-receive hook)"),
])
def test_emulators_recipe_checks_the_base_has_what_git_and_the_hook_need(
        server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drop: str,
        needed_by: str):
    files = {k: v for k, v in BASE_LIBS.items() if k != drop}
    ctx = _emulator_inputs(server, tmp_path, monkeypatch, base_files=files)
    with pytest.raises(FetchError, match=re.escape(needed_by)):
        recipes.build_emulators(ctx, "linux/arm64")


def test_emulators_recipe_refuses_a_package_for_the_wrong_architecture(
        server: FakeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = _emulator_inputs(server, tmp_path, monkeypatch, git_binary=elf(62))
    with pytest.raises(FetchError, match="is a linux/amd64 binary, building for linux/arm64"):
        recipes.build_emulators(ctx, "linux/arm64")


def test_recipe_inputs_pin_the_os_packages_per_platform():
    lock = recipes.recipe_inputs("emulators", platforms=["linux/arm64", "linux/amd64"],
                                 uv_lock=None)
    debs = sorted((f.name, f.platform, f.version) for f in lock.files_for("os-package"))
    assert debs[:2] == [("deb:curl", "linux/amd64", "7.88.1-10+deb12u15"),
                        ("deb:curl", "linux/arm64", "7.88.1-10+deb12u15")]
    assert ("deb:git", "linux/arm64", "1:2.39.5-0+deb12u3") in debs
    assert len(debs) == 2 * len(recipes.OS_PACKAGES)
    for f in lock.files_for("os-package"):
        # content-addressed snapshot URLs (permanent), with the architecture in the file name
        assert f.url.startswith("https://snapshot.debian.org/file/") and f.sha256 and f.size
        assert f.url.endswith(f"_{f.platform.split('/')[1]}.deb")
    assert [i.ref for i in lock.images] == ["docker.io/library/python:3.12-slim-bookworm"]


def test_lock_update_replaces_os_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stale = LockedFile(name="deb:git", url="https://snapshot.debian.org/file/0/git_old.deb",
                       sha256="0" * 64, purpose="os-package", platform="linux/arm64",
                       version="1:2.30")
    path = tmp_path / "env.lock.yaml"
    save_lock(Lock(files=[stale]), path)
    seen: list[Lock] = []

    def fake_update(lock: Lock, client: object, **kw: object) -> tuple[Lock, object]:
        seen.append(lock)
        raise SystemExit(0)

    monkeypatch.setattr(cli, "update_lock", fake_update)
    # The Jenkins plugin resolution has tests of its own (tests/jenkins/test_plugins.py).
    monkeypatch.setattr(cli, "resolve_into_lock", lambda lock, download, **kw: (lock, None, []))
    with pytest.raises(SystemExit):
        cli.main(["lock", "update", "--lock", str(path), "--platform", "linux/arm64",
                  "--uv-lock", str(tmp_path / "missing-uv.lock"), "--cache",
                  str(tmp_path / "c")])
    debs = seen[0].files_for("os-package")
    git = [(f.version, f.url) for f in debs if f.name == "deb:git"]
    assert git == [(recipes.GIT_DEB.version, recipes.GIT_DEB.files["linux/arm64"][0])]


def test_recipes_reject_unsupported_platforms(client: RegistryClient):
    with pytest.raises(Exception, match="linux/arm64, linux/amd64"):
        recipes.build_emulators(recipes.BuildContext(client=client), "linux/s390x")


def test_register_adds_commands():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    added = cli.register(sub)
    assert {p.prog.split()[-1] for p in added} == {"fetch", "lock", "bundle", "image"}
    args = parser.parse_args(["image", "pull", "nginx:1", "--json"])
    assert args.func is cli.dispatch and args.ref == "nginx:1"


def test_cli_pull_lock_bundle_offline(server: FakeServer, tmp_path: Path,
                                      capsys: pytest.CaptureFixture[str]):
    add_image(server.state, "team/app", "1.0")
    cache = tmp_path / "cache"
    ref = f"{server.host}/team/app:1.0"
    assert cli.main(["image", "pull", ref, "--platform", "linux/amd64", "--cache", str(cache),
                     "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["names"] == [ref] and Path(out["archive"]).is_file()

    lock = tmp_path / "env.lock.yaml"
    lock.write_text(f"version: 1\nimages:\n  - ref: {ref}\n")
    common = ["--cache", str(cache), "--json"]
    assert cli.main(["lock", "update", "--lock", str(lock), "--no-recipes",
                     "--platform", "linux/arm64", *common]) == 0
    capsys.readouterr()
    assert cli.main(["fetch", "--lock", str(lock), "--platform", "linux/arm64", *common]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert cli.main(["lock", "verify", "--lock", str(lock), "--platform", "linux/arm64",
                     *common]) == 0
    capsys.readouterr()
    bundle = tmp_path / "b.tar"
    assert cli.main(["bundle", "export", "--lock", str(lock), "--out", str(bundle),
                     "--platform", "linux/arm64", *common]) == 0
    capsys.readouterr()
    cache2 = str(tmp_path / "cache2")
    assert cli.main(["bundle", "import", str(bundle), "--cache", cache2, "--json"]) == 0
    capsys.readouterr()
    server.close()  # nothing below may touch the network
    assert cli.main(["fetch", "--lock", str(lock), "--platform", "linux/arm64", "--offline",
                     "--cache", cache2, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert cli.main(["image", "pull", f"{server.host}/team/app:9", "--offline", "--cache",
                     cache2, "--json"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert not err["ok"] and "offline" in err["error"] and "team/app:9" in err["error"]


def test_curl_backend_parsing():
    apple = ("curl 8.7.1 (x86_64-apple-darwin26.0) libcurl/8.7.1 (SecureTransport) "
             "LibreSSL/3.3.6 zlib/1.2.12 nghttp2/1.69.0\n")
    info = curl_backend(apple)
    assert info["version"] == "8.7.1" and info["tls"] == "LibreSSL/3.3.6"
    assert info["alternatives"] == "SecureTransport"
    linux = "curl 7.88.1 (aarch64-pc-linux-gnu) libcurl/7.88.1 OpenSSL/3.0.15 zlib/1.2.13\n"
    assert curl_backend(linux)["tls"] == "OpenSSL/3.0.15"


def test_mask_proxy():
    assert mask_proxy("http://user:pw@proxy.corp:3128") == "http://***@proxy.corp:3128"
    assert mask_proxy("proxy.corp:3128") == "proxy.corp:3128"
