"""Local helper module (imported relatively: ``from .findings import ...``)."""

SAMPLE_FINDINGS = [
    {"id": "F-1", "severity": "high", "rule": "hardcoded-secret", "file": "config.py", "line": 3},
    {"id": "F-2", "severity": "low", "rule": "todo-comment", "file": "app.py", "line": 10},
]


def by_severity(severity: str | None) -> list[dict]:
    return [f for f in SAMPLE_FINDINGS if severity is None or f["severity"] == severity]
