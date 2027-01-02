from __future__ import annotations

import socket
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from mockyard.mocks import MockHost, MocksClient
from mockyard_emulators.core import InProcessEventSink, Journal
from mockyard_emulators.core.app import free_port

# fixture trees contain other projects' tests and mocks; never collect them
collect_ignore_glob = ["fixtures/*"]

REPO = Path(__file__).resolve().parents[2]
EXAMPLE_MOCKS = REPO / "examples" / "mocks" / "mocks"


def write_mock(
    root: Path,
    name: str,
    mock_py: str | None = None,
    *,
    config: dict[str, Any] | None = None,
    stubs: list[dict[str, Any]] | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    """Create ``root/name`` with mock.yaml (+ mock.py, stubs.yaml, extra files)."""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mock.yaml").write_text(yaml.safe_dump({"name": name, **(config or {})}))
    if mock_py is not None:
        (folder / "mock.py").write_text(textwrap.dedent(mock_py))
    if stubs is not None:
        (folder / "stubs.yaml").write_text(yaml.safe_dump({"stubs": stubs}, sort_keys=False))
    for rel, text in (files or {}).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(textwrap.dedent(text))
    return folder


def free_base(offsets: tuple[int, ...] = (0, 10, 100)) -> int:
    """A port whose ``+offsets`` are free too: ``mock run --port P`` also binds P + 10 (the
    proxy) and P + 100 (HTTPS)."""
    for _ in range(50):
        base = free_port()
        try:
            for off in offsets:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", base + off))
        except (OSError, OverflowError):  # taken, or past 65535
            continue
        return base
    raise AssertionError("no free block of ports")


SIMPLE = """
from mockyard.mocks import Mock

mock = Mock("{name}", state={{"items": {{}}}})

@mock.get("/v1/items/{{item_id}}")
def get_item(request, item_id: str):
    return mock.state["items"].get(item_id) or mock.not_found("no such item")

@mock.post("/v1/items")
async def create(request):
    body = await request.json()
    item_id = mock.state.next_id("item")
    mock.state["items"][item_id] = {{"id": item_id, **body}}
    return {{"id": item_id}}, 201
"""


@pytest.fixture
def journal() -> Iterator[Journal]:
    j = Journal()
    yield j
    j.close()


@pytest.fixture
def sink(journal: Journal) -> InProcessEventSink:
    return InProcessEventSink(journal, "mocks")


@pytest.fixture
def mocks_dir(tmp_path: Path) -> Path:
    d = tmp_path / "mocks"
    d.mkdir()
    return d


@pytest.fixture
def make_host(mocks_dir: Path, sink: InProcessEventSink) -> Iterator[Any]:
    hosts: list[MockHost] = []
    clients: list[MocksClient] = []

    def make(**kw: Any) -> tuple[MockHost, MocksClient]:
        host = MockHost(mocks_dir, sink=kw.pop("sink", sink), **kw)
        client = MocksClient(app=host)
        hosts.append(host)
        clients.append(client)
        return host, client

    yield make
    for c in clients:
        c.close()
    for h in hosts:
        h.close()
