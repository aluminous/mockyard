"""``yard.rollouts``: drive, record and time-scale the real Argo Rollouts (cluster backend).

    ro = yard.rollouts.rollout("main", "demo", namespace="demo")   # RolloutProbe
    with yard.rollouts.record("main/demo/demo", out=FIXTURES) as rec:
        ... deploy ...
        ro.wait_for("Paused", step=1); ro.promote()
        ro.wait_for("Healthy")
    yard.rollouts.verdict("checkout", "fail")        # the analysis-verdict mock
    with yard.rollouts.scaled(0.01): ...             # timed pauses at 1 % (this test)

docs/testing.md, "Rollouts in tests".
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mockyard.cluster.rollout_record import RolloutRecorder, Target
from mockyard.cluster.rollout_time import Cluster, RolloutAccelerator
from mockyard.cluster.rollout_verdict import DEFAULT_NAME, VERDICTS, template_values
from mockyard.testing.facades import placeholder

if TYPE_CHECKING:
    from mockyard.cluster.rollout import RolloutProbe
    from mockyard.testing.yard import Yard, YardSession


def topology_scale(session: YardSession) -> float:
    info = (session.endpoints.info or {}).get("rollouts") or {}
    return float(info.get("time_scale", 1.0))


def _journal(session: YardSession) -> Any:
    """A callback writing accelerator actions to the journal (its own client: it runs on the
    accelerator's thread)."""
    from mockyard_emulators.core.client import AdminClient
    from mockyard_emulators.core.journal import EventDraft

    client = AdminClient(session.endpoints.admin, timeout=10.0)

    def emit(action: dict[str, Any]) -> None:
        client.append([EventDraft("rollouts", f"rollouts.time_scale.{action['action']}",
                                  data=action)])

    emit.close = client.close  # type: ignore[attr-defined]
    return emit


def accelerator(session: YardSession) -> RolloutAccelerator:
    """The session's accelerator (started on first use; one per session)."""
    acc: RolloutAccelerator | None = getattr(session, "_rollouts_accelerator", None)
    if acc is None:
        clusters = [Cluster(k, h.kubectl) for k, h in (session.endpoints.clusters or {}).items()
                    if "argo-rollouts" in getattr(h, "components", ())]
        on_action = None
        try:
            on_action = _journal(session)
        except Exception:  # no control endpoint: actions stay in `acc.actions`
            on_action = None
        acc = RolloutAccelerator(clusters, 1.0, on_action=on_action)
        acc.scale = topology_scale(session)
        acc.start()
        session._rollouts_accelerator = acc  # type: ignore[attr-defined]
    return acc


def close_session(session: YardSession) -> None:
    acc: RolloutAccelerator | None = getattr(session, "_rollouts_accelerator", None)
    if acc is not None:
        acc.stop()
        close = getattr(acc.on_action, "close", None)
        if close is not None:
            close()
        session._rollouts_accelerator = None  # type: ignore[attr-defined]


def begin(yard: Yard) -> None:
    """Before each test: the topology's time scale again (a test's `time_scale` lasts for that
    test only); starts the accelerator when the topology asks for one."""
    session = yard.session
    acc: RolloutAccelerator | None = getattr(session, "_rollouts_accelerator", None)
    scale = topology_scale(session)
    if acc is not None:
        acc.scale = scale
    elif scale < 1 and session.endpoints.clusters:
        accelerator(session)


class Rollouts:
    def __init__(self, yard: Yard) -> None:
        self.yard = yard

    def _clusters(self) -> dict[str, Any]:
        clusters = self.yard.session.endpoints.clusters or {}
        if not clusters:
            raise placeholder("rollouts", "the cluster backend: run pytest with "
                              "`--mockyard-backend cluster --mockyard-topology FILE`")
        return clusters

    def rollout(self, cluster: str, name: str, *, namespace: str) -> RolloutProbe:
        """The Rollout `namespace/name` in `cluster`: `state()`, `wait_for(...)`, `promote`,
        `abort`, `retry`, `undo`, `set_pods_ready` (the same as
        `yard.cluster(cluster).rollout(name, namespace=...)`)."""
        return self.yard.cluster(cluster).rollout(name, namespace=namespace)

    # -- recorder ----------------------------------------------------------------------------
    def record(self, *rollouts: str | tuple[str, str, str], out: str | Path | None = None,
               normalised: bool = True, times: bool = True) -> RolloutRecorder:
        """Start recording `"<cluster>/<namespace>/<name>"` Rollouts; returns the running
        `RolloutRecorder` (a context manager: leaving it, or `stop()`, writes the files).
        `out`: folder for `<cluster>.<namespace>.<name>.json` (None: in memory only,
        `recorder.timelines`). Timelines recorded under a time scale say so (`time_scale`,
        `time_scale_actions`)."""
        clusters = self._clusters()
        targets = []
        for ref in rollouts:
            parts = ref.split("/") if isinstance(ref, str) else list(ref)
            if len(parts) != 3:
                raise ValueError(f"{ref!r}: expected '<cluster>/<namespace>/<name>'")
            key, ns, name = parts
            if key not in clusters:
                raise KeyError(f"no cluster {key!r} (clusters: {', '.join(sorted(clusters))})")
            h = clusters[key]
            pin = h.profile.argo_rollouts
            targets.append(Target(key, h.kubectl, ns, name, pin.version if pin else None))
        acc = getattr(self.yard.session, "_rollouts_accelerator", None)
        rec = RolloutRecorder(targets, Path(out) if out is not None else None,
                              normalised=normalised, times=times, accelerator=acc)
        return rec.start()

    # -- time scale --------------------------------------------------------------------------
    @property
    def time_scale(self) -> float:
        """The current scale (topology `rollouts.time_scale` unless this test set it)."""
        acc = getattr(self.yard.session, "_rollouts_accelerator", None)
        return acc.scale if acc is not None else topology_scale(self.yard.session)

    @time_scale.setter
    def time_scale(self, value: float) -> None:
        self._clusters()
        accelerator(self.yard.session).scale = value

    @contextlib.contextmanager
    def scaled(self, value: float) -> Iterator[RolloutAccelerator]:
        """`time_scale` = `value` inside the block, the previous value after it."""
        before = self.time_scale
        self.time_scale = value
        try:
            yield accelerator(self.yard.session)
        finally:
            self.time_scale = before

    @property
    def actions(self) -> list[dict[str, Any]]:
        """What the time scale did this session (also journal events `rollouts.time_scale.*`:
        `pause_skipped`, `analysis_scaled`, `scale_down_delay_scaled`)."""
        acc = getattr(self.yard.session, "_rollouts_accelerator", None)
        return list(acc.actions) if acc is not None else []

    # -- analysis verdicts -------------------------------------------------------------------
    def verdict(self, key: str, verdict: str | None = None, *, value: float | None = None,
                mock: str = DEFAULT_NAME) -> dict[str, Any]:
        """Set what the analysis-verdict mock answers for `key`: `pass`, `fail`,
        `inconclusive` or `hang` (measurement errors; the run stays Running), or a raw
        `value` for your own conditions. Lasts until the next reset (default: pass)."""
        if (verdict is None) == (value is None):
            raise ValueError("give a verdict or a value")
        if verdict is not None and verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
        body: dict[str, Any] = {"verdict": verdict} if verdict else {"value": value}
        return self._call("PUT", self.yard.mocks.url(mock, f"/control/{key}"), body)

    def verdict_values(self, template: Any = None, *, metric: str | None = None,
                       values: dict[str, float] | None = None, key: str = "default",
                       mock: str = DEFAULT_NAME) -> dict[str, Any]:
        """Make `pass`/`fail`/`inconclusive` answer values that meet **your own** template's
        conditions: `template` is your AnalysisTemplate (a file, YAML text or a dict; `metric`
        picks the metric) whose `successCondition`/`failureCondition` are read, e.g.
        `result[0] < 0.02` -> pass 0, fail 1, no inconclusive; or give `values=` directly.
        For `key` (default: every key without its own); lasts until the next reset."""
        if (template is None) == (values is None):
            raise ValueError("give a template or values")
        body = dict(values) if values is not None else template_values(template, metric)
        return self._call("PUT", self.yard.mocks.url(mock, f"/values/{key}"), body)

    def verdicts(self, *, mock: str = DEFAULT_NAME) -> dict[str, Any]:
        """Every key's verdict (`default` is what unknown keys get)."""
        return self._call("GET", self.yard.mocks.url(mock, "/control"), None)

    @staticmethod
    def _call(method: str, url: str, body: Any) -> dict[str, Any]:
        import httpx

        from mockyard_emulators.core.http import trust_env

        resp = httpx.request(method, url, json=body, timeout=10.0, trust_env=trust_env(url))
        if resp.status_code >= 400:
            raise AssertionError(f"analysis-verdict mock: {method} {url} -> "
                                 f"{resp.status_code} {resp.text[:300]} (is the mock in "
                                 "mounts.mocks? `mockyard rollouts verdict-mock`)")
        return dict(resp.json())
