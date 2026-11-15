"""Small fixes from the second eval pass: quoted scaffold descriptions, "quote the value",
a suggested path for a client_calls source that is not found, and the scan's SDK caveat."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from mockyard.mocks.check import check_mock
from mockyard.mocks.cli import main
from mockyard.mocks.scan import scan
from mockyard.mocks.spec import MockConfig, MockSpecError

from .conftest import write_mock


@pytest.mark.parametrize("extra", [[], ["--proxy", "https://svc.internal"]])
def test_new_writes_a_quoted_description(tmp_path: Path, capsys, extra: list[str]) -> None:
    assert main(["new", "svc", "--dir", str(tmp_path), *extra]) == 0
    text = (tmp_path / "svc" / "mock.yaml").read_text()
    assert 'description: "TODO: one line on what the real service does"' in text
    # replacing the text inside the quotes keeps the file valid, even with a colon
    (tmp_path / "svc" / "mock.yaml").write_text(text.replace(
        "TODO: one line on what the real service does", "Fulfilment: ships orders"))
    assert MockConfig.load(tmp_path / "svc").description == "Fulfilment: ships orders"


def test_an_unquoted_colon_in_a_value_says_quote_the_value(tmp_path: Path) -> None:
    folder = tmp_path / "svc"
    folder.mkdir()
    (folder / "mock.yaml").write_text("name: svc\ndescription: Fulfilment: ships orders\n")
    with pytest.raises(MockSpecError) as err:
        MockConfig.load(folder)
    msg = str(err.value)
    assert "line 2:" in msg and "quote the value" in msg
    assert 'description: "Fulfilment: ships orders"' in msg
    (folder / "mock.yaml").write_text("name: svc\nhostnames: [a\n")  # other errors unchanged
    with pytest.raises(MockSpecError) as err:
        MockConfig.load(folder)
    assert "not valid YAML" in str(err.value) and "quote the value" not in str(err.value)


def test_call_site_missing_suggests_the_file_under_the_application_root(tmp_path: Path) -> None:
    app = tmp_path / "shipping-app"
    src = app / "src" / "main" / "kotlin" / "com" / "acme"
    src.mkdir(parents=True)
    (src / "ShipmentsApi.kt").write_text("// client\n")
    (app / "build").mkdir()
    (app / "build" / "ShipmentsApi.kt").write_text("// generated copy, ignored\n")
    calls = [{"method": "GET", "path": "/v1/a", "source": "ShipmentsApi.kt:12"},
             {"method": "GET", "path": "/v1/a", "source": "shipping-app/src/main/kotlin/com/"
                                                          "acme/ShipmentsApi.kt:3"},
             {"method": "GET", "path": "/v1/a", "source": "Nowhere.kt:1"}]
    folder = write_mock(app / "mocks", "svc", """
        from mockyard.mocks import Mock
        mock = Mock("svc")

        @mock.get("/v1/a")
        def a(request):
            return {}
    """, config={"client_calls": calls})
    report = check_mock(folder, upstream_root=app, project_root=app, run_tests=False)
    missing = [i for i in report.issues if i["code"] == "call_site_missing"]
    assert len(missing) == 3
    right = "src/main/kotlin/com/acme/ShipmentsApi.kt"
    assert missing[0]["message"].endswith(f"did you mean {right}:12?")
    assert missing[0]["hint"].endswith(f"source: {right}:12")
    assert missing[1]["message"].endswith(f"did you mean {right}:3?")
    assert "did you mean" not in missing[2]["message"]


def test_scan_names_the_sdk_caveat_only_when_it_may_apply(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "client.py").write_text("import httpx\n\ndef get(c):\n"
                                   "    return httpx.get('http://orders/v1/orders')\n")
    found = scan(app, name="orders")
    assert found["proposals"] and not any("SDK" in c for c in found["cannot_see"])
    (app / "sdk_user.py").write_text("from orders_sdk import Client\n\n"
                                     "def run():\n    return Client('orders').list()\n")
    silent = scan(app, name="orders")
    assert any("SDK" in c for c in silent["cannot_see"])
    (app / "client.py").unlink()
    (app / "sdk_user.py").unlink()
    (app / "notes.py").write_text("x = 1\n")
    assert any("SDK" in c for c in scan(app)["cannot_see"])  # nothing found at all


def test_scaffold_next_lines_use_detach(tmp_path: Path, capsys) -> None:
    capsys.readouterr()
    assert main(["new", "svc", "--dir", str(tmp_path), "--proxy", "https://svc.internal",
                 "--json"]) == 0
    steps = json.loads(capsys.readouterr().out)["next"]
    assert steps[0].startswith("`mockyard mock run --detach --reload`")
    assert any("mockyard mock stop" in s for s in steps)
    assert yaml.safe_load((tmp_path / "svc" / "mock.yaml").read_text())["proxy"]
