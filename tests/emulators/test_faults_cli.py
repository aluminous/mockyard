"""``mockyard fault`` and ``mockyard calls`` against a service layer."""

from __future__ import annotations

from typing import Any

import httpx

from core.test_service import make_app
from mockyard_emulators.core.app import BackgroundServer


def test_cli_adds_lists_and_clears_faults_and_shows_calls(capsys: Any) -> None:
    from mockyard.cli import main

    app, _ = make_app()
    app.layer.service = "spinnaker"  # type: ignore[attr-defined]
    app.layer.admin_prefix = "/__spinnaker"  # type: ignore[attr-defined]
    with BackgroundServer(app) as srv:
        url = ["--url", srv.url]
        assert main(["fault", "add", "gate", *url, "--status", "503", "--path", "/work",
                     "--times", "2"]) == 0
        assert "spinnaker  * /work  status  status=503 times=2  hits=0" in \
            capsys.readouterr().out
        assert httpx.post(srv.url + "/work", json={}).status_code == 503
        assert main(["fault", "list", "spinnaker", *url, "--json"]) == 0
        [listed] = __import__("json").loads(capsys.readouterr().out)
        assert listed["hits"] == 1 and "spent" not in listed
        assert httpx.post(srv.url + "/work", json={}).status_code == 503
        assert main(["fault", "list", "spinnaker", *url]) == 0  # promoter N8: times used up
        assert "hits=2  SPENT (no longer applies)" in capsys.readouterr().out
        assert main(["calls", "spinnaker", *url]) == 0
        out = capsys.readouterr().out
        assert "POST /work -> 503" in out and f"fault {listed['id']} status" in out
        assert main(["fault", "clear", "spinnaker", *url, listed["id"]]) == 0
        assert main(["fault", "list", "spinnaker", *url]) == 0
        assert "no faults on spinnaker" in capsys.readouterr().out
        assert main(["fault", "add", "spinnaker", *url, "--drop", "--status", "500"]) == 1
        assert "exclude each other" in capsys.readouterr().err
