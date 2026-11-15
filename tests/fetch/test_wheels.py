from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from mockyard.fetch.errors import FetchError
from mockyard.fetch.wheels import (
    WheelTarget,
    eval_marker,
    load_uv_lock,
    runtime_closure,
    select_wheel,
    wheel_entries,
)

PY = "https://files.example/packages"


def _w(filename: str, digit: str) -> str:
    return f'{{ url = "{PY}/{filename}", hash = "sha256:{digit * 64}", size = 10 }}'


UV_LOCK = f'''
version = 1
requires-python = ">=3.11"

[[package]]
name = "myapp"
version = "1.0"
source = {{ editable = "." }}
dependencies = [
    {{ name = "fastcore" }},
    {{ name = "pure-lib", extra = ["speed"] }},
    {{ name = "winonly", marker = "sys_platform == 'win32'" }},
    {{ name = "backport", marker = "python_full_version < '3.12'" }},
]

[package.optional-dependencies]
dev = [{{ name = "devtool" }}]

[[package]]
name = "fastcore"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{{ name = "typing-extensions", marker = "python_full_version < '3.15'" }}]
wheels = [
    {_w("fastcore-2.0-cp312-cp312-macosx_11_0_arm64.whl", "1")},
    {_w("fastcore-2.0-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl", "2")},
    {_w("fastcore-2.0-cp312-cp312-manylinux_2_39_aarch64.whl", "9")},
    {_w("fastcore-2.0-cp312-cp312-musllinux_1_2_aarch64.whl", "3")},
    {_w("fastcore-2.0-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl", "4")},
    {_w("fastcore-2.0-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl", "5")},
]

[[package]]
name = "pure-lib"
version = "3.1"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{_w("pure_lib-3.1-py3-none-any.whl", "6")}]

[package.optional-dependencies]
speed = [{{ name = "abi3-ext" }}]

[[package]]
name = "abi3-ext"
version = "0.1"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{_w("abi3_ext-0.1-cp39-abi3-manylinux_2_28_aarch64.whl", "7")}]

[[package]]
name = "typing-extensions"
version = "4.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{_w("typing_extensions-4.0-py3-none-any.whl", "8")}]

[[package]]
name = "winonly"
version = "1"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "backport"
version = "1"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "devtool"
version = "1"
source = {{ registry = "https://pypi.org/simple" }}
'''

ARM = WheelTarget((3, 12, 7), "aarch64", (2, 36))
AMD = WheelTarget((3, 12, 7), "x86_64", (2, 36))


@pytest.fixture
def uv_lock(tmp_path: Path) -> Path:
    p = tmp_path / "uv.lock"
    p.write_text(UV_LOCK)
    return p


def test_closure_follows_markers_and_extras(uv_lock: Path):
    pkgs = load_uv_lock(uv_lock)
    names = [p.name for p in runtime_closure(pkgs, "myapp", ARM)]
    assert names == ["abi3-ext", "fastcore", "pure-lib", "typing-extensions"]
    old = WheelTarget((3, 11, 4), "aarch64", (2, 36))
    assert "backport" in [p.name for p in runtime_closure(pkgs, "myapp", old)]


def test_wheel_selection_per_platform(uv_lock: Path):
    pkgs = load_uv_lock(uv_lock)
    assert select_wheel(pkgs["fastcore"], ARM).sha256 == "2" * 64  # manylinux2014, not 2_39/musl
    assert select_wheel(pkgs["fastcore"], AMD).sha256 == "5" * 64  # cp312, not cp311
    assert select_wheel(pkgs["abi3-ext"], ARM).sha256 == "7" * 64
    assert select_wheel(pkgs["pure-lib"], AMD).sha256 == "6" * 64
    newer_glibc = WheelTarget((3, 12, 7), "aarch64", (2, 39))
    assert select_wheel(pkgs["fastcore"], newer_glibc).sha256 == "9" * 64


def test_no_compatible_wheel_is_a_clear_error(uv_lock: Path):
    pkgs = load_uv_lock(uv_lock)
    with pytest.raises(FetchError) as e:
        select_wheel(pkgs["abi3-ext"], AMD)
    assert "abi3-ext 0.1 has no wheel" in e.value.message and "x86_64" in e.value.message
    assert "abi3_ext-0.1-cp39-abi3-manylinux_2_28_aarch64.whl" in e.value.message
    with pytest.raises(FetchError, match="sdist only"):
        select_wheel(pkgs["winonly"], ARM)


@pytest.mark.parametrize(("marker", "expected"), [
    ("python_full_version < '3.13'", True),
    ("python_full_version < '3.12'", False),
    ("python_version >= '3.12' and sys_platform == 'linux'", True),
    ("sys_platform == 'win32' or platform_machine == 'aarch64'", True),
    ("(sys_platform == 'darwin' or os_name == 'nt') and python_version > '3'", False),
    ("extra == 'dev'", False),
    ("'linux' in sys_platform", True),
    ("platform_machine not in 'x86_64 amd64'", True),
])
def test_marker_evaluation(marker: str, expected: bool):
    assert eval_marker(marker, ARM.marker_env()) is expected


def test_wheel_entries_unpack_purelib_platlib_and_scripts(tmp_path: Path):
    whl = tmp_path / "demo-1.0-cp312-cp312-manylinux_2_17_aarch64.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("demo/__init__.py", "x = 1\n")
        info = zipfile.ZipInfo("demo/_ext.so")
        info.external_attr = 0o755 << 16
        zf.writestr(info, b"\x7fELF")
        zf.writestr("demo-1.0.dist-info/METADATA", "Name: demo\n")
        zf.writestr("demo-1.0.data/purelib/demo_extra.py", "y = 2\n")
        zf.writestr("demo-1.0.data/scripts/demo", "#!python\nprint('hi')\n")
        zf.writestr("demo-1.0.data/headers/demo.h", "int x;\n")
    entries = {e.path: e for e in wheel_entries(whl, "/opt/site", bin_dir="/opt/bin",
                                                python="/usr/local/bin/python3")}
    assert set(entries) == {"opt/site/demo/__init__.py", "opt/site/demo/_ext.so",
                            "opt/site/demo-1.0.dist-info/METADATA", "opt/site/demo_extra.py",
                            "opt/bin/demo"}
    assert entries["opt/site/demo/_ext.so"].mode == 0o755
    assert entries["opt/site/demo/__init__.py"].mode == 0o644
    assert entries["opt/bin/demo"].data == b"#!/usr/local/bin/python3\nprint('hi')\n"


def test_unsafe_wheel_paths_are_refused(tmp_path: Path):
    whl = tmp_path / "evil-1.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("evil-1.0.dist-info/METADATA", "Name: evil\n")
        zf.writestr("../../etc/cron.d/x", "boom")
    with pytest.raises(FetchError, match="unsafe path"):
        wheel_entries(whl, "opt/site", bin_dir="opt/bin", python="python3")


def test_real_uv_lock_has_wheels_for_both_platforms():
    root = Path(__file__).resolve().parents[2] / "uv.lock"
    pkgs = load_uv_lock(root)
    for target in (ARM, AMD):
        chosen = {p.name: select_wheel(p, target).filename
                  for p in runtime_closure(pkgs, "mockyard", target)}
        assert {"pydantic-core", "pyyaml", "starlette", "uvicorn"} <= set(chosen)
        assert target.arch in chosen["pydantic-core"] and "cp312" in chosen["pydantic-core"]
        assert target.arch in chosen["pyyaml"]


def test_default_uv_lock_is_mockyards_own_never_the_consumers(tmp_path: Path, monkeypatch):
    from mockyard.fetch import recipes

    # A source checkout: the repository's uv.lock, whatever the consumer's workspace holds.
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    (consumer / "uv.lock").write_text("version = 1\n")
    repo_lock = Path(__file__).resolve().parents[2] / "uv.lock"
    assert recipes.default_uv_lock(consumer) == repo_lock

    # An installed wheel: the copy shipped next to the package (pyproject.toml force-include).
    installed = tmp_path / "site-packages" / "mockyard"
    installed.mkdir(parents=True)
    (installed / recipes.PACKAGED_UV_LOCK).write_text(repo_lock.read_text())
    monkeypatch.setattr(recipes, "default_source_dir", lambda: installed)
    found = recipes.default_uv_lock(consumer)
    assert found == installed / recipes.PACKAGED_UV_LOCK
    assert "mockyard" in load_uv_lock(found)
    # The packaged copy is not part of the emulator image's source tree.
    assert recipes.PACKAGED_UV_LOCK not in {rel for rel, _ in recipes._source_files(installed)}
