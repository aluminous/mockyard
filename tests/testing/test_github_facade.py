"""``yard.github`` checks/status helpers forward to ``GhesAdmin`` with owner/name split."""

from __future__ import annotations

from typing import Any

import pytest

from mockyard.testing.facades import GitHub


class FakeAdmin:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kw: Any) -> Any:
            self.calls.append((name, args, kw))
            return {"check_runs": [], "statuses": []} if name in ("combined_status",
                                                                  "check_run") else []

        return record


def test_checks_and_statuses_forwarding() -> None:
    admin = FakeAdmin()
    gh = GitHub("http://ghes.test", admin=admin)  # type: ignore[arg-type]
    gh.check_runs("acme/app", "main", name="release", status="completed")
    gh.check_run("acme/app", 7)
    gh.wait_for_check("acme/app", "abc", name="release", conclusion="success", timeout=1)
    gh.request_check_action("acme/app", 7, "retry", sender="alice")
    gh.statuses("acme/app", "main")
    gh.combined_status("acme/app", "main")
    assert admin.calls == [
        ("check_runs", ("acme", "app", "main"),
         {"check_name": "release", "status": "completed", "app_id": None, "filter": "latest"}),
        ("check_run", ("acme", "app", 7), {}),
        ("wait_for_check", ("acme", "app", "abc"),
         {"check_name": "release", "status": None, "conclusion": "success", "timeout": 1}),
        ("request_check_action", ("acme", "app", 7, "retry"), {"sender": "alice"}),
        ("statuses", ("acme", "app", "main"), {}),
        ("combined_status", ("acme", "app", "main"), {}),
    ]
    with pytest.raises(ValueError, match="owner/name"):
        gh.check_runs("app", "main")
