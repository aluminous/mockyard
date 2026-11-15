"""A scripted CommandRunner for unit tests: no subprocess is started."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mockyard.core.runner import CommandRunner

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples" / "topologies"

Response = tuple[int, str, str]


@dataclass
class Rule:
    tokens: tuple[str, ...]
    respond: Callable[[tuple[str, ...], str | None], Response]

    def matches(self, argv: tuple[str, ...]) -> bool:
        it = iter(argv)
        return all(any(tok == a for a in it) for tok in self.tokens)


class FakeRunner(CommandRunner):
    """Rules match when all tokens appear in the command line in order; the latest rule wins.
    Unmatched commands succeed with empty output."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.rules: list[Rule] = []

    def on(
        self,
        *tokens: str,
        rc: int = 0,
        stdout: str | Any = "",
        stderr: str = "",
        fn: Callable[[tuple[str, ...], str | None], Response] | None = None,
    ) -> None:
        if not isinstance(stdout, str):
            stdout = json.dumps(stdout)
        self.rules.append(Rule(tokens, fn or (lambda _a, _i: (rc, stdout, stderr))))

    def _spawn(
        self,
        argv: tuple[str, ...],
        input: str | None,
        env: dict[str, str] | None,
        timeout: float,
        cwd: Path | None,
    ) -> Response:
        self.calls.append((argv, input))
        for rule in reversed(self.rules):
            if rule.matches(argv):
                return rule.respond(argv, input)
        return 0, "", ""

    def commands(self, *tokens: str) -> list[tuple[str, ...]]:
        probe = Rule(tokens, lambda _a, _i: (0, "", ""))
        return [argv for argv, _ in self.calls if probe.matches(argv)]


class FakeCurl:
    """Stands in for the system curl behind a real `mockyard.fetch.Fetcher`: serves `files`
    (url -> bytes), 404 otherwise, and records every requested URL."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.requested: list[str] = []

    def get(self, url: str, out: Path, **_: Any) -> Any:
        from mockyard.fetch.curl import CurlResponse

        self.requested.append(url)
        body = self.files.get(url)
        if body is None:
            return CurlResponse(url, 404, {}, 0, 0, "", out)
        out.write_bytes(body)
        return CurlResponse(url, 200, {}, len(body), 0, "", out)

    def version(self) -> str:
        return "curl 8.7.1 (fake) libcurl/8.7.1 LibreSSL/3.3.6\n"


def fake_fetcher(root: Path, files: dict[str, bytes] | None = None, *,
                 offline: bool = False) -> Any:
    from mockyard.fetch.cache import Cache
    from mockyard.fetch.fetcher import Fetcher

    return Fetcher(Cache(root), curl=FakeCurl(files), offline=offline,  # type: ignore[arg-type]
                   attempts=1, backoff=0)
