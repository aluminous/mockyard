"""The two non-scan starting points of docs/workflows/add-a-mock.md, scripted from an empty folder:
recording the real service through the proxy, and starting from an API description."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard.mocks import cli as mock_cli
from mockyard.mocks.cli import main

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "workflows" / "add-a-mock.md"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def codes(result: dict) -> dict[str, str]:
    return {i["code"]: i["level"] for m in result["mocks"] for i in m["issues"]}


class FakeShop:
    """The real service, reached only through the mock host's proxy transport."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.next = 7
        self.seen: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        assert req.url.host == "shop.internal"
        path = req.url.path.removeprefix("/api")
        if path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if path.startswith("/v1/items/"):
            n = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": int(n), "name": f"item {n}",
                                             "createdAt": "2026-11-01T10:00:00Z"})
        if path.startswith("/v1/applications/"):  # looked up by a human-readable name
            app = path.rsplit("/", 1)[1]
            if app not in ("payments", "search"):
                return httpx.Response(404, json={"error": f"no application {app}"})
            return httpx.Response(200, json={"name": app, "owner": f"team-{app}",
                                             "tier": 1})
        if path == "/v1/orders" and req.method == "POST":
            oid = f"ord_{self.next}"
            self.next += 1
            self.orders[oid] = {"id": oid, "item": json.loads(req.content)["item"],
                                "status": "pending"}
            return httpx.Response(201, json=self.orders[oid])
        if path == "/v1/orders":
            return httpx.Response(200, json={"orders": list(self.orders.values())})
        if path.startswith("/v1/orders/"):
            order = self.orders.get(path.rsplit("/", 1)[1])
            if order is None:
                return httpx.Response(404, json={"error": "no such order"})
            return httpx.Response(200, json=order)
        return httpx.Response(404, json={"error": "not found"})


def use_host(monkeypatch: pytest.MonkeyPatch, client: MocksClient) -> None:
    """`capture` reads calls from the in-process host instead of a URL."""
    def fetch(url: str, name: str) -> list[dict[str, Any]]:
        resp = client.http.get("/__mocks/calls", params={"mock": name})
        resp.raise_for_status()
        return resp.json()["calls"]

    monkeypatch.setattr(mock_cli, "fetch_calls", fetch)


def test_guide_documents_the_capture_and_spec_commands():
    guide = GUIDE.read_text()
    for command in ("mockyard mock new", "--proxy", "mockyard mock capture", "--write",
                    "--generalise", "--drop-proxy", "--openapi", "mockyard mock from-spec",
                    "spec_fallback", "recordings.yaml", "replay_status"):
        assert command in guide, command


def test_capture_workflow_from_an_empty_folder(tmp_path, capsys, monkeypatch):
    mocks = tmp_path / "mocks"
    code, out = run(capsys, "new", "shop", "--dir", str(mocks), "--proxy",
                    "https://shop.internal/api")
    assert code == 0 and out["files"] == ["mock.yaml", "stubs.yaml"]
    assert any("mockyard mock capture shop" in step for step in out["next"])

    shop = FakeShop()
    host = MockHost(mocks, proxy_transport=httpx.MockTransport(shop))
    with MocksClient(app=host) as client:
        use_host(monkeypatch, client)
        http = client.http
        # the application's flows, through the mock host (which forwards and records)
        assert http.get("http://shop/healthz").json() == {"status": "ok"}           # (a)
        for n in (1, 2, 3):                                                         # (b)
            assert http.get(f"http://shop/v1/items/{n}").status_code == 200
        for app in ("payments", "search"):                                          # (b')
            assert http.get(f"http://shop/v1/applications/{app}").status_code == 200
        assert http.get("http://shop/v1/applications/ghost").status_code == 404
        assert http.get("http://shop/v1/orders").json() == {"orders": []}           # (c)
        created = http.post("http://shop/v1/orders", json={"item": "1"},
                            headers={"Authorization": "Bearer secret"}).json()
        assert http.get(f"http://shop/v1/orders/{created['id']}").json()["status"] == "pending"
        assert len(http.get("http://shop/v1/orders").json()["orders"]) == 1
        assert len(shop.seen) == 11
        assert {c.matched_by for c in client.service("shop").requests()} == {"proxy"}

        # propose only: nothing written
        code, proposal = run(capsys, "capture", "shop", "--dir", str(mocks))
        assert code == 0 and "write" not in proposal
        assert not (mocks / "shop" / "recordings.yaml").exists()
        assert proposal["recordings"] == {"file": str(mocks / "shop" / "recordings.yaml"),
                                          "new": 11, "total": 11}
        items, apps = proposal["generalise"]
        assert items["template"] == "/v1/items/{item_id}" and len(items["paths"]) == 3
        assert "the segment is id-like" in items["evidence"]
        assert apps["template"] == "/v1/applications/{name}"
        assert apps["paths"] == ["/v1/applications/payments", "/v1/applications/search",
                                 "/v1/applications/ghost"]
        assert apps["evidence"] == ["2 successful responses with the same JSON shape",
                                    "the segment is echoed in the response at $.name",
                                    "1 error response(s) for unknown values"]
        assert apps["fallback"] == 7 and not apps["applied"]
        [handler] = proposal["handlers"]
        assert (handler["method"], handler["path"], handler["key"]) == ("GET", "/v1/orders",
                                                                         "none")
        assert "state changed" in handler["reason"]
        assert {(s["method"], s["path"]) for s in proposal["stubs"]} == {
            ("GET", "/healthz"), ("GET", "/v1/items/1"), ("GET", "/v1/items/2"),
            ("GET", "/v1/items/3"), ("GET", "/v1/applications/payments"),
            ("GET", "/v1/applications/search"), ("GET", "/v1/applications/ghost"),
            ("POST", "/v1/orders"), ("GET", "/v1/orders/ord_7")}
        assert {(c["method"], c["path"]) for c in proposal["client_calls"]} == {
            ("GET", "/healthz"), ("GET", "/v1/items/{item_id}"),
            ("GET", "/v1/applications/{name}"), ("GET", "/v1/orders"),
            ("POST", "/v1/orders"), ("GET", "/v1/orders/{order_id}")}

        # apply without generalising: one stub per recorded path, and a hint
        code, written = run(capsys, "capture", "shop", "--dir", str(mocks), "--write")
        assert code == 0
        assert set(written["write"]["files"]) == {"recordings.yaml", "stubs.yaml", "mock.py",
                                                  "mock.yaml", "generated.yaml"}
        assert any("--generalise" in step and "/v1/applications/{name}" in step
                   for step in written["next"])
        # then generalise: lookup handlers take over, the exact stubs are reported shadowed
        code, written = run(capsys, "capture", "shop", "--dir", str(mocks), "--write",
                            "--generalise")
        assert code == 0 and written["recordings"]["new"] == 0
        assert [o["shadowed_stubs"] for o in written["generalise"]] == [
            ["/v1/items/1", "/v1/items/2", "/v1/items/3"],
            ["/v1/applications/payments", "/v1/applications/search",
             "/v1/applications/ghost"]]
        assert any("shadowed" in step for step in written["next"])

    folder = mocks / "shop"
    recordings = yaml.safe_load((folder / "recordings.yaml").read_text())["recordings"]
    assert [r["id"] for r in recordings] == list(range(1, 12))
    assert recordings[0]["base_url"] == "https://shop.internal/api"
    assert recordings[8]["request"]["headers"]["authorization"] == "Bearer <redacted>"
    assert "secret" not in (folder / "recordings.yaml").read_text()
    # the author removes the shadowed exact stubs, as the next step says
    raw_stubs = yaml.safe_load((folder / "stubs.yaml").read_text())
    raw_stubs["stubs"] = [s for s in raw_stubs["stubs"]
                          if not s["path"].startswith(("/v1/items/", "/v1/applications/"))]
    (folder / "stubs.yaml").write_text(yaml.safe_dump(raw_stubs, sort_keys=False))
    assert [s["path"] for s in raw_stubs["stubs"] if s["method"] == "GET"] == [
        "/healthz", "/v1/orders/ord_7"]
    mock_text = (folder / "mock.py").read_text()
    assert '@mock.get("/v1/applications/{name}")' in mock_text
    assert "# REVIEW: answers the recorded name values; any other value gets the recorded " \
           "404 (#7)." in mock_text
    config = yaml.safe_load((folder / "mock.yaml").read_text())
    assert {c["source"] for c in config["client_calls"]} == {"recorded"}
    assert config["proxy"] == "https://shop.internal/api"  # kept until the user drops it

    # check replays every recording: the lookup handlers answer each recorded key faithfully
    code, result = run(capsys, "check", "shop", "--dir", str(mocks))
    assert code == 0 and result["ok"], result
    [m] = result["mocks"]
    assert m["replay"] == {"recordings": 11, "faithful": 11, "different": 0, "unserved": 0}
    found = codes(result)
    assert found["proxy_enabled"] == "warning"
    assert "no_provenance" not in found and "call_site_missing" not in found

    # unrecorded values while `proxy:` is set: the generated handlers decline them, so they
    # are forwarded and recorded; a recorded value is still answered by the handler
    host = MockHost(mocks, proxy_transport=httpx.MockTransport(shop))
    with MocksClient(app=host) as client:
        use_host(monkeypatch, client)
        r = client.http.get("http://shop/v1/applications/billing")
        assert (r.status_code, r.json()) == (404, {"error": "no application billing"})
        assert client.http.get("http://shop/v1/items/99").json()["name"] == "item 99"
        assert client.http.get("http://shop/v1/applications/search").json()["owner"] == (
            "team-search")
        assert [(x.matched_by, x.raw.get("declined_by"))
                for x in client.service("shop").requests()] == [
            ("proxy", "/v1/applications/{name}"), ("proxy", "/v1/items/{item_id}"),
            ("handler", None)]
        code, out = run(capsys, "capture", "shop", "--dir", str(mocks))
        assert code == 0 and out["recordings"]["new"] == 2 and out["answered_locally"] == []
    host.close()

    # drop the proxy: unrecorded values get the recorded 404, or a 501 where no error was
    # recorded; strict names the generated handlers that are still a tape
    code, out = run(capsys, "capture", "shop", "--dir", str(mocks), "--calls-file",
                    str(_empty(tmp_path)), "--write", "--drop-proxy")
    assert code == 0 and out["write"]["proxy_removed"]
    assert "proxy" not in yaml.safe_load((folder / "mock.yaml").read_text())
    host = MockHost(mocks)
    with MocksClient(app=host) as client:
        r = client.http.get("http://shop/v1/applications/billing")
        assert (r.status_code, r.json()) == (404, {"error": "no application ghost"})
        r = client.http.get("http://shop/v1/items/99")
        assert r.status_code == 501 and r.json()["recorded"] == ["1", "2", "3"]
        assert [x.path for x in client.requests(unmatched_only=True)] == ["/v1/items/99"]
    host.close()
    code, result = run(capsys, "check", "shop", "--dir", str(mocks), "--strict")
    assert code == 1 and codes(result)["capture_review_left"] == "warning"
    left = [i["message"] for i in result["mocks"][0]["issues"]
            if i["code"] == "capture_review_left"]
    assert len(left) == 3 and any("GET /v1/orders " in m for m in left)

    # replace the generated replay handler with real state, accept the two lookups as they
    # are (the recorded values are all the application asks for) and add self-tests
    mock_py = (folder / "mock.py").read_text()
    start = mock_py.index("# captured GET /v1/orders")
    end = mock_py.find("\n\n\n# captured", start)
    rest = mock_py[end:] if end != -1 else ""
    (folder / "mock.py").write_text(mock_py[:start] + STATEFUL_ORDERS + rest)
    code, out = run(capsys, "accept", "shop", "--dir", str(mocks))
    assert code == 0 and sorted(out["accepted"]) == ["GET /v1/applications/{name}",
                                                      "GET /v1/items/{item_id}"]
    code, result = run(capsys, "check", "shop", "--dir", str(mocks), "--strict")
    assert code == 1 and codes(result).get("no_self_tests") == "warning"
    assert "capture_review_left" not in codes(result)
    (folder / "test_mock.py").write_text(ORDER_TESTS)
    code, result = run(capsys, "check", "shop", "--dir", str(mocks), "--strict")
    assert code == 0 and result["ok"], result
    assert result["mocks"][0]["replay"]["faithful"] == 11

    # break the handler: the replay check names the recording and the documented code
    (folder / "mock.py").write_text(mock_py[:start] + STATEFUL_ORDERS.replace(
        '"status": "pending"', '"state": "pending"') + rest)
    code, result = run(capsys, "check", "shop", "--dir", str(mocks))
    assert code == 1 and not result["ok"]
    issues = [i for i in result["mocks"][0]["issues"] if i["code"] == "replay_missing_field"]
    assert issues and issues[0]["level"] == "error"
    assert "#9 POST /v1/orders" in issues[0]["message"] and "$.status" in issues[0]["message"]
    assert issues[0]["recording"] == 9 and "recordings.yaml #9" in issues[0]["hint"]

    (folder / "mock.py").write_text(mock_py[:start] + STATEFUL_ORDERS.replace(
        "mock.not_found(\"no order\")", "mock.error(500, \"broken\")").replace(
        "mock.state[\"orders\"].get(order_id) or ", "") + rest)
    code, result = run(capsys, "check", "shop", "--dir", str(mocks))
    assert code == 1 and codes(result)["replay_status"] == "error"


def _empty(tmp_path: Path) -> Path:
    path = tmp_path / "no-calls.json"
    path.write_text('{"calls": []}')
    return path


STATEFUL_ORDERS = '''\
@mock.get("/v1/orders")
def list_orders(request):
    return {"orders": list(mock.state["orders"].values())}


@mock.post("/v1/orders")
async def create_order(request):
    body = await request.json()
    oid = mock.state.next_id("ord")
    mock.state["orders"][oid] = {"id": oid, "item": body["item"], "status": "pending"}
    return mock.state["orders"][oid], 201


@mock.get("/v1/orders/{order_id}")
def get_order(request, order_id: str):
    return mock.state["orders"].get(order_id) or mock.not_found("no order")
'''

ORDER_TESTS = '''\
def test_created_orders_are_listed_and_found(client):
    order = client.post("/v1/orders", json={"item": "1"}).json()
    assert order["status"] == "pending"
    assert client.get("/v1/orders").json() == {"orders": [order]}
    assert client.get(f"/v1/orders/{order['id']}").json() == order
'''

PETS = """\
openapi: 3.0.3
info: {title: Pet store, version: "1"}
paths:
  /v1/pets:
    get:
      operationId: listPets
      responses:
        "200":
          content:
            application/json:
              schema: {type: array, items: {$ref: "#/components/schemas/Pet"}}
              example: [{id: "p1", name: Rex, status: available}]
  /v1/pets/{pet-id}:
    get:
      operationId: getPet
      responses:
        "200":
          content:
            application/json:
              schema: {$ref: "#/components/schemas/Pet"}
        "404":
          content:
            application/json:
              schema: {type: object, required: [error], properties: {error: {type: string}}}
components:
  schemas:
    Pet:
      type: object
      required: [id, name, status]
      properties:
        id: {type: string, format: uuid}
        name: {type: string}
        status: {type: string, enum: [available, sold]}
        tag: {type: string, nullable: true}
"""


def test_spec_workflow_from_an_empty_folder(tmp_path, capsys, monkeypatch):
    (tmp_path / "pets-service").mkdir()
    spec = tmp_path / "pets-service" / "openapi.yaml"
    spec.write_text(PETS)
    mocks = tmp_path / "app" / "mocks"
    code, out = run(capsys, "new", "pets", "--dir", str(mocks), "--openapi", str(spec))
    assert code == 0 and out["files"] == ["mock.yaml", "openapi.yaml", "stubs.yaml"]
    folder = mocks / "pets"
    config = yaml.safe_load((folder / "mock.yaml").read_text())
    assert config["openapi"]["path"] == "openapi.yaml"
    assert config["openapi"]["source"] == "../pets-service/openapi.yaml"
    assert config["spec_fallback"] is True

    # the application runs end to end against the spec alone
    host = MockHost(mocks)
    with MocksClient(app=host) as client:
        use_host(monkeypatch, client)
        r = client.http.get("http://pets/v1/pets")
        assert r.json() == [{"id": "p1", "name": "Rex", "status": "available"}]
        r = client.http.get("http://pets/v1/pets/abc")
        assert r.json() == {"id": "00000000-0000-4000-8000-000000000000", "name": "string",
                            "status": "available"}
        assert r.headers["x-mockyard-synthesised"] == "GET /v1/pets/{pet-id} (schema)"
        records = client.service("pets").requests()
        assert [x.matched_by for x in records] == ["spec", "spec"]
        assert records[1].raw["synthesised"] == {
            "spec": "openapi.yaml", "operation": "GET /v1/pets/{pet-id}",
            "operation_id": "getPet", "source": "schema"}
        r = client.http.delete("http://pets/v1/pets/abc")  # not in the spec: still a 501
        assert r.status_code == 501
        client.http.post("/__mocks/reset")
        client.http.get("http://pets/v1/pets")
        client.http.get("http://pets/v1/pets/abc")

        # observed calls become client_calls (no proxy, so no recordings)
        code, out = run(capsys, "capture", "pets", "--dir", str(mocks), "--write")
        assert code == 0 and out["recordings"]["total"] == 0
        assert [(c["method"], c["path"]) for c in out["client_calls"]] == [
            ("GET", "/v1/pets"), ("GET", "/v1/pets/{pet_id}")]

    code, result = run(capsys, "check", "pets", "--dir", str(mocks))
    assert code == 0 and result["ok"], result
    assert codes(result)["spec_synthesised"] == "warning"
    code, result = run(capsys, "check", "pets", "--dir", str(mocks), "--strict")
    assert code == 1  # calls still answered by synthesis

    code, out = run(capsys, "from-spec", "pets", "--dir", str(mocks))
    assert code == 0 and "write" not in out
    assert [(p["operation"], p["source"], p["review"]) for p in out["proposals"]] == [
        ("GET /v1/pets", "example", False), ("GET /v1/pets/{pet-id}", "schema", True)]
    code, out = run(capsys, "from-spec", "pets", "--dir", str(mocks), "--write")
    assert code == 0 and out["write"]["added"] == 2
    stubs = yaml.safe_load((folder / "stubs.yaml").read_text())["stubs"]
    assert [s["path"] for s in stubs] == ["/v1/pets", "/v1/pets/{pet_id}"]

    text = (folder / "mock.yaml").read_text().replace("spec_fallback: true",
                                                      "spec_fallback: false")
    (folder / "mock.yaml").write_text(text)
    code, result = run(capsys, "check", "pets", "--dir", str(mocks), "--strict")
    assert code == 0 and result["ok"], result

    # the service's description changes: strict check notices, stamp acknowledges
    spec.write_text(PETS.replace("Pet store", "Pet store v2"))
    code, result = run(capsys, "check", "pets", "--dir", str(mocks), "--strict")
    assert code == 1 and codes(result)["spec_stale"] == "warning"
    code, out = run(capsys, "stamp", "pets", "--dir", str(mocks))
    assert code == 0 and out["changed"] and out["openapi"]["source"] == (
        "../pets-service/openapi.yaml")
    code, result = run(capsys, "check", "pets", "--dir", str(mocks), "--strict")
    assert code == 0, result
