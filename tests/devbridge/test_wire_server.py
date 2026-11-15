"""Wire protocol, versioning, and the server's own behaviour (one agent, health, logs)."""

from __future__ import annotations

import json
import socket
import threading
import urllib.request

import pytest

from mockyard.devbridge import wire
from mockyard.devbridge.wire import WireError

from .conftest import PY, Proc, free_port, wait_for

pytestmark = pytest.mark.timeout(60)


def test_request_roundtrip() -> None:
    line = wire.request_line("tcp", "s3cret", host="a.b", port=80)
    assert line.startswith(b"MOCKYARD-DEVBRIDGE/1 ") and line.endswith(b"\n")
    assert wire.parse_request(line) == {"op": "tcp", "host": "a.b", "port": 80, "token": "s3cret"}


def test_version_mismatch_message_names_both_versions() -> None:
    with pytest.raises(WireError) as e:
        wire.parse_request(b'MOCKYARD-DEVBRIDGE/2 {"op": "ctrl"}\n')
    assert e.value.code == "version"
    assert "protocol 1" in e.value.message and "protocol 2" in e.value.message
    assert "same Mockyard version" in e.value.message


def test_parse_reply() -> None:
    assert wire.parse_reply(wire.ok_line(address="1.2.3.4:5")) == {"address": "1.2.3.4:5"}
    with pytest.raises(WireError) as e:
        wire.parse_reply(wire.err_line("refused", "nope"))
    assert (e.value.code, e.value.message) == ("refused", "nope")
    with pytest.raises(WireError) as e:
        wire.parse_reply(b"HTTP/1.1 400 Bad Request\r\n", "h:1")
    assert "not a Mockyard dev bridge server" in e.value.message
    with pytest.raises(WireError) as e:
        wire.parse_reply(b"", "h:1")
    assert e.value.code == "unavailable"


def test_frames_and_hostport() -> None:
    assert wire.frame(b"abc") == b"\x00\x03abc"
    with pytest.raises(ValueError):
        wire.frame(b"x" * 70000)
    assert wire.parse_hostport("[fd00::1]:53") == ("fd00::1", 53)
    assert wire.parse_hostport("h:80") == ("h", 80)
    for bad in ("h", "h:0", "h:x", ":80"):
        with pytest.raises(ValueError):
            wire.parse_hostport(bad)


def _raw(port: int, payload: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), 5) as s:
        s.sendall(payload)
        data = b""
        while chunk := s.recv(4096):
            data += chunk
    return data


def test_server_rejects_other_protocol_version(make_lab) -> None:
    lab = make_lab()
    lab.start_server()
    reply = _raw(lab.server_port, b'MOCKYARD-DEVBRIDGE/7 {"op":"ctrl"}\n')
    with pytest.raises(WireError) as e:
        wire.parse_reply(reply)
    assert e.value.code == "version" and "protocol 7" in e.value.message
    assert lab.server_events("refused")


def test_agent_reports_version_mismatch_and_exits(make_lab, tmp_path) -> None:
    """An agent facing a server of another version stops with the server's message."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(4096)
            c.sendall(wire.err_line("version", "protocol version mismatch: this dev bridge "
                                              "server speaks protocol 2 (Mockyard 9.9)"))
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    lab = make_lab()
    lab.server_port = port
    agent = lab.start_agent(wait=False)
    code = agent.popen.wait(15)
    srv.close()
    assert code == 2
    assert "speaks protocol 2" in agent.text()


def test_agent_against_something_else(make_lab) -> None:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(4096)
            c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            c.close()

    threading.Thread(target=serve, daemon=True).start()
    lab = make_lab()
    lab.server_port = port
    agent = lab.start_agent(wait=False)
    assert agent.popen.wait(15) == 2
    srv.close()
    assert "is not a Mockyard dev bridge server" in agent.text()


def test_token(make_lab) -> None:
    lab = make_lab(token="s3cret")
    lab.start_server()
    lab.start_agent()
    assert lab.status()["connected"]
    lab.token = "wrong"
    lab2_agent = Proc("agent", [PY, "-m", "mockyard.devbridge.agent", *lab.agent_argv(
        ["--session-dir", str(lab.workdir / "other")])], lab.workdir / "wrong-token.log")
    lab.procs.append(lab2_agent)
    assert lab2_agent.popen.wait(15) == 2
    assert "wrong or missing token" in lab2_agent.text()


def test_one_agent_at_a_time(lab, tmp_path) -> None:
    second = Proc("agent", [PY, "-m", "mockyard.devbridge.agent", *lab.agent_argv(
        ["--session-dir", str(tmp_path / "second")])], tmp_path / "second.log")
    lab.procs.append(second)
    assert second.popen.wait(15) == 2
    text = second.text()
    assert "another agent is connected" in text
    assert "pid" in text and "session" in text
    assert lab.status()["connected"]  # the first one is untouched


def test_same_session_agent_replaces_itself(lab) -> None:
    """A restarted agent of the same session takes over at once (no wait for heartbeats)."""
    lab.agent.stop(sig=9)
    lab.start_agent()
    assert lab.server_events("agent_connected")[-1]["data"]["agent"]["id"]


def test_health_endpoint(lab) -> None:
    with urllib.request.urlopen(f"http://127.0.0.1:{lab.server_port}/healthz", timeout=5) as r:
        body = json.load(r)
    assert body["status"] == "ok" and body["protocol"] == 1
    assert body["agent"]["identity"]["pid"] == lab.agent.popen.pid


def test_listen_port_in_use_is_one_clear_message(make_lab) -> None:
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    port = busy.getsockname()[1]
    lab = make_lab()
    proc = Proc("server", [PY, "-m", "mockyard.devbridge.server", "--port", "0",
                           "--host", "127.0.0.1", "--listen-host", "127.0.0.1",
                           "--listen", str(port)], lab.workdir / "busy.log")
    lab.procs.append(proc)
    assert proc.popen.wait(15) == 1
    busy.close()
    assert f"cannot listen on port {port} for inbound calls" in proc.text()


def test_agent_reports_listen_failure_from_server(make_lab) -> None:
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    port = busy.getsockname()[1]
    lab = make_lab(ports={port: free_port()})
    lab.start_server()
    agent = lab.start_agent()
    wait_for(lambda: "cannot take inbound calls" in agent.text(), 10, "listen warning")
    busy.close()


def test_clean_shutdown_and_logs(lab) -> None:
    lab.run_py("""
        import urllib.request
        urllib.request.urlopen("http://catalog.corp.test/get", timeout=10).read()
    """)
    assert lab.server.stop() == 0
    events = lab.server_events()
    assert events[-1]["kind"] == "stopped"
    streams = [e["data"] for e in events if e["kind"] == "stream"]
    s = next(s for s in streams if s["dest"] == "catalog.corp.test:80")
    assert s["direction"] == "outbound" and s["proto"] == "tcp" and s["result"] == "ok"
    assert s["bytes_out"] > 0 and s["bytes_in"] > 0 and "duration_ms" in s and "peer" in s
    for e in events:
        assert set(e) == {"ts", "source", "kind", "data"} and e["source"] == "devbridge-server"
