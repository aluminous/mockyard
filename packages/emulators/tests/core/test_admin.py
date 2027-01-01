from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette

from mockyard_emulators.core.admin import create_admin_app, healthz_route
from mockyard_emulators.core.app import (
    BackgroundServer,
    ControlRuntime,
    build_control_app,
    free_port,
)
from mockyard_emulators.core.client import (
    AdminClient,
    AsyncAdminClient,
    EventSink,
    HttpEventSink,
    InProcessEventSink,
)
from mockyard_emulators.core.journal import REDACTED, EventDraft, Journal
from mockyard_emulators.core.store import StateStore

from .conftest import fake_clock


@pytest.fixture
def control(tmp_path: Path) -> Iterator[tuple[ControlRuntime, str]]:
    runtime = ControlRuntime.create(state_dir=tmp_path / "state", debounce=0.01, clock=fake_clock())
    with BackgroundServer(build_control_app(runtime)) as srv:
        yield runtime, srv.url + "/__admin"


def test_admin_round_trip(control: tuple[ControlRuntime, str]) -> None:
    runtime, base = control
    with AdminClient(base) as admin:
        assert admin.healthz()["ok"] is True
        seqs = admin.append(
            [
                EventDraft(
                    "ghes", "ghes.pr", {"h": {"Authorization": "x"}}, "ghes/pulls/1", {"n": 1}
                ),
                EventDraft("ghes", "ghes.pr", None, "ghes/pulls/2", {"n": 2}),
            ]
        )
        assert seqs == [1, 2]
        page = admin.events(0)
        assert [e.seq for e in page.events] == [1, 2] and page.last_seq == 2
        assert page.events[0].data == {"h": {"Authorization": REDACTED}}
        assert [r.path for r in admin.entities("ghes")] == ["ghes/pulls/1", "ghes/pulls/2"]
        assert admin.entities("ghes/pul") == []  # segment-wise prefix
        rec = admin.entity("ghes/pulls/2")
        assert rec is not None and rec.state == {"n": 2} and rec.seq == 2
        assert admin.entity("ghes/pulls/9") is None
        assert admin.set_test("t-1") == 3
        assert admin.bump_epoch() == 2
        assert admin.entities() == []  # new epoch starts empty
        assert admin.events(3).events[0].kind == "control.epoch.bumped"
        assert admin.set_test(None) == 5
        deadline = time.monotonic() + 5
        while admin.watermark().projected != 5:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert admin.watermark().journal == 5


def test_admin_rejects_bad_events(control: tuple[ControlRuntime, str]) -> None:
    _, base = control
    bad = [
        {"source": "ghes", "kind": "x", "entity": "../etc/passwd", "state": {}},
        {"source": "ghes", "kind": "x", "unknown": 1},
        {"source": "ghes"},
    ]
    for body in bad:
        r = httpx.post(base + "/events", json=body)
        assert r.status_code == 422, r.text
    assert httpx.get(base + "/events", params={"after": "x"}).status_code == 422
    r = httpx.post(base + "/events", json={"source": "ghes", "kind": "ghes.ok"})
    assert r.json() == {"seqs": [1], "seq": 1}


def test_batch_id_deduplicates_retries(control: tuple[ControlRuntime, str]) -> None:
    runtime, base = control
    with AdminClient(base) as admin:
        drafts = [EventDraft("ghes", "ghes.a"), EventDraft("ghes", "ghes.b")]
        assert admin.append(drafts, batch_id="b1") == [1, 2]
        assert admin.append(drafts, batch_id="b1") == [1, 2]
        assert runtime.journal.last_seq == 2


def test_long_poll_returns_when_event_arrives(control: tuple[ControlRuntime, str]) -> None:
    runtime, base = control

    async def scenario() -> tuple[float, list[int], float]:
        async with AsyncAdminClient(base) as admin:
            threading.Timer(0.1, lambda: runtime.journal.append("ghes", "ghes.late")).start()
            started = time.monotonic()
            page = await admin.events(0, wait=10)
            waited = time.monotonic() - started
            started = time.monotonic()
            empty = await admin.events(page.last_seq, wait=0.1)
            return (
                waited,
                [e.seq for e in page.events],
                time.monotonic() - started + (1000 if empty.events else 0),
            )

    waited, seqs, timeout_wait = asyncio.run(scenario())
    assert seqs == [1]
    assert 0.05 < waited < 5
    assert 0.08 < timeout_wait < 5


def test_in_process_sink(journal: Journal) -> None:
    sink = InProcessEventSink(journal, "ghes")
    assert isinstance(sink, EventSink)
    sink.register_secret("hunter22")
    sink.emit("ghes.push", {"pw": "hunter22"}, entity="ghes/repos/a", state={"x": 1})
    assert journal.read()[0].data == {"pw": REDACTED} and sink.stats()["sent"] == 1
    with pytest.raises(ValueError):
        sink.emit("ghes.push", entity="../x", state={})


def test_http_sink_batches(control: tuple[ControlRuntime, str]) -> None:
    runtime, base = control
    sink = HttpEventSink(base, "spinnaker", linger=0.05, batch_size=50)
    assert isinstance(sink, EventSink)
    sink.register_secret("s3cr3t-value")
    for i in range(120):
        sink.emit("spinnaker.t", {"i": i, "note": "s3cr3t-value"})
    assert sink.flush(5)
    stats = sink.stats()
    sink.close()
    assert stats["sent"] == 120 and stats["dropped"] == 0 and stats["healthy"]
    assert stats["batches"] <= 5  # 120 events in a handful of POSTs, not 120
    events = runtime.journal.read()
    assert [e.data["i"] for e in events] == list(range(120))
    assert {e.data["note"] for e in events} == {REDACTED}
    assert {e.source for e in events} == {"spinnaker"}


def _bare_control(port: int | None = None) -> tuple[Journal, BackgroundServer]:
    journal = Journal()
    store = StateStore()
    journal.add_listener(store.apply)
    app = Starlette()
    app.mount("/__admin", create_admin_app(journal, store))
    return journal, BackgroundServer(app, port=port)


def test_http_sink_backlog_while_control_is_down_drops_oldest() -> None:
    port = free_port()  # nothing listens here yet
    sink = HttpEventSink(
        f"http://127.0.0.1:{port}/__admin",
        "mocks",
        max_queue=10,
        batch_size=5,
        linger=0,
        backoff=0.01,
        max_backoff=0.02,
        timeout=0.5,
    )
    started = time.monotonic()
    for i in range(25):
        sink.emit("mocks.t", {"i": i})  # must not raise or block
    assert time.monotonic() - started < 0.1
    assert not sink.flush(0.1)  # nothing can be delivered
    stats = sink.stats()
    assert stats["healthy"] is False and stats["sent"] == 0 and stats["dropped"] >= 10
    assert stats["failed_attempts"] >= 1 and "ConnectError" in stats["last_error"]
    journal, server = _bare_control(port)
    with server:
        assert sink.flush(5)
        stats = sink.stats()
    sink.close()
    got = [e.data["i"] for e in journal.read()]
    assert len(got) + stats["dropped"] == 25
    assert got == sorted(got) and got[-10:] == list(range(15, 25))  # the newest survive
    assert stats["queued"] == 0 and stats["healthy"] is False  # a drop happened


def test_http_sink_delivers_events_emitted_before_control_starts() -> None:
    port = free_port()
    sink = HttpEventSink(
        f"http://127.0.0.1:{port}/__admin", "mocks", backoff=0.02, max_backoff=0.2, batch_size=7
    )
    for i in range(40):
        sink.emit("mocks.early", {"i": i})
    time.sleep(1.0)  # control comes up a second later
    assert not sink.stats()["healthy"]  # failing backlog
    journal, server = _bare_control(port)
    with server:
        assert sink.flush(5)
        for i in range(40, 50):
            sink.emit("mocks.late", {"i": i})
        assert sink.flush(5)
        stats = sink.stats()
    sink.close()
    assert [e.data["i"] for e in journal.read()] == list(range(50))  # in order, exactly once
    assert stats["sent"] == 50 and stats["dropped"] == 0 and stats["healthy"]
    assert stats["failed_attempts"] >= 1


class _LoseFirstResponse(httpx.HTTPTransport):
    """Forwards requests, but reports the first POST as a timeout after it was applied."""

    def __init__(self) -> None:
        super().__init__()
        self.lost = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = super().handle_request(request)
        if request.method == "POST" and not self.lost:
            self.lost += 1
            response.read()
            raise httpx.ReadTimeout("response lost", request=request)
        return response


def test_http_sink_retry_keeps_batch_id_so_nothing_is_duplicated() -> None:
    journal, server = _bare_control()
    with server:
        transport = _LoseFirstResponse()
        sink = HttpEventSink(
            server.url + "/__admin", "mocks", backoff=0.01, linger=0.05, transport=transport
        )
        for i in range(5):
            sink.emit("mocks.t", {"i": i})
        assert sink.flush(5)
        stats = sink.stats()
        sink.close()
    assert transport.lost == 1 and stats["failed_attempts"] == 1
    assert [e.data["i"] for e in journal.read()] == list(range(5))


def test_redaction_exemptions_travel_with_the_sink(control: tuple[ControlRuntime, str]) -> None:
    runtime, base = control
    sink = HttpEventSink(base, "spinnaker", exempt_keys=["cursor_token"])
    sink.emit("spinnaker.page", {"cursor_token": "c1", "next_page_token": "p2", "api_token": "x"})
    assert sink.flush(5)
    sink.close()
    assert runtime.journal.read()[0].data == {
        "cursor_token": "c1",
        "next_page_token": "p2",
        "api_token": REDACTED,
    }
    local = InProcessEventSink(runtime.journal, "ghes", exempt_keys=["Cursor-Token"])
    local.emit("ghes.page", {"cursor_token": "c1", "other_token": "y"})
    assert runtime.journal.read()[-1].data == {"cursor_token": "c1", "other_token": REDACTED}


def test_emitter_healthz_reports_sink_stats(journal: Journal) -> None:
    sink = InProcessEventSink(journal, "ghes")
    app = Starlette(routes=[healthz_route(sink=sink.stats)])

    async def get() -> dict:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return (await client.get("/healthz")).json()

    body = asyncio.run(get())
    assert body["ok"] is True and body["sink"]["sink"] == "in-process"
