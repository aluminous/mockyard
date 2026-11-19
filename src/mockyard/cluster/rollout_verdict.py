"""The analysis-verdict mock: a project mock tests flip to make an AnalysisRun pass, fail, be
inconclusive or hang, without Prometheus (docs/testing.md, "Analysis verdicts")."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from mockyard.core.errors import MockyardError
from mockyard.core.naming import check_dns_label

DEFAULT_NAME = "analysis-verdict"
VERDICTS = ("pass", "fail", "inconclusive", "hang")
FILES = ("mock.py", "mock.yaml", "test_mock.py", "analysistemplate.yaml")


def asset(name: str) -> str:
    return (resources.files("mockyard.cluster") / "rollout_assets" / DEFAULT_NAME / name
            ).read_text()


def write_verdict_mock(mocks_dir: Path, name: str = DEFAULT_NAME, *,
                       force: bool = False) -> Path:
    """Write the mock (`mock.py`, `mock.yaml`) and the example AnalysisTemplates
    (`analysistemplate.yaml`) into `<mocks_dir>/<name>/`; returns that folder."""
    try:
        check_dns_label(name, "mock name")
    except ValueError as e:
        raise MockyardError(str(e)) from None
    dest = Path(mocks_dir) / name
    if dest.exists() and any(dest.iterdir()) and not force:
        raise MockyardError(f"{dest} exists and is not empty", hint="pass --force to overwrite")
    dest.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        text = asset(f)
        if name != DEFAULT_NAME:
            text = text.replace(DEFAULT_NAME, name)
        (dest / f).write_text(text)
    return dest
