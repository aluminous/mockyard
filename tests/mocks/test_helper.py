from __future__ import annotations

import pytest
from starlette.responses import PlainTextResponse

from mockyard.mocks import Mock, MockSpecError


def make() -> Mock:
    mock = Mock("demo", state={"items": {"a": {"id": "a"}}})

    @mock.get("/dict")
    def as_dict(request):
        return {"ok": True}

    @mock.get("/list")
    async def as_list(request):
        return [1, 2]

    @mock.post("/tuple")
    def as_tuple(request):
        return {"created": True}, 201

    @mock.get("/headers")
    def with_headers(request):
        return {"x": 1}, 200, {"X-Demo": "yes"}

    @mock.get("/text")
    def as_text(request):
        return "hello"

    @mock.delete("/none")
    def as_none(request):
        return None

    @mock.get("/response")
    def as_response(request):
        return PlainTextResponse("raw", status_code=418)

    @mock.get("/items/{item_id}")
    def item(request, item_id: str):
        return mock.state["items"].get(item_id) or mock.not_found(f"no item {item_id}")

    @mock.get("/n/{num:int}")
    def typed(request, num: int):
        return {"num": num, "type": type(num).__name__}

    @mock.get("/bad")
    def bad(request):
        return 42

    return mock


def test_return_value_conventions():
    with make().test_client() as c:
        assert c.get("/dict").json() == {"ok": True}
        assert c.get("/list").json() == [1, 2]
        r = c.post("/tuple")
        assert (r.status_code, r.json()) == (201, {"created": True})
        r = c.get("/headers")
        assert r.headers["x-demo"] == "yes" and r.json() == {"x": 1}
        r = c.get("/text")
        assert r.text == "hello" and r.headers["content-type"].startswith("text/plain")
        assert c.delete("/none").status_code == 204
        r = c.get("/response")
        assert (r.status_code, r.text) == (418, "raw")
        with pytest.raises(TypeError, match="return a dict/list"):
            c.get("/bad")


def test_path_params_and_not_found():
    with make().test_client() as c:
        assert c.get("/items/a").json() == {"id": "a"}
        r = c.get("/items/zz")
        assert (r.status_code, r.json()) == (404, {"error": "no item zz"})
        assert c.get("/n/7").json() == {"num": 7, "type": "int"}


def test_state_reset_restores_initial_and_counters():
    mock = make()
    mock.state["items"]["b"] = {"id": "b"}
    mock.state["other"]["x"] = 1  # missing keys read as new dicts
    assert mock.state.next_id("scan") == "scan-1"
    assert mock.state.next_id("scan") == "scan-2"
    assert mock.state.next_id() == "1"
    mock.reset()
    assert dict(mock.state) == {"items": {"a": {"id": "a"}}}
    assert mock.state.next_id("scan") == "scan-1"


def test_next_id_is_a_string_and_can_start_anywhere():
    mock = make()
    assert mock.state.next_id(start=100001) == "100001"
    assert mock.state.next_id(start=5) == "100002"  # start applies to the first call only
    assert f"shp-{mock.state.next_id('shp', start=7)}" == "shp-shp-7"
    assert int(mock.state.next_id()) + 1 == 100004
    mock.reset()
    assert mock.state.next_id(start=100001) == "100001"


def test_state_not_shared_between_mocks():
    initial = {"items": {}}
    a, b = Mock("a", state=initial), Mock("b", state=initial)
    a.state["items"]["x"] = 1
    assert b.state["items"] == {} and initial == {"items": {}}


def test_route_errors_are_actionable():
    mock = Mock("demo")
    with pytest.raises(MockSpecError, match="rename the argument"):

        @mock.get("/items/{item_id}")
        def wrong(request, scan_id: str):
            return {}

    @mock.get("/x")
    def x(request):
        return {}

    with pytest.raises(MockSpecError, match="defined twice"):

        @mock.get("/x")
        def x2(request):
            return {}

    with pytest.raises(MockSpecError, match="invalid mock name"):
        Mock("Bad_Name")


def test_route_list_and_match():
    mock = make()
    assert ("GET", "/items/{item_id}") in mock.route_list()
    assert ("HEAD", "/dict") not in mock.route_list()
    assert mock.match("GET", "/items/q") == "/items/{item_id}"
    assert mock.match("HEAD", "/dict") == "/dict"
    assert mock.match("POST", "/dict") is None
