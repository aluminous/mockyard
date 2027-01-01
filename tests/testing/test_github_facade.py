"""``yard.github`` checks/status helpers forward to ``GhesAdmin`` with owner/name split."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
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


def test_labels_releases_and_pull_helpers_forwarding() -> None:
    admin = FakeAdmin()
    gh = GitHub("http://ghes.test", admin=admin)  # type: ignore[arg-type]
    gh.add_labels("acme/app", 3, "automerge", "bug")
    gh.remove_label("acme/app", 3, "bug")
    gh.create_label("acme/app", "release:minor", color="0e8a16")
    gh.create_release("acme/app", "v1.0.0", target_commitish="main", draft=True)
    gh.release("acme/app", "v1.0.0")
    gh.update_branch("acme/app", 3, expected_head_sha="abc")
    gh.commit_pulls("acme/app", "abc")
    assert admin.calls == [
        ("add_labels", ("acme", "app", 3, ["automerge", "bug"]), {}),
        ("remove_label", ("acme", "app", 3, "bug"), {}),
        ("create_label", ("acme", "app", "release:minor"),
         {"color": "0e8a16", "description": None}),
        ("create_release", ("acme", "app", "v1.0.0"),
         {"target_commitish": "main", "draft": True}),
        ("release_by_tag", ("acme", "app", "v1.0.0"), {}),
        ("update_branch", ("acme", "app", 3), {"expected_head_sha": "abc"}),
        ("commit_pulls", ("acme", "app", "abc"), {}),
    ]


OPENSSL = shutil.which("openssl")


@pytest.mark.skipif(OPENSSL is None, reason="openssl not installed")
def test_app_helpers_under_strict_auth(tmp_path: Path) -> None:
    """prgate gap 8: under GHES ``auth.strict`` the helpers sent unsigned JWTs (401 "A JSON
    web token could not be decoded"). With the App's key they sign; without it the token
    comes from the admin API and the webhook setter says what to do."""
    from mockyard_emulators.core.app import ControlRuntime
    from mockyard_emulators.ghes import GhesEmulator
    from mockyard_emulators.ghes.cli import BackgroundGhes, build_local_app
    from mockyard_emulators.ghes.client import GhesError
    from mockyard_emulators.ghes.config import parse_config

    key = tmp_path / "key.pem"
    subprocess.run([OPENSSL or "openssl", "genrsa", "-out", str(key), "2048"], check=True,
                   capture_output=True)
    pub = subprocess.run([OPENSSL or "openssl", "rsa", "-in", str(key), "-pubout"],
                         check=True, capture_output=True, text=True).stdout
    cfg = parse_config({
        "users": [{"login": "u", "site_admin": True, "tokens": ["ghp_admin"]}],
        "organizations": [{"login": "o"}],
        "auth": {"strict": True},
        "apps": [{"id": 7, "slug": "s", "owner": "o", "public_key": pub,
                  "permissions": {"metadata": "read"},
                  "installations": [{"id": 70, "account": "o"}]}],
    })
    runtime = ControlRuntime.create()
    emu = GhesEmulator(data_dir=tmp_path / "d", sink=runtime.sink("ghes"), config=cfg)
    with BackgroundGhes(build_local_app(runtime, emu)) as srv:
        gh = GitHub(srv.url)
        assert gh.installation_token(7, 70).startswith("ghs_")  # admin API fallback
        with pytest.raises(GhesError, match=r"app_key\(7"):
            gh.set_app_webhook(7, "http://example.invalid/hook")
        gh.app_key(7, key)
        assert gh.installation_token(7, 70).startswith("ghs_")
        hook = gh.set_app_webhook(7, "http://example.invalid/hook")
        assert hook["url"] == "http://example.invalid/hook"
        signed = GitHub(srv.url, app_keys={7: key.read_text()})
        assert signed.set_app_webhook(7, None)["url"] in (None, "")
