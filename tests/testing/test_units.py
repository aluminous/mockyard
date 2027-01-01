from __future__ import annotations

import itertools

import pytest

from mockyard.testing import BackendError, WaitTimeout, safe_test_id, wait_until
from mockyard.testing.facades import event_matches, to_entity
from mockyard.testing.yard import Yard
from mockyard_emulators.core.journal import Event


def _event(**kw: object) -> Event:
    base = dict(seq=3, epoch=2, ts="2026-11-12T00:00:00.000Z", source="ghes",
                kind="ghes.pull_request.opened", data={"number": 7, "pull": {"state": "open"}},
                entity="ghes/repos/acme/app/pulls/7", test="t::x")
    base.update(kw)
    return Event(**base)  # type: ignore[arg-type]


def test_event_matching() -> None:
    e = _event()
    assert event_matches(e, kind="ghes.pull_request.*", source="ghes")
    assert not event_matches(e, kind="ghes.push")
    assert event_matches(e, where={"number": 7, "pull.state": "open"})
    assert not event_matches(e, where={"pull.missing": None})
    assert event_matches(e, where={"entity": "ghes/repos/acme/app/pulls/7", "test": "t::x"})
    assert event_matches(e, where=lambda ev: ev.seq == 3)


def test_wait_until_reports_last_value_and_error() -> None:
    counter = itertools.count()
    assert wait_until(lambda: next(counter), lambda v: v >= 3, interval=0) == 3
    with pytest.raises(WaitTimeout, match=r"waiting for the answer; last value: 41"):
        wait_until(lambda: 41, lambda v: v == 42, description="the answer", timeout=0.05,
                   interval=0.01)

    def boom() -> int:
        raise KeyError("nope")

    with pytest.raises(WaitTimeout, match=r"last error: KeyError: 'nope'"):
        wait_until(boom, timeout=0.05, interval=0.01)


def test_ids_and_names() -> None:
    assert safe_test_id("tests/a.py::test_x[p 1/2]") == "tests_a.py__test_x_p_1_2"
    long = safe_test_id("t::" + "x" * 500)
    assert len(long) == 120 and long != safe_test_id("t::" + "x" * 499)
    yard = Yard.__new__(Yard)
    yard.test_id, yard._names = "tests/a.py::test_x", 0
    first = [yard.unique_name("My Repo"), yard.unique_name("My Repo")]
    yard._names = 0
    assert [yard.unique_name("My Repo"), yard.unique_name("My Repo")] == first
    assert first[0].startswith("my-repo-") and first[0].endswith("-1")


def test_entity_paths_and_placeholders() -> None:
    assert to_entity("ghes", "repos", "acme", "app", "branches", "a/b") == (
        "ghes/repos/acme/app/branches/a%2Fb")
    assert to_entity("ghes/repos/acme/app.yaml") == "ghes/repos/acme/app"
    with pytest.raises(ValueError):
        to_entity("ghes/../x")
    yard = Yard.__new__(Yard)
    # spinnaker, jenkins and app are real facades now; app needs the topology's `app:`
    yard.session = type("S", (), {"app": None})()  # type: ignore[assignment]
    with pytest.raises(BackendError, match="app:"):
        yard.app  # noqa: B018
    del yard.session
    with pytest.raises(NotImplementedError, match="cluster backend"):
        yard.cluster("target-a")


def test_yard_app_facade_and_reset_order(monkeypatch) -> None:
    """yard.reset(): Jenkins, control (Spinnaker first, then GHES and mocks, epoch bump), then
    the app's reset, its quiet period and a second app reset."""
    import httpx

    from mockyard.testing import jenkins
    from mockyard.testing.facades import App, AppError

    order: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        order.append(f"app {request.method} {request.url.path}")
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/admin/reset":
            return httpx.Response(200, json={"reset": True})
        return httpx.Response(404, text="nope")

    app = App("http://127.0.0.1:1", name="release-api", reset_path="/admin/reset",
              reset_quiet=0.01)
    app.http = httpx.Client(base_url=app.url, transport=httpx.MockTransport(handler))

    class Session:
        def __init__(self) -> None:
            self.app = app

        def reset(self) -> dict:
            order.append("control reset")
            return {"epoch": 7, "bump_seq": 42}

        def has(self, component: str) -> bool:
            return False

    monkeypatch.setattr(jenkins, "reset", lambda y: order.append("jenkins reset"))
    y = Yard(Session(), "t")  # type: ignore[arg-type]
    assert y.reset() == 7 and y.epoch_start == 42
    assert order == ["jenkins reset", "control reset", "app POST /admin/reset",
                     "app POST /admin/reset"]
    assert y.last_reset["app"] == {"reset": True}
    assert y.app is app and app.wait_healthy(timeout=1).status_code == 200
    assert app.json("GET", "/healthz") == {"ok": True}
    with pytest.raises(AppError, match="answered 404"):
        app.json("GET", "/missing")
    no_reset = App("http://x", reset_path=None)
    assert no_reset.reset() is None


def test_verify_egress_fails_only_on_new_attempts_when_enabled() -> None:
    from types import SimpleNamespace

    from mockyard.cluster.egress import Attempt
    from mockyard.testing.cluster import YardCluster

    attempts = [Attempt("old.example", "dns", 53, "udp", "app", "w", count=3)]

    class Handle:
        key = "main"

        def egress_attempts(self) -> list[Attempt]:
            return [Attempt(**a.to_dict()) for a in attempts]

    def session(fail: bool) -> SimpleNamespace:
        ep = SimpleNamespace(info={"egress": {"fail_tests": fail}}, clusters={"main": Handle()})
        return SimpleNamespace(endpoints=ep)

    y = Yard(session(True), "t::egress")  # type: ignore[arg-type]
    y._egress_before = y._egress_counts()
    y.verify_egress()  # nothing new
    assert YardCluster(Handle()).egress_attempts()[0].destination == "old.example"  # type: ignore[arg-type]
    attempts[0].count = 4
    attempts.append(Attempt("1.1.1.1", "ip", 443, "tcp", "app", "w", count=1, blocked=True))
    with pytest.raises(AssertionError) as ei:
        y.verify_egress()
    text = str(ei.value)
    assert "old.example:53/udp from app/w x4 (+1)" in text
    assert "1.1.1.1:443/tcp from app/w x1 (blocked) (+1)" in text and "egress.allow" in text
    off = Yard(session(False), "t::off")  # type: ignore[arg-type]
    assert not off._egress_fail_tests()
    off.verify_egress()  # disabled: never raises
