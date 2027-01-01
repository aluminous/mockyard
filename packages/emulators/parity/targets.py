"""What a case runs against, spoken to over HTTP only.

* :class:`Emulator`: ``mockyard-emulators spinnaker serve`` in its own process (from this tree or
  another), on a virtual clock, with the recording deployer;
* :class:`Real`: the Spinnaker 1.25.4 containers of ``pocs/golden/docker_stack.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx

from .sink import GoldenSink

ROOT = Path(__file__).resolve().parents[3]  # the repository: fixtures/, docs/FIDELITY.md
SRC = Path(__file__).resolve().parents[1] / "src"
SINK_SVC = "http://golden-sink.golden.svc.cluster.local:8080"
SINK_DOWN = "http://golden-sink-down.golden.svc.cluster.local:8080"
GITEA = "http://gitea.harness-system.svc.cluster.local:3000"
GHES = "http://host.containers.internal:18089"
COMPLETED = ("SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED", "FAILED_CONTINUE", "SKIPPED")


@contextlib.contextmanager
def serve(kind: str, tmp: Path, src: Path) -> Iterator[str]:
    """``mockyard-emulators <kind> serve`` of ``src`` with ``<tmp>/config``; yields its URL."""
    command = (["-m", "mockyard_emulators"] if (src / "mockyard_emulators").is_dir() else
               ["-c", "from mockyard.cli import main; main()"])  # before it was a package
    with (tmp / "log").open("w+") as log:
        proc = subprocess.Popen(
            [sys.executable, *command, kind, "serve",
             "--config", str(tmp / "config"), "--data", str(tmp / "data"), "--port", "0"],
            cwd=tmp, env={**os.environ, "PYTHONPATH": str(src)}, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 30
            while not (found := re.search(r"emulator on (http://\S+:\d+)",
                                          (tmp / "log").read_text())):
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise RuntimeError(f"the {kind} emulator did not start:\n"
                                       f"{(tmp / 'log').read_text()}")
                time.sleep(0.05)
            yield found.group(1)
        finally:
            proc.terminate()
            proc.wait()


class Emulator:
    name = "emulator"
    began = 0.0  # a reset leaves no execution of the case before

    def __init__(self, config: Mapping[str, str], src: Path = SRC) -> None:
        self.config = config
        self.src = src

    def __enter__(self) -> Emulator:
        with contextlib.ExitStack() as stack:
            self.sink = stack.enter_context(GoldenSink(0.0, hold_at=20.0))
            with socket.socket() as s:  # bound once, then closed: nothing listens there
                s.bind(("127.0.0.1", 0))
                self.down = f"http://127.0.0.1:{s.getsockname()[1]}"
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="parity-")))
            root = tmp / "config" / "spinnaker"
            root.mkdir(parents=True)
            for name, text in self.config.items():
                (root / name).write_text(text.replace("${sink}", self.sink.url)
                                         .replace("${tmp}", str(tmp)))
            url = stack.enter_context(serve("spinnaker", tmp, self.src))
            self.gate = stack.enter_context(httpx.Client(base_url=url, timeout=90))
            self._stack = stack.pop_all()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def admin(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.gate.request(method, f"/__spinnaker/{path}", **kw)
        if resp.status_code != 200:
            raise RuntimeError(f"{method} /__spinnaker/{path}: {resp.status_code} {resp.text}")
        return resp.json()

    def begin(self, deployer: Mapping[str, Any]) -> None:
        self.admin("PUT", "clock", json={"hold": False})
        self.admin("POST", "reset")
        self.admin("PUT", "deployer", json=dict(deployer))
        self.admin("PUT", "clock", json={"hold": True})
        self.sink.clear()
        self.seq = self.gate.get("/__admin/events", params={"after": 1 << 60}).json()["last_seq"]

    def rewrite(self, text: str) -> str:
        """Recorded addresses -> this target's (Gitea and GHES are played by the sink)."""
        text = text.replace(SINK_DOWN, self.down)
        for url in (SINK_SVC, GITEA, GHES):
            text = text.replace(url, self.sink.url)
        return text

    def advance(self, gap: float, duration: float) -> None:
        """To the moment the capture's next request was answered (``gap`` seconds after the
        one before it, then ``duration``): this target answers at once."""
        self.admin("POST", "clock", json={"advance": gap + duration})

    @contextlib.contextmanager
    def passing(self) -> Iterator[None]:
        """Time passes while the block runs: a save answers only after its task."""
        self.admin("POST", "clock", json={"advance": 30, "wait": False})
        yield
        self.admin("PUT", "clock", json={"hold": True})

    def finish(self, eids: list[str]) -> None:
        self.admin("PUT", "clock", json={"hold": False})
        for eid in eids:
            self.admin("GET", f"executions/{eid}/wait?settled=1&timeout=60")
        self.admin("POST", "echo/drain?timeout=30")

    def control(self, prefix: str, rule: Mapping[str, Any]) -> None:
        self.sink.rules[prefix] = dict(rule)

    def requests(self) -> list[dict[str, Any]]:
        return list(self.sink.requests)

    def states(self, eid: str) -> list[tuple[str, list[Any]]]:
        """Every status the execution, its stages and their tasks went through."""
        out: list[tuple[str, list[Any]]] = []
        after = self.seq
        while True:
            page = self.gate.get("/__admin/events", params={"after": after, "limit": 1000}
                                 ).json()["events"]
            if not page:
                return out
            after = page[-1]["seq"]
            out += [(e["data"]["status"], e["data"]["stages"]) for e in page
                    if e["kind"] == "spinnaker.execution.status" and e["data"]["id"] == eid]

    def objects(self) -> tuple[dict[str, list[Any]], list[Any]]:
        """``(account -> objects, the ledger of what executions applied)``."""
        return self.admin("GET", "deployer/objects"), self.admin("GET", "applied")["applied"]


class Real:
    name = "real"

    def __init__(self, gate: str = "http://127.0.0.1:28084",
                 sink: str = "http://127.0.0.1:28090") -> None:
        self.urls = gate, sink

    def __enter__(self) -> Real:
        self.gate = httpx.Client(base_url=self.urls[0], timeout=120)
        self.http = httpx.Client(base_url=self.urls[1], timeout=60)
        return self

    def __exit__(self, *exc: object) -> None:
        self.gate.close()
        self.http.close()

    def begin(self, deployer: Mapping[str, Any]) -> None:
        self.http.delete("/_control").raise_for_status()
        self.since = self._sink(since=10**9)[0]
        self.began = time.time()

    def rewrite(self, text: str) -> str:
        return text  # the containers know the recorded names

    def advance(self, gap: float, duration: float) -> None:
        time.sleep(gap)

    def passing(self) -> Any:
        return contextlib.nullcontext()

    def finish(self, eids: list[str], timeout: float = 420) -> None:
        deadline = time.monotonic() + timeout
        for eid in eids:
            while self.gate.get(f"/pipelines/{eid}").json()["status"] not in COMPLETED:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"execution {eid} did not finish")
                time.sleep(1)
        time.sleep(5)  # the last events are delivered, canceled siblings settle

    def control(self, prefix: str, rule: Mapping[str, Any]) -> None:
        self.http.post("/_control", json={"prefix": prefix, **rule}).raise_for_status()

    def _sink(self, since: int) -> tuple[int, list[dict[str, Any]]]:
        resp = self.http.get("/_requests", params={"since": since}).raise_for_status()
        last, *lines = resp.text.splitlines()
        return int(json.loads(last)["lastSeq"]), [json.loads(line) for line in lines]

    def requests(self) -> list[dict[str, Any]]:
        return [{**r, "bodyJson": json.loads(r["bodyText"]) if r.get("bodyIsJson") else None}
                for r in self._sink(self.since)[1]]

    def states(self, eid: str) -> None:
        return None  # only an emulator reports every change; a poll would miss some

    def objects(self) -> None:
        return None  # no cluster behind these containers
