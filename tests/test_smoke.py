import mockyard
from mockyard.cli import main


def test_version_is_set() -> None:
    assert mockyard.__version__


def test_cli_prints_help(capsys) -> None:
    assert main([]) == 0
    assert "mockyard" in capsys.readouterr().out
