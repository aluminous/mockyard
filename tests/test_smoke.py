import tomllib
from pathlib import Path

import pytest

import mockyard
from mockyard.cli import main
from mockyard.cli.app import build_parser


def test_version_matches_the_package_metadata() -> None:
    """The version is written in two files (pyproject.toml builds the wheel, ``__version__``
    names the images and the dev bridge): they must not drift."""
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert mockyard.__version__ == pyproject["project"]["version"]


def test_cli_prints_help(capsys) -> None:
    assert main([]) == 0
    assert "mockyard" in capsys.readouterr().out


@pytest.mark.parametrize(("line", "dest", "value"), [
    ("fault clear ghes --url U f1", "id", "f1"),
    ("fault clear ghes --url U", "id", None),
    ("mock accept crm --dir d R1 R2", "routes", ["R1", "R2"]),
    ("kubectl hub -- get -n x pods", "args", ["get", "-n", "x", "pods"]),
])
def test_optional_positional_after_an_option(line: str, dest: str, value: object) -> None:
    """argparse before Python 3.12 rejected the first and third."""
    argv = line.split()
    assert getattr(build_parser(argv).parse_args(argv), dest) == value


def test_leftover_arguments_are_still_errors(capsys) -> None:
    for line in ("fault clear ghes f1 --url U f2", "fault clear ghes --url U --bogus"):
        with pytest.raises(SystemExit):
            main(line.split())
        assert "unrecognized arguments: " + line.split()[-1] in capsys.readouterr().err
