"""One GHES case: requests and git commands replayed against the emulator, over HTTP only.

No real GHES was recorded, so a case is checked in two ways:

* every answer and webhook fits GitHub's own description of the 3.16 API (``openapi.py``);
* everything is as in the case's **baseline** (``fixtures/ghes/baseline/<case>.json``), which
  ``python -m parity record`` wrote from the emulator. A baseline proves that nothing changed,
  not that the behaviour is right.

A case (``cases/ghes/<name>.yaml``) is a list of steps, explained in ``docs/parity.md``.
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml

from . import openapi
from .compare import differences
from .replay import Check
from .sink import GoldenSink
from .targets import ROOT, SRC, serve

CASES = Path(__file__).parent / "cases" / "ghes"
CONFIG = ROOT / "fixtures" / "ghes" / "config"
BASELINE = ROOT / "fixtures" / "ghes" / "baseline"
TOKENS = {"admin": "ghp_admin_token_0001", "alice": "ghp_alice_token_0002",
          "bob": "ghp_bob_token_0003"}
SECRETS = ("whsec-ci-bot", "whsec-deployer", "whsec-hook")
"""Webhook secrets of the configuration and of the hooks that cases create."""
STEP = {"body", "headers", "save", "status", "why"}
USUAL = {
    "server": "GitHub.com", "x-github-enterprise-version": "3.16.0",
    "x-github-request-id": "<request id>", "x-github-media-type": "github.v3; format=json",
    "x-github-api-version-selected": "2022-11-28",
    "vary": "Accept, Authorization, Cookie, X-GitHub-OTP",
    "cache-control": "private, max-age=60, s-maxage=60", "x-accepted-oauth-scopes": "",
    "x-oauth-scopes": "repo, workflow", "x-ratelimit-limit": "5000",
    "x-ratelimit-reset": "<now+60m>", "x-ratelimit-resource": "core",
    "content-type": "application/json; charset=utf-8"}
"""Headers of most answers: a baseline holds only what differs (null: not sent)."""


# --------------------------------------------------------------------------------- cases


@dataclass
class GhesCase:
    name: str
    spec: Mapping[str, Any]
    record: bool = False
    """Write the baseline instead of comparing with it."""

    @property
    def extra(self) -> Mapping[str, Any]:
        return self.spec

    @property
    def file(self) -> Path:
        return BASELINE.parent / f"{self.name.replace('ghes/', 'baseline/')}.json"

    @cached_property
    def baseline(self) -> list[dict[str, Any]]:
        return unfold(json.loads(self.file.read_text()))

    def replay(self, target: Any) -> GhesReplay:
        return GhesReplay(self, target)


def load_ghes_cases() -> dict[str, GhesCase]:
    return {name: GhesCase(name, yaml.safe_load(p.read_text()))
            for p in sorted(CASES.glob("*.yaml")) for name in [f"ghes/{p.stem}"]}


class GhesEmulator:
    """``mockyard-emulators ghes serve`` with ``fixtures/ghes/config``, in its own process."""

    name = "emulator"

    def __init__(self, src: Path = SRC) -> None:
        self.src = src

    def __enter__(self) -> GhesEmulator:
        self.sink = GoldenSink(0.0).__enter__()
        self.config: Any = None
        self._server = contextlib.ExitStack()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.close()
        self.sink.__exit__(None, None, None)

    def begin(self, config: Mapping[str, Any]) -> None:
        """The seeded state; a process of its own for another configuration."""
        if config != self.config:
            self._server.close()
            self.config = None
            with contextlib.ExitStack() as stack:
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="parity-")))
                shutil.copytree(CONFIG, tmp / "config")
                path = tmp / "config" / "ghes.yaml"
                path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text()), **config}))
                self.url = stack.enter_context(serve("ghes", tmp, self.src))
                self.http = stack.enter_context(httpx.Client(timeout=60))
                self._server = stack.pop_all()
            self.config = config
        for path in ("/__admin/epoch", "/__ghes/reset"):  # as the harness resets
            self.http.post(self.url + path).raise_for_status()
        self.sink.clear()
        self.sink.seq = 0

    def webhooks(self) -> list[dict[str, Any]]:
        """What the webhook receiver got since the last call, each receiver in order."""
        self.http.post(f"{self.url}/__ghes/webhooks/drain").raise_for_status()
        got = sorted(self.sink.requests, key=lambda r: r["path"])
        self.sink.clear()
        return got


# -------------------------------------------------------------------------------- replay


class GhesReplay:
    def __init__(self, case: GhesCase, target: GhesEmulator) -> None:
        self.case = case
        self.target = target
        self.checks: list[Check] = []
        self.vars: dict[str, Any] = {}

    def run(self) -> list[Check]:
        steps = self.play()
        if self.case.record:
            BASELINE.mkdir(exist_ok=True)
            self.case.file.write_text(json.dumps(fold(steps), indent=1) + "\n")
            return self.checks
        rec = self.case.baseline
        if [s["step"] for s in rec] != [s["step"] for s in steps]:
            raise RuntimeError("the baseline has other steps: run "
                               f"`python -m parity record {self.case.name}`")
        for n, (a, b) in enumerate(zip(rec, steps, strict=True), 1):
            c = differences(a, b)
            self.checks.append(Check("GHES baseline", f"step {n} ({a['step']})", c.matched,
                                     c.leaves, c.waived, [str(d) for d in c.diffs]))
        return self.checks

    def play(self) -> list[dict[str, Any]]:
        """Run the steps; returns what happened, normalised."""
        self.target.begin(self.case.spec.get("config", {}))
        self.names = Names(self.target.url, self.target.sink.url)
        self.vars = {"host": self.target.url, "sink": self.target.sink.url,
                     **{u: self.target.url.replace("//", f"//{u}:{t}@")
                        for u, t in TOKENS.items()}}
        hooks = "${sink}" in json.dumps(self.case.spec["steps"])
        out = []
        with tempfile.TemporaryDirectory(prefix="parity-git-") as tmp:
            for step in self.case.spec["steps"]:
                done = self._git(step["git"], tmp) if "git" in step else self._request(step)
                if hooks and (sent := [self._webhook(r) for r in self.target.webhooks()]):
                    done["webhooks"] = sent
                out.append(done)
        return out

    def _request(self, step: Mapping[str, Any]) -> dict[str, Any]:
        who, line = next((k, v) for k, v in step.items() if k not in STEP)
        method, url = line.split(" ", 1)
        path = self.fill(url)
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "parity",
                   **self._auth(self.fill(who)), **self.fill(step.get("headers", {}))}
        kw = {"json": self.fill(step["body"])} if "body" in step else {}
        if isinstance(kw.get("json"), str):  # not JSON, on purpose
            kw = {"content": kw["json"]}
        want = step.get("status", 200)
        name = f"{who}: {line}"
        try:
            resp = self.target.http.request(
                method, path if path.startswith("http") else f"{self.target.url}/api/v3{path}",
                headers={k: v for k, v in headers.items() if v is not None}, **kw)
        except httpx.TransportError:
            if want != "no answer":
                raise
            return {"step": name, "status": want}
        is_json = resp.headers.get("content-type", "").startswith("application/json") and \
            resp.content
        body = resp.json() if is_json else resp.text or None
        if "save" in step:
            self.vars[step["save"]] = body
            self.vars[f"{step['save']}_headers"] = dict(resp.headers)
        if resp.status_code != want and not (want == 200 and resp.status_code < 300):
            raise RuntimeError(f"{name}: the case expects {want}, got {resp.status_code} "
                               f"{resp.text[:300]}")
        done: dict[str, Any] = {"step": name}
        route = operation(method, path) if not path.startswith("http") else None
        if route:
            done["operation"] = route
            self._describe(name, lambda: self._fits(resp, route, headers["Accept"]))
        got = {k: self.names.of(v, k) for k, v in resp.headers.items()
               if k not in ("date", "content-length")}
        return {**done, "status": resp.status_code,
                "headers": {**{k: v for k, v in got.items() if USUAL.get(k) != v},
                            **{k: None for k in USUAL if k not in got}},
                "body": self.names.of(body)}

    @staticmethod
    def _fits(resp: httpx.Response, route: str, accept: str) -> None:
        documented = openapi.operations()[route][2]["responses"]
        if str(resp.status_code) in documented:
            if resp.request.method != "HEAD" and (not resp.content or resp.headers[
                    "content-type"].startswith("application/json")):
                openapi.validate(resp, route, media=accept.removesuffix("+json")
                                 if "object" in accept else None)
        else:
            openapi.validate_error(resp, route)

    def _describe(self, what: str, check: Any) -> None:
        """One answer or webhook against the 3.16 description."""
        try:
            check()
            diffs = []
        except (AssertionError, KeyError) as exc:
            diffs = [f"{type(exc).__name__}: {exc}"]
        self.checks.append(Check("GHES 3.16 description", what, 1 - len(diffs), 1, [], diffs))

    def _webhook(self, req: Mapping[str, Any]) -> dict[str, Any]:
        headers = {k.lower(): v for k, v in req["headers"]}
        text = req["bodyText"]
        form = "form" in headers["content-type"]
        payload = json.loads(parse_qs(text)["payload"][0] if form else text)
        event = headers["x-github-event"]
        keys = [f"{event}-{payload.get('action')}".replace("_", "-"), event]
        key = next((k for k in keys if k in openapi.subset()["x-webhooks"]), keys[0])
        self._describe(f"webhook {key}", lambda: openapi.validate_webhook(key, payload, {
            "x-hub-signature-256": "(unsigned)", **headers}))
        for name, digest in (("x-hub-signature", "sha1"), ("x-hub-signature-256", "sha256")):
            if name in headers:
                headers[name] = next((f"<signed with {s}>" for s in SECRETS if headers[name] == (
                    f"{digest}=" + hmac.new(s.encode(), text.encode(), digest).hexdigest())),
                    headers[name])
        return {"to": req["path"], "event": key, "headers": {
            k: self.names.of(v, k) for k, v in headers.items()
            if k not in ("host", "content-length", "accept", "accept-encoding", "connection")},
            "body": self.names.of(payload)}

    def _git(self, script: str, cwd: str) -> dict[str, Any]:
        """A shell script; kept are what it printed and what the server said."""
        who = {"NAME": "Pusher", "EMAIL": "pusher@acme.test", "DATE": "2026-02-01T00:00:00Z"}
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") and not k.lower().endswith("_proxy")}
        proc = subprocess.run(
            ["sh", "-ec", self.fill(script)], cwd=cwd, capture_output=True, text=True, timeout=60,
            env={**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
                 **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in who.items()}})
        if proc.returncode:
            raise RuntimeError(f"git step failed:\n{script}\n{proc.stdout}{proc.stderr}")
        said = [line.rstrip() for line in proc.stderr.splitlines()
                if line.startswith(("remote:", " ! ", "fatal:"))]
        return {"step": f"git: {script}", "output": self.names.of(proc.stdout.splitlines()),
                "server": self.names.of(said)}

    # ------------------------------------------------------------------------ variables

    def fill(self, value: Any) -> Any:
        """``${name.key}`` -> the saved answer's value; alone in a string, with its type."""
        if isinstance(value, dict):
            return {k: self.fill(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.fill(v) for v in value]
        if not isinstance(value, str):
            return value
        whole = re.fullmatch(r"\$\{([^}]+)\}", value)
        return self._var(whole[1]) if whole else re.sub(
            r"\$\{([^}]+)\}", lambda m: str(self._var(m[1])), value)

    def _var(self, name: str) -> Any:
        value: Any = self.vars
        for key in name.split("."):
            value = value[int(key)] if isinstance(value, list) else value[key]
        return value

    def _auth(self, who: str) -> dict[str, str]:
        if who == "anonymous":
            return {}
        kind, _, value = who.partition(" ")
        if kind == "app":
            return {"Authorization": f"Bearer {self._jwt(value)}"}
        if kind == "basic":
            return {"Authorization": "Basic " + base64.b64encode(value.encode()).decode()}
        return {"Authorization": f"token {value or TOKENS[who]}"}

    @staticmethod
    def _jwt(app: str) -> str:
        """An App's token without a real signature (enough unless ``auth.strict``)."""
        now = int(time.time())
        parts = [base64.urlsafe_b64encode(json.dumps(p).encode()).rstrip(b"=").decode() for p in (
            {"alg": "RS256", "typ": "JWT"}, {"iat": now - 30, "exp": now + 540, "iss": app})]
        return ".".join([*parts, "c2ln"])


# ----------------------------------------------------------------------- normalised values


class Names:
    """Values that differ from run to run, as names. The same value gets the same name all
    through a case (``<sha 2>``), so a mixed-up commit or delivery still shows."""

    PATTERN = re.compile(
        r"(?P<token>\bghs_\w{36}\b)|(?P<hash>\b[0-9a-f]{64}\b)|(?P<sha>\b[0-9a-f]{40}\b)"
        r"|(?P<uuid>\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b)"
        r"|(?P<time>\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))"
        r"|(?P<date>\b\w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d GMT)"
        r"|(?P<delivery>(?<=/deliveries/)\d+)|(?P<call>\bghes-\d+\b)|(?P<short>\b[0-9a-f]{7,39}\b)")

    def __init__(self, host: str, sink: str) -> None:
        self.hosts = [(u.split("//")[1], name) for u, name in ((host, "<host>"),
                                                                (sink, "<sink>"))]
        self.known: dict[tuple[str, str], str] = {}
        self.started = time.time()

    def name(self, kind: str, value: str) -> str:
        if set(value) == {"0"}:
            return value  # git's "no commit"
        count = sum(k == kind for k, _ in self.known) + 1
        return self.known.setdefault((kind, value), f"<{kind} {count}>")

    def when(self, seconds: float) -> str | None:
        """``<now>``, ``<now+60m>``; None for a time that is not about now."""
        minutes = round((seconds - self.started) / 300) * 5
        return None if abs(minutes) > 1440 else f"<now{minutes:+}m>" if minutes else "<now>"

    def text(self, text: str) -> str:
        for host, name in self.hosts:
            text = text.replace(host, name)
        text = re.sub(r"Python/[\d.]+", "Python/<version>", text)  # the webhook receiver's

        def one(m: re.Match[str]) -> str:
            kind = str(m.lastgroup)
            if kind == "short":  # of a commit already named
                return next((f"<{name[1:-1]} short>" for (k, v), name in self.known.items()
                             if k == "sha" and v.startswith(m[0])), m[0])
            if kind == "call":  # the emulator numbers them across resets
                return "<call>"
            if kind not in ("time", "date"):
                return self.name(kind, m[0])
            at = parsedate_to_datetime(m[0]) if kind == "date" else datetime.fromisoformat(
                m[0].replace("Z", "+00:00"))
            return self.when(at.replace(tzinfo=at.tzinfo or UTC).timestamp()) or m[0]

        return self.PATTERN.sub(one, text)

    def of(self, value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            delivery = "guid" in value and "delivered_at" in value
            return {self.text(k): self.name("delivery", str(v)) if delivery and k == "id"
                    else self.of(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [self.of(v, key) for v in value]
        if key == "git" and isinstance(value, str):  # /__ghes/healthz: the server's version
            return "<git version>"
        if key == "etag":  # of a body with times in it
            return re.sub(r"[0-9a-f]{64}", "<hash>", value)
        if key in VARIES:
            return f"<{key}>"
        if key in ("x-github-request-id", "last_request_id"):
            return "<request id>" if re.fullmatch(r"[0-9A-F]+(:[0-9A-F]+){4}", value) else value
        if key == "node_id" and isinstance(value, str) and ":" in (plain := decoded(value)):
            return f"<base64 {self.text(plain)}>"
        number = str(int(value)) if isinstance(value, int | float) else value if (
            key == "x-ratelimit-reset") else ""
        if re.fullmatch(r"\d{10}", number):
            return self.when(int(number)) or value
        return self.text(value) if isinstance(value, str) else value


VARIES = {"duration", "duration_ms", "seq", "last_seq", "first_seq", "ts", "n", "epoch",
          "sent"}


def decoded(value: str) -> str:
    try:
        return base64.b64decode(value, validate=True).decode()
    except ValueError:
        return ""


def operation(method: str, path: str) -> str | None:
    """The operation of the 3.16 description a request is for: of the templates that fit, the
    one with the most fixed words. Some parameters may hold slashes."""
    path = urlsplit(path).path
    fits = [(len(re.sub(r"\{\w+\}", "", template)), oid)
            for oid, (verb, template, _) in openapi.operations().items()
            if verb == ("GET" if method == "HEAD" else method) and re.fullmatch(re.sub(
                r"\\\{(\w+)\\\}", lambda m: ".*" if m[1] in ("ref", "path", "branch", "basehead")
                else "[^/]+", re.escape(template)), path)]
    return max(fits)[1] if fits else None


# ----------------------------------------------------------------------------- baselines

SAME = "same as "
"""An object seen before in the case is written as ``same as <step>.<path>``: the files stay
readable, and a changed user or repository field changes one place."""


def big(value: Any) -> bool:
    return isinstance(value, dict) and len(value) > 5


def parts(value: Any) -> Iterator[tuple[Any, Any]]:
    return iter(value.items() if isinstance(value, dict) else enumerate(value))


def fold(steps: list[dict[str, Any]]) -> Any:
    seen: dict[str, str] = {}

    def walk(value: Any, path: str) -> Any:
        if not isinstance(value, dict | list):
            return value
        if big(value):
            first = seen.setdefault(json.dumps(value), path)
            if first != path:
                return SAME + first
        done = [(k, walk(v, f"{path}.{k}")) for k, v in parts(value)]
        return dict(done) if isinstance(value, dict) else [v for _, v in done]

    return [walk(s, str(n)) for n, s in enumerate(steps, 1)]


def unfold(steps: Any) -> list[dict[str, Any]]:
    seen: dict[str, Any] = {}

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, str) and value.startswith(SAME) and value[len(SAME):] in seen:
            return seen[value[len(SAME):]]
        if not isinstance(value, dict | list):
            return value
        out: Any = {} if isinstance(value, dict) else []
        if big(value):
            seen[path] = out
        for k, v in parts(value):
            item = walk(v, f"{path}.{k}")
            out.append(item) if isinstance(out, list) else out.update({k: item})
        return out

    return [walk(s, str(n)) for n, s in enumerate(steps, 1)]
