"""``Yard``: the per-test handle on a running stack (the ``yard`` fixture returns one)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable
from functools import cached_property
from pathlib import Path
from typing import Any

import httpx

from mockyard.core import timing
from mockyard.serve.localenv import NotServing, Served, app_env
from mockyard.testing.backend import BackendError, Endpoints
from mockyard.testing.facades import (
    App,
    Events,
    GitHub,
    Mocks,
    Spinnaker,
    State,
    placeholder,
    wait_until,
)
from mockyard.testing.reset_hook import DEFAULT_TIMEOUT, ResetHook
from mockyard.testing.timings import SessionTimings
from mockyard_emulators.core.client import AdminClient
from mockyard_emulators.core.http import trust_env
from mockyard_emulators.ghes.client import GhesAdmin


class ResetFailed(RuntimeError):
    """``POST /__admin/reset`` failed (the message names each component that failed), or a
    project reset hook did (its file, function and traceback)."""


def safe_test_id(test_id: str, limit: int = 120) -> str:
    """A file-system safe, readable, unique folder name for a pytest node id."""
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", test_id.replace("::", "__")).strip("._") or "test"
    if len(clean) > limit:
        digest = hashlib.sha1(test_id.encode()).hexdigest()[:10]
        clean = f"{clean[: limit - 11]}-{digest}"
    return clean


class YardSession:
    """Clients shared by every test of a session (one per endpoint)."""

    def __init__(self, endpoints: Endpoints, *, timings: SessionTimings | None = None) -> None:
        self.endpoints = endpoints
        self.timings = timings or SessionTimings()
        """Where the session's time goes (``yard.timings``; docs/performance.md)."""
        self.admin = AdminClient(endpoints.admin, timeout=30.0)
        self.control = httpx.Client(base_url=endpoints.control, timeout=60.0,
                                    trust_env=trust_env(endpoints.control))
        self._ghes: GhesAdmin | None = None
        self._mocks: Mocks | None = None
        self._spinnaker: Spinnaker | None = None
        self._app: App | None = None
        self.reset_hooks: list[ResetHook] = []
        """Project code every ``Yard.reset()`` runs, in order (docs/testing.md, "Reset
        hook"); the topology's ``reset_hook`` is first."""
        hook = endpoints.info.get("reset_hook")
        if isinstance(hook, dict) and hook.get("path"):
            self.reset_hooks.append(ResetHook.from_file(
                hook["path"], str(hook.get("function") or "reset"),
                float(hook.get("timeout") or DEFAULT_TIMEOUT)))

    def add_reset_hook(self, fn: Callable[[Yard], Any], *, label: str | None = None,
                       timeout: float = DEFAULT_TIMEOUT) -> ResetHook:
        """Run ``fn(yard)`` on every reset from now on, after the topology's hook."""
        hook = ResetHook(fn, label=label, timeout=timeout)
        self.reset_hooks.append(hook)
        return hook

    @property
    def app(self) -> App | None:
        """The application under test (cluster backend with a topology ``app:``), else None."""
        info = self.endpoints.info.get("app")
        if self._app is None and isinstance(info, dict) and info.get("url"):
            self._app = App(info["url"], name=str(info.get("name", "app")),
                            health=info.get("health"), reset_path=info.get("reset"),
                            reset_quiet=float(info.get("reset_quiet", 2.0)),
                            in_cluster_url=info.get("in_cluster_url"))
        return self._app

    @property
    def ghes(self) -> GhesAdmin:
        if self._ghes is None:
            self._ghes = GhesAdmin(self.endpoints.component("ghes"))
        return self._ghes

    @property
    def mocks(self) -> Mocks:
        if self._mocks is None:
            ca = self.endpoints.info.get("cluster_ca")
            self._mocks = Mocks(self.endpoints.component("mocks"), served=lambda: self.served,
                                ca_file=Path(ca) if ca else None)
        return self._mocks

    @cached_property
    def served(self) -> Served:
        """The proxy port and CA files of a local or attached ``serve all`` (``yard.env()``)."""
        ep = self.endpoints
        try:
            return Served.from_info({**ep.info, "control": ep.control,
                                     "components": ep.components}, f"serve at {ep.control}")
        except NotServing as exc:
            if ep.info.get("cluster_ca"):
                raise BackendError(
                    "yard.env() and yard.mocks.proxy_url work with the local and attach "
                    "backends (`serve all` on this machine); in a cluster the application "
                    "mounts ConfigMap mockyard-ca and resolves mock hostnames itself "
                    "(docs/tls.md, \"In a cluster\"); yard.mocks.ca_file is that CA on this "
                    "machine") from None
            raise BackendError(f"{exc.message}; yard.env() and yard.mocks.proxy_url work with "
                               "the local and attach backends (`serve all` on this machine)"
                               ) from None

    @property
    def spinnaker(self) -> Spinnaker:
        """The Spinnaker emulator's Gate API (docs/spinnaker.md)."""
        if self._spinnaker is None:
            try:
                url = self.endpoints.component("spinnaker")
            except (KeyError, BackendError) as exc:
                raise BackendError(
                    "the Spinnaker emulator is not running in this environment: add a "
                    "spinnaker/ folder to the emulator config (docs/spinnaker.md)"
                ) from exc
            self._spinnaker = Spinnaker(url)
            self._map_ghes(self._spinnaker)
        return self._spinnaker

    def _map_ghes(self, spinnaker: Spinnaker) -> None:
        """Artifact references a test builds from ``yard.github.url`` reach the GHES emulator
        from the Spinnaker emulator too: locally that URL is GHES itself; with the cluster
        backend it is this machine's forward, which the emulator Pod maps to its GHES."""
        ghes = self.endpoints.components.get("ghes")
        if not ghes:
            return
        mapping = ({httpx.URL(ghes).netloc.decode(): "ghes"} if self.endpoints.clusters
                   else {"ghes": ghes})
        with contextlib.suppress(Exception):  # an emulator without /hosts: nothing to map
            spinnaker.map_hosts(mapping)

    def has(self, component: str) -> bool:
        return component in self.endpoints.components

    def reset(self) -> dict[str, Any]:
        resp = self.control.post("/__admin/reset")
        try:
            body = resp.json()
        except ValueError:
            body = {"error": resp.text}
        if resp.status_code != 200:
            raise ResetFailed(f"mockyard reset failed ({resp.status_code}): "
                              f"{body.get('error', body)}")
        return dict(body)

    def set_test(self, test_id: str | None) -> None:
        resp = self.control.put("/__admin/test", json={"test": test_id})
        if resp.status_code != 200:
            raise ResetFailed(f"setting the test id failed: {resp.text}")

    def close(self) -> None:
        from mockyard.testing import jenkins, rollouts

        jenkins.close_session(self)
        from mockyard.testing.cluster import resume_paused

        resume_paused()
        rollouts.close_session(self)
        self.admin.close()
        self.control.close()
        if self._ghes is not None:
            self._ghes.close()
        if self._mocks is not None:
            self._mocks.close()
        if self._spinnaker is not None:
            self._spinnaker.close()
        if self._app is not None:
            self._app.close()


class Yard:
    """Everything a test touches. Built by the ``yard`` fixture; usable without pytest too::

        session = YardSession(AttachBackend("http://127.0.0.1:7300").start())
        yard = Yard(session, "manual-run"); yard.begin()
    """

    def __init__(self, session: YardSession, test_id: str) -> None:
        self.session = session
        self.test_id = test_id
        self._names = 0
        self._epoch = 0
        self.epoch_start = 1
        """Seq of this test's ``control.epoch.bumped`` event (start of its journal slice)."""
        self.last_reset: dict[str, Any] = {}
        self.mocks_after = 0
        """Seq of the mock host's newest call when the last reset finished: calls up to it
        (late calls of the previous test, during the app's quiet period) are not verified."""

    # -------------------------------------------------------------------- lifecycle

    def end(self) -> None:
        """After the test: remove what it created through ``yard.jenkins``."""
        from mockyard.testing import jenkins

        jenkins.end(self)

    def begin(self) -> None:
        """Set the test id and reset to baseline (what the fixture does before each test)."""
        from mockyard.testing import rollouts

        self.session.set_test(self.test_id)
        self.reset()
        rollouts.begin(self)
        self._egress_before = self._egress_counts() if self._egress_fail_tests() else None
        self._images_since = time.time()

    # -- egress (topology `egress.fail_tests`) ------------------------------------------------
    _egress_before: dict[str, dict[str, int]] | None = None

    def _egress_fail_tests(self) -> bool:
        info = (self.session.endpoints.info or {}).get("egress") or {}
        return bool(info.get("fail_tests"))

    def _egress_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for key, handle in (self.session.endpoints.clusters or {}).items():
            out[key] = {a.key: a.count for a in handle.egress_attempts()}
        return out

    _images_since: float | None = None

    def verify_images(self) -> None:
        """Images the registry proxy refused while this test ran (an image a pod uses is not
        declared under `images:`) raise AssertionError (after a passing test)."""
        if self._images_since is None:
            return
        found: list[str] = []
        for key, handle in (self.session.endpoints.clusters or {}).items():
            try:
                found += [f"  {key}: {v.message()}"
                          for v in handle.undeclared_images(since=self._images_since)]
            except RuntimeError:  # not an environment with a registry proxy
                continue
        if found:
            raise AssertionError("undeclared images requested while the test ran:\n"
                                 + "\n".join(found))

    def verify_egress(self) -> None:
        """With `egress.fail_tests: true`: attempts to reach outside the environment made
        while this test ran raise AssertionError (after a passing test)."""
        if self._egress_before is None:
            return
        new: list[str] = []
        for key, handle in (self.session.endpoints.clusters or {}).items():
            seen = self._egress_before.get(key, {})
            for a in handle.egress_attempts():
                if a.count > seen.get(a.key, 0):
                    new.append(f"  {key}: {a} (+{a.count - seen.get(a.key, 0)})")
        if new:
            raise AssertionError(
                "unexpected egress while the test ran (topology egress.fail_tests):\n"
                + "\n".join(new)
                + "\nallow the destination with `egress.allow` or remove the dependency")

    def reset(self) -> int:
        """Reset every component to baseline in a new epoch; returns the epoch.

        Order (docs/testing.md, "Reset order"): Jenkins; then control's reset, in which
        Spinnaker goes first (cancel executions, delete what they applied from the target
        clusters through the ledger, wait until it is gone), then GHES and mocks, the journal
        quiesces and the epoch is bumped; then the application under test (``app.reset``),
        a quiet period (``app.reset_quiet``: late calls of the old epoch, such as Rollouts
        notifications already in flight, land now) and a second app reset that discards them;
        last the project's reset hooks (topology ``reset_hook``), which get this object.
        """
        from mockyard.testing import jenkins

        tm: SessionTimings | None = getattr(self.session, "timings", None)
        outer = (tm.phase("reset") if tm is not None and timing.active() is not tm.recorder
                 else timing.span("reset"))
        control: timing.Span | None = None
        with outer as span:
            from mockyard.testing.cluster import resume_paused

            with timing.span("resume paused clusters"):
                resume_paused()  # before Spinnaker's reset deletes what it applied there
            with timing.span("jenkins reset"):
                jenkins.reset(self)  # back to baseline first (no builds still calling mocks)
            with timing.span("control reset") as cs:
                self.last_reset = self.session.reset()
            control = cs if isinstance(cs, timing.Span) else None
            self._epoch = int(self.last_reset["epoch"])
            self.epoch_start = int(self.last_reset["bump_seq"])
            app = self.session.app
            if app is not None and app.reset_path is not None:
                with timing.span("app reset"):
                    first = app.reset()
                if app.reset_quiet > 0:
                    with timing.span("app quiet", seconds=app.reset_quiet):
                        time.sleep(app.reset_quiet)
                    with timing.span("app reset again"):
                        app.reset()
                self.last_reset["app"] = first
            for hook in getattr(self.session, "reset_hooks", ()):
                with timing.span("reset hook", hook=hook.label):
                    hook.run(self)  # the project's own reset; ResetFailed names it
            if self.session.has("mocks"):
                self.mocks_after = self.session.mocks.last_seq()
        if tm is not None and isinstance(span, timing.Span):
            tm.record_reset(span, control, self.last_reset, test=self.test_id)
        return self._epoch

    @property
    def timings(self) -> SessionTimings:
        """Where this session's time went: setup, resets (with control's phases), fixture
        overhead and waits per test (docs/performance.md)."""
        return self.session.timings

    @property
    def epoch(self) -> int:
        return self._epoch

    def unique_name(self, prefix: str = "t") -> str:
        """``<prefix>-<6 hex of the test id>-<n>``: deterministic per test, DNS/repo safe."""
        self._names += 1
        base = re.sub(r"[^a-z0-9-]+", "-", prefix.lower()).strip("-") or "t"
        digest = hashlib.sha1(self.test_id.encode()).hexdigest()[:6]
        return f"{base}-{digest}-{self._names}"

    # ---------------------------------------------------------------------- facades

    @cached_property
    def github(self) -> GitHub:
        return GitHub(self.session.endpoints.component("ghes"), self.session.ghes)

    @property
    def ghes(self) -> GhesAdmin:
        """The GHES emulator's admin client (``fault``, ``calls``, ...; ``yard.github`` is the
        test-friendly facade on top of it)."""
        return self.session.ghes

    @property
    def mocks(self) -> Mocks:
        return self.session.mocks

    def env(self, *, java: bool = False) -> dict[str, str]:
        """``os.environ`` plus what ``mockyard serve exec`` sets: start the application under
        test with ``subprocess.Popen(cmd, env=yard.env())`` and it reaches every mock and
        emulator by its real hostname, ``http://`` and ``https://`` (docs/tls.md)."""
        return {**os.environ, **app_env(self.session.served, dict(os.environ), java=java)}

    @cached_property
    def events(self) -> Events:
        return Events(self.session.admin, self)

    @cached_property
    def state(self) -> State:
        return State(self.session.admin, self.session.control, self.session.endpoints.state_dir)

    @property
    def endpoints(self) -> Endpoints:
        return self.session.endpoints

    def wait_until(self, probe: Callable[[], Any], predicate: Callable[[Any], Any] | None = None,
                   *, description: str | None = None, timeout: float = 10.0,
                   interval: float = 0.1) -> Any:
        return wait_until(probe, predicate, description=description, timeout=timeout,
                          interval=interval)

    @cached_property
    def rollouts(self) -> Any:
        """The real Argo Rollouts: drive, record, time scale, analysis verdicts (cluster
        backend; docs/testing.md, "Rollouts in tests")."""
        from mockyard.testing.rollouts import Rollouts

        return Rollouts(self)

    @property
    def spinnaker(self) -> Spinnaker:
        """The Spinnaker emulator's Gate API (docs/spinnaker.md); shared by the session."""
        return self.session.spinnaker

    @cached_property
    def jenkins(self) -> Any:
        """The real Jenkins in the hub (cluster backend; docs/jenkins.md)."""
        from mockyard.testing import jenkins

        return jenkins.facade_for(self)

    @property
    def app(self) -> App:
        """The application under test (topology ``app:``, cluster backend; docs/testing.md)."""
        app = self.session.app
        if app is None:
            raise BackendError(
                "yard.app needs the cluster backend and an `app:` section in the topology "
                "(name, namespace, service, port; docs/topology.md)"
            )
        return app

    def cluster(self, name: str) -> Any:
        """A cluster of the environment by topology key (cluster backend only)."""
        session = getattr(self, "session", None)
        clusters = session.endpoints.clusters if session is not None else {}
        if not clusters:
            raise placeholder(f"cluster({name!r})", "the cluster backend: run pytest with "
                              "`--mockyard-backend cluster --mockyard-topology FILE`")
        from mockyard.testing.cluster import lookup

        return lookup(clusters, name)

    def credentials(self, entry: str | None = None) -> Any:
        """A `kubeconfigs` entry (`<namespace>/<secret>`; omitted: the only one): rotate or
        revoke its token, list what it may do (cluster backend only)."""
        session = getattr(self, "session", None)
        env = session.endpoints.environment if session is not None else None
        if env is None:
            raise placeholder(f"credentials({entry!r})", "the cluster backend: run pytest "
                              "with `--mockyard-backend cluster --mockyard-topology FILE`")
        from mockyard.testing.credentials import YardCredentials

        return YardCredentials(env, entry)

    # ----------------------------------------------------------- verification, artifacts

    def verify_mocks(self) -> None:
        """Unmatched calls and unmet expectations raise AssertionError (after a passing test)."""
        if self.session.has("mocks"):
            self.session.mocks.verify(after=self.mocks_after)

    def write_artifacts(self, root: Path) -> Path:
        """Copy this epoch's ``state/`` tree and journal slice to ``root/<test id>/``."""
        dest = root / safe_test_id(self.test_id)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        notes: dict[str, Any] = {"test": self.test_id, "epoch": self._epoch,
                                 "epoch_start": self.epoch_start,
                                 "control": self.session.endpoints.control,
                                 "components": self.session.endpoints.components}
        try:
            notes["seq"] = self.state.sync(timeout=5.0)
        except Exception as exc:  # artifacts are best effort: never mask the failure
            notes["sync_error"] = f"{type(exc).__name__}: {exc}"
        state_dir = self.session.endpoints.state_dir
        if state_dir is not None and state_dir.is_dir():
            shutil.copytree(state_dir, dest / "state",
                            ignore=shutil.ignore_patterns("history", ".*.tmp", ".tmp*"))
        try:
            events = self.events.list()
            with open(dest / "events.jsonl", "w") as fh:
                for event in events:
                    fh.write(event.to_json() + "\n")
            notes["events"] = len(events)
        except Exception as exc:
            notes["events_error"] = f"{type(exc).__name__}: {exc}"
        if self.session.has("mocks"):
            try:
                notes["mocks_verify"] = self.session.mocks._call(
                    "POST", "/verify", params={"after": self.mocks_after})
            except Exception as exc:
                notes["mocks_verify_error"] = f"{type(exc).__name__}: {exc}"
        try:
            from mockyard.testing import jenkins

            notes["jenkins_consoles"] = [str(p) for p in jenkins.write_artifacts(self, dest)]
        except Exception as exc:
            notes["jenkins_error"] = f"{type(exc).__name__}: {exc}"
        (dest / "mockyard.json").write_text(json.dumps(notes, indent=2, default=str) + "\n")
        return dest


__all__ = ["BackendError", "ResetFailed", "Yard", "YardSession", "safe_test_id"]
