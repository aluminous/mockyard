import tomllib
from pathlib import Path

import mockyard
from mockyard.cli import main


def test_version_matches_the_package_metadata() -> None:
    """The version is written in two files (pyproject.toml builds the wheel, ``__version__``
    names the images and the dev bridge): they must not drift."""
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert mockyard.__version__ == pyproject["project"]["version"]


def test_cli_prints_help(capsys) -> None:
    assert main([]) == 0
    assert "mockyard" in capsys.readouterr().out
