"""``MocksClient``: the typed, sync test-side API of a :class:`~mockyard.mocks.host.MockHost`.

    mocks = MocksClient("http://127.0.0.1:8089")        # a running host
    mocks = MocksClient(app=host)                        # in-process (no network)

    scans = mocks.service("scanner")
    exp = scans.expect(method="POST", path="/v1/scans", response={"status": 202, "json": {...}})
    ... run the application ...
    exp.wait(calls=1)
    mocks.verify()                                       # exact counts, no unmatched calls
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from mockyard_emulators.core.http import trust_env
from mockyard_emulators.core.service import FaultsClient, InjectedFault

CONTROL = "/__mocks"


class MocksError(RuntimeError):
    """The control API refused a request (the message says why)."""


@dataclass(frozen=True)
class RequestRecord:
    """One recorded call (credential headers and query parameters redacted; bodies as sent)."""

    id: str
    mock: str
    method: str
    url: str
    host: str
    path: str
    query: str
    headers: dict[str, str]
    body: Any
    status: int
    response_headers: dict[str, str]
    response_body: Any
    duration_ms: float
    matched_by: str
    expectation: str | None
    raw: dict[str, Any]

    @property
    def matched(self) -> bool:
        return self.matched_by != "none"

    @property
    def proxied(self) -> bool:
        return self.matched_by == "proxy"

    @classmethod
    def from_public(cls, rec: dict[str, Any]) -> RequestRecord:
        req, resp = rec["request"], rec["response"]
        return cls(
            id=rec["id"],
            mock=rec.get("mock") or rec["service"],
            method=req["method"],
            url=req["url"],
            host=req["host"],
            path=req["path"],
            query=req["query"],
            headers=req["headers"],
            body=req["body"],
            status=resp["status"],
            response_headers=resp["headers"],
            response_body=resp["body"],
            duration_ms=rec["duration_ms"],
            matched_by=rec.get("matched_by", "emulator"),
            expectation=rec.get("expectation"),
            raw=rec,
        )


class MocksClient:
    """Sync client of the ``/__mocks`` control API."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        app: ASGIApp | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._test_client: TestClient | None = None
        if app is not None:
            self._test_client = TestClient(app, base_url="http://mockyard-mocks")
            self._test_client.__enter__()
            self._http: httpx.Client = self._test_client
        elif base_url is not None:
            self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport,
                                      timeout=timeout, trust_env=trust_env(base_url))
        else:
            raise ValueError("MocksClient needs base_url (a running host) or app (in-process)")

    @property
    def http(self) -> httpx.Client:
        """Plain httpx client on the same host (in-process: calls the mocks without network)."""
        return self._http

    def close(self) -> None:
        if self._test_client is not None:
            self._test_client.__exit__(None, None, None)
            self._test_client = None
        else:
            self._http.close()

    def __enter__(self) -> MocksClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._http.request(method, CONTROL + path, **kw)
        if resp.status_code == 422:
            raise ValueError(resp.json().get("error", resp.text))
        if resp.status_code >= 400:
            try:
                message = resp.json().get("error", resp.text)
            except ValueError:
                message = resp.text
            raise MocksError(f"{method} {CONTROL}{path}: {resp.status_code}: {message}")
        return None if resp.status_code == 204 else resp.json()

    # ------------------------------------------------------------------------ endpoints

    def service(self, name: str, host: str | None = None) -> MockEndpoint:
        """Expectations for mock ``name`` (created on the fly if no folder defines it)."""
        return MockEndpoint(self, name, host)

    def proxy(self, name: str, target: str, host: str | None = None) -> ProxyEndpoint:
        """Make ``name`` a pass-through proxy to ``target``; intercepts take priority."""
        self._call("POST", "/proxies", json={"name": name, "target": target, "host": host})
        return ProxyEndpoint(self, name, host)

    # ------------------------------------------------------------------------ whole host

    def reset(self) -> None:
        self._call("POST", "/reset")

    def verify(self, *, after: int = 0) -> None:
        """Raise AssertionError unless every expectation has its exact count and nothing is
        unmatched (only calls with a ``seq`` above ``after`` count as unmatched)."""
        result = self._call("POST", "/verify", params={"after": after} if after else None)
        if not result["ok"]:
            raise AssertionError("mock verification failed:\n  " + "\n  ".join(result["failures"]))

    def last_seq(self) -> int:
        """``seq`` of the host's newest recorded call (0 when none since its last reset)."""
        return max((int(r["seq"]) for r in self._records()), default=0)

    def requests(self, unmatched_only: bool = False) -> list[RequestRecord]:
        return [RequestRecord.from_public(r) for r in self._records(unmatched=unmatched_only)]

    def _records(self, **params: Any) -> list[dict[str, Any]]:
        clean = {
            k: ("true" if v is True else v) for k, v in params.items() if v not in (None, False)
        }
        return list(self._call("GET", "/calls", params=clean)["calls"])

    def mocks(self) -> list[dict[str, Any]]:
        return list(self._call("GET", "/mocks")["mocks"])

    def reload(self, name: str | None = None, *, force: bool = False) -> Any:
        if name is None:
            return self._call("POST", "/reload", json={"force": force})["results"]
        return self._call("POST", f"/mocks/{name}/reload", json={"force": force})

    def set_test(self, test: str | None) -> None:
        self._call("PUT", "/test", json={"test": test})


class MockEndpoint:
    def __init__(self, client: MocksClient, name: str, host: str | None) -> None:
        self.client = client
        self.name = name
        self.host = host

    def expect(
        self,
        method: str | None = None,
        path: str = "/",
        response: dict[str, Any] | str | None = None,
        headers: dict[str, str] | None = None,
        json_paths: dict[str, Any] | None = None,
        times: int | None = 1,
        name: str | None = None,
    ) -> Expectation:
        """Answer matching calls with ``response`` (``"passthrough"``: count them but let the
        mock answer as usual); ``times`` is the exact expected count."""
        payload = {
            "mock": self.name,
            "host": self.host,
            "method": method,
            "path": path,
            "headers": headers,
            "json_paths": json_paths,
            "response": response or {},
            "times": times,
            "name": name,
        }
        info = self.client._call("POST", "/expectations", json=payload)
        return Expectation(self.client, info)

    def fault(self, **kw: Any) -> InjectedFault:
        """Inject a fault for this mock (optionally one route): the keys of
        ``mockyard_emulators.core.service.Fault`` (``delay_ms``, ``delay_after_ms``, ``status``,
        ``body``, ``headers``, ``preset``, ``handled``, ``reset``, ``drop``, ``slow_body_ms``;
        matched by ``method``, ``path``, ``header``, ``times``, ``probability``). Returns the
        fault as the host reported it (a dict; ``.clear()``, context manager)."""
        return self.faults.fault(**kw)

    @property
    def faults(self) -> FaultsClient:
        return FaultsClient(self.client.http, CONTROL, self.name, service_key="mock")

    def clear_faults(self) -> None:
        self.faults.clear_faults()

    def records(self, method: str | None = None, path: str | None = None) -> list[dict[str, Any]]:
        return self.client._records(mock=self.name, method=method, path=path)

    def requests(self, method: str | None = None, path: str | None = None) -> list[RequestRecord]:
        return [RequestRecord.from_public(r) for r in self.records(method, path)]

    @property
    def state(self) -> dict[str, Any]:
        """The mock's ``mock.state`` now (a copy); ``state = {...}`` replaces it. Reset with the
        mock, so the next test starts from the initial state."""
        return dict(self.client._call("GET", f"/mocks/{self.name}/state"))

    @state.setter
    def state(self, value: dict[str, Any]) -> None:
        self.client._call("PUT", f"/mocks/{self.name}/state", json=dict(value))

    def update_state(self, **values: Any) -> dict[str, Any]:
        """Set these top-level keys of ``mock.state``; returns the whole state."""
        return dict(self.client._call("PATCH", f"/mocks/{self.name}/state", json=values))


class ProxyEndpoint(MockEndpoint):
    def intercept(
        self,
        method: str | None = None,
        path: str = "/",
        response: dict[str, Any] | str | None = None,
        headers: dict[str, str] | None = None,
        json_paths: dict[str, Any] | None = None,
        times: int | None = 1,
        name: str | None = None,
    ) -> Expectation:
        """Answer matching calls locally instead of proxying them."""
        return self.expect(method, path, response, headers, json_paths, times, name)

    def assert_called(
        self, method: str | None = None, path: str | None = None, times: int = 1
    ) -> list[RequestRecord]:
        """Exactly ``times`` calls (proxied or intercepted) matched method/path since reset."""
        found = self.requests(method, path)
        if len(found) != times:
            seen = "\n  ".join(f"{r.method} {r.path} -> {r.status} ({r.matched_by})"
                               for r in self.requests()) or "(no calls)"
            raise AssertionError(
                f"proxy {self.name!r}: expected {times} call(s) to {method or 'ANY'} "
                f"{path or '*'}, got {len(found)}; calls seen:\n  {seen}"
            )
        return found


class Expectation:
    def __init__(self, client: MocksClient, info: dict[str, Any]) -> None:
        self.client = client
        self.info = info
        self.id: str = info["id"]
        self.times: int | None = info["times"]

    def count(self) -> int:
        return int(self.client._call("GET", f"/expectations/{self.id}")["count"])

    def records(self) -> list[dict[str, Any]]:
        return list(self.client._call("GET", f"/expectations/{self.id}/calls")["calls"])

    def requests(self) -> list[RequestRecord]:
        return [RequestRecord.from_public(r) for r in self.records()]

    def delete(self) -> None:
        """Remove this expectation (it no longer answers, counts or fails verification)."""
        self.client._call("DELETE", f"/expectations/{self.id}")

    def verify(self) -> None:
        got = self.count()
        if self.times is not None and got != self.times:
            raise AssertionError(self._describe(f"expected {self.times} call(s), got {got}"))

    def wait(
        self, calls: int | None = None, timeout: float = 60, interval: float = 0.2
    ) -> list[RequestRecord]:
        """Poll until at least ``calls`` (default: ``times`` or 1) matching calls arrived."""
        want = calls if calls is not None else (self.times or 1)
        deadline = time.monotonic() + timeout
        while True:
            got = self.count()
            if got >= want:
                return self.requests()
            if time.monotonic() >= deadline:
                raise AssertionError(
                    self._describe(f"waited {timeout:g}s for {want} call(s), got {got}")
                )
            time.sleep(interval)

    def _describe(self, problem: str) -> str:
        label = self.info.get("name") or f"{self.info.get('method') or 'ANY'} {self.info['path']}"
        unmatched = self.client.requests(unmatched_only=True)
        hint = ""
        if unmatched:
            hint = "; unmatched calls: " + ", ".join(
                f"{r.method} {r.host}{r.path}" for r in unmatched[-5:]
            )
        return f"expectation {self.id} ({self.info['mock']}: {label}): {problem}{hint}"
