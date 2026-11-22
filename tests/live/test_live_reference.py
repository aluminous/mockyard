"""M8: the reference scenario on three Kind clusters, environment `m8-ref`.

`examples/reference/mockyard.yaml`: hub (control, GHES, Spinnaker, mocks, the stand-in release
API) and two targets (Argo Rollouts + Istio, the notification ConfigMap). The chain: PR merged
in GHES -> App webhook -> stand-in -> Gate (application, template, pipeline, trigger) ->
webhook stage -> deployManifest of the manifest at the merge commit to both accounts with real
kubectl -> Rollouts Healthy in both targets -> notifications back to the stand-in -> PR
comment. docs/reference-scenario.md walks through it.

Set MOCKYARD_M8_KEEP=1 to attach to (and keep) a running environment while iterating.
The helpers here are shared with test_live_reference_single.py (imported as a module).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from live_support import REPO, leftovers, parallel, undeclared_by_cluster

from mockyard.cluster import Environment
from mockyard.testing import Yard, YardSession
from mockyard.testing.backend import ClusterBackend, Endpoints
from mockyard.testing.cluster import YardCluster

pytestmark = [pytest.mark.live, pytest.mark.timeout(3600)]

REFERENCE = REPO / "examples" / "reference"
SEED_MANIFEST = REFERENCE / "config/ghes/repos/acme/release-app/manifests/rollout.yaml"
REPO_NAME = "acme/release-app"
APP_ID = 301
APPLICATION = "release-app"
PIPELINE = "deploy-release-app"
ROLLOUT = "release-app"
NUMBERS_DIR = REPO / ".mockyard" / "m8-numbers"
KEEP = os.environ.get("MOCKYARD_M8_KEEP") == "1"


# -- measurements ---------------------------------------------------------------------------------
class VmSampler:
    """Free disk and used memory of the Podman VM every few seconds (background thread)."""

    def __init__(self, interval: float = 5.0) -> None:
        self.interval = interval
        self.samples: list[tuple[float, int, int]] = []  # (time, free MiB, used MiB)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="vm-sampler")

    def sample(self) -> tuple[int, int] | None:
        out = subprocess.run(
            ["podman", "machine", "ssh", "df -m / | tail -1; free -m | grep Mem:"],
            capture_output=True, text=True, timeout=30,
        ).stdout.split("\n")
        try:
            free = int(out[0].split()[3])
            used = int(out[1].split()[2])
        except (IndexError, ValueError):
            return None
        self.samples.append((time.time(), free, used))
        return free, used

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.sample()
            except Exception:  # noqa: BLE001 - measurement is best effort
                pass

    def start(self) -> VmSampler:
        self.sample()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def summary(self) -> dict[str, Any]:
        if not self.samples:
            return {}
        return {
            "free_disk_mib_min": min(s[1] for s in self.samples),
            "free_disk_mib_first": self.samples[0][1],
            "used_memory_mib_max": max(s[2] for s in self.samples),
            "used_memory_mib_first": self.samples[0][2],
            "samples": len(self.samples),
        }


@dataclass
class Numbers:
    env: str
    data: dict[str, Any] = field(default_factory=dict)

    def put(self, key: str, value: Any) -> None:
        self.data[key] = value
        print(f"\n[m8 {self.env}] {key}: {value}")

    def write(self) -> Path:
        NUMBERS_DIR.mkdir(parents=True, exist_ok=True)
        path = NUMBERS_DIR / f"{self.env}.json"
        path.write_text(json.dumps(self.data, indent=2, default=str) + "\n")
        return path


# -- environment fixtures -------------------------------------------------------------------------
@dataclass
class Stack:
    backend: ClusterBackend
    ep: Endpoints
    env: Environment
    session: YardSession
    numbers: Numbers
    sampler: VmSampler
    seed_sha: str = ""


def start_stack(topology: Path, env_name: str) -> Iterator[Stack]:
    numbers = Numbers(env_name)
    sampler = VmSampler().start()
    first = sampler.samples[0] if sampler.samples else (0.0, None, None)
    numbers.put("vm_before", {"free_disk_mib": first[1], "used_memory_mib": first[2]})
    if not KEEP:
        Environment.load(topology, workspace=REPO, name=env_name).down(purge=True)
    backend = ClusterBackend(topology, workspace=REPO, env_name=env_name, keep=KEEP,
                             timeout=180)
    t0 = time.monotonic()
    try:
        ep = backend.start()
        numbers.put("bring_up_seconds", round(time.monotonic() - t0, 1))
        session = YardSession(ep)
        stack = Stack(backend, ep, backend.env, session, numbers, sampler)
        stack.seed_sha = session.ghes.branch_sha(*REPO_NAME.split("/"), "main") or ""
        yield stack
        session.close()
    finally:
        backend.stop()
        sampler.stop()
        numbers.put("vm", sampler.summary())
        print(f"\nnumbers: {numbers.write()}")


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    yield from start_stack(REFERENCE / "mockyard.yaml", os.environ.get("MOCKYARD_M8_ENV",
                                                                         "m8-ref"))


def new_yard(stack: Stack, name: str) -> Yard:
    y = Yard(stack.session, f"tests/live/test_live_reference.py::{name}")
    y.begin()
    return y


# -- the scenario ---------------------------------------------------------------------------------
def manifest(revision: str) -> str:
    text = SEED_MANIFEST.read_text()
    assert 'revision: "1"' in text
    return text.replace('revision: "1"', f'revision: "{revision}"')


@dataclass
class Merged:
    pr: int
    sha: str
    started: float


def merge_pr(y: Yard, files: dict[str, str], *, branch: str, title: str) -> Merged:
    gh = y.github
    gh.create_branch(REPO_NAME, branch)
    gh.commit(REPO_NAME, files, branch=branch, message=title)
    pr = gh.open_pr(REPO_NAME, head=branch, title=title)
    started = time.monotonic()
    merged = gh.merge_pr(REPO_NAME, pr["number"])
    assert merged["merged"] is True
    return Merged(pr["number"], merged["sha"], started)


def release_of(y: Yard, sha: str) -> dict[str, Any] | None:
    for r in y.app.json("GET", "/releases")["releases"]:
        if r["sha"] == sha:
            return dict(y.app.json("GET", f"/releases/{r['id']}"))
    return None


def wait_release(y: Yard, sha: str, *, final: Sequence[str] = ("rolled_out", "failed"),
                 timeout: float = 300) -> dict[str, Any]:
    try:
        return dict(y.wait_until(lambda: release_of(y, sha),
                                 lambda r: r is not None and r["state"] in final,
                                 description=f"the stand-in release of {sha[:12]} to finish",
                                 timeout=timeout, interval=1.0))
    except Exception as exc:  # say whether the webhook got there (a timeout with value None)
        sent: list[Any]
        got: list[Any]
        try:  # the emulator's attempts for the App (one each, no retry), newest last
            sent = [{k: d.get(k) for k in ("id", "guid", "event", "action", "status",
                                           "status_code", "error", "duration", "delivered_at",
                                           "url")}
                    for d in y.github.deliveries(app_id=APP_ID)][-6:]
        except Exception as probe:  # noqa: BLE001 - the original failure matters more
            sent = [f"unavailable: {probe}"]
        try:  # what the stand-in received (GUID -> record)
            got = list(y.app.json("GET", "/github/deliveries")["deliveries"])[-6:]
        except Exception as probe:  # noqa: BLE001
            got = [f"unavailable: {probe}"]
        raise AssertionError(f"{exc}\nGHES deliveries: {sent}\nstand-in deliveries: {got}"
                             ) from exc


def wait_webhook_path(y: Yard, timeout: float = 60) -> dict[str, Any]:
    """Until a GHES ping to the App reaches the stand-in (200), after the stand-in was
    redeployed. ``yard.app`` reaches the new pod through a port-forward straight to it; GHES
    posts to the Service, which kube-proxy programs a moment later (on a loaded VM, seconds).
    Until then every delivery fails at once with no retry (as on real GHES), so a merge
    webhook sent in that window is lost."""
    def ping() -> dict[str, Any] | None:
        guid = y.github.ping(APP_ID)
        y.github.drain_webhooks(15)
        return next((d for d in y.github.deliveries(event="ping", app_id=APP_ID)
                     if d["guid"] == guid), None)

    return dict(y.wait_until(ping, lambda d: d is not None and d["status_code"] == 200,
                             description="a GHES ping reaching the stand-in through its Service",
                             timeout=timeout, interval=1.0))


@dataclass(frozen=True)
class Target:
    """One account: the cluster it deploys to and the namespace (single-cluster: per account)."""

    account: str
    cluster: str
    namespace: str
    notify_as: str
    """The cluster name the stand-in records notifications under."""


THREE = (Target("target-a", "target-a", "release-app", "target-a"),
         Target("target-b", "target-b", "release-app", "target-b"))


RECORDINGS = REPO / "fixtures" / "spinnaker" / "1.25.4"


def recorded_namespace_missing(recorded_ns: str, ns: str) -> dict[str, Any]:
    """deployB's Clouddriver exception in failures/deploy-namespace-missing, for namespace
    `ns` (the recording ran kubectl v1.18.10 in Clouddriver; the emulator runs v1.31)."""
    data = json.loads((RECORDINGS / "failures/deploy-namespace-missing/run-final.json")
                      .read_text())
    data = data.get("body", data)
    stage = next(s for s in data["stages"] if s["refId"] == "deployB")
    text = json.dumps(stage["context"]["kato.tasks"][0]["exception"])
    return dict(json.loads(text.replace(recorded_ns, ns)))


def assert_spinnaker_metadata(obj: dict[str, Any], target: Target) -> None:
    """What real Spinnaker 1.25.4 adds on deploy (docs/poc-findings/golden.md)."""
    meta = obj["metadata"]
    assert meta["labels"]["app.kubernetes.io/managed-by"] == "spinnaker"
    assert meta["labels"]["app.kubernetes.io/name"] == "release-app"
    ann = meta["annotations"]
    kind = obj["kind"]
    expected_type = ("kubernetes/Rollout.argoproj.io" if kind == "Rollout" else
                     "kubernetes/VirtualService.networking.istio.io" if kind == "VirtualService"
                     else f"kubernetes/{kind[0].lower()}{kind[1:]}")
    assert ann["artifact.spinnaker.io/type"] == expected_type, ann
    assert ann["artifact.spinnaker.io/location"] == target.namespace
    assert ann["artifact.spinnaker.io/name"] == meta["name"]
    assert ann["moniker.spinnaker.io/application"] == APPLICATION
    assert ann["moniker.spinnaker.io/cluster"].endswith(f" {meta['name']}")
    assert "kubectl.kubernetes.io/last-applied-configuration" in ann


def assert_release_chain(y: Yard, env: Environment, m: Merged, release: dict[str, Any],
                         targets: Sequence[Target], *, revision: str) -> dict[str, Any]:
    """Everything from the webhook to the PR comment, for a successful release."""
    gh, spin = y.github, y.spinnaker
    timing: dict[str, Any] = {"release_seconds": round(time.monotonic() - m.started, 1)}
    assert release["state"] == "rolled_out", release.get("reason")
    assert release["pr"] == m.pr and release["repo"] == REPO_NAME
    # 1. the pull_request webhook delivery reached the stand-in (202: a release started)
    delivery = gh.wait_for_delivery(event="pull_request", action="closed", app_id=APP_ID)
    assert delivery["status_code"] == 202 and delivery["guid"] == release["delivery"]
    # 2. the stand-in created the application, template and pipeline through Gate, triggered it
    kinds = [e["kind"] for e in release["timeline"]]
    for kind in ("github.webhook", "ghes.read", "gate.application", "gate.saved",
                 "gate.triggered", "spinnaker.webhook_stage", "spinnaker.echo"):
        assert kind in kinds, (kind, kinds)
    assert spin.gate.get(f"/applications/{APPLICATION}").status_code == 200
    assert spin.gate.get("/v2/pipelineTemplates/standin-release").status_code == 200
    config = spin.gate.get(f"/applications/{APPLICATION}/pipelineConfigs/{PIPELINE}").json()
    assert config["template"]["reference"] == "spinnaker://standin-release"
    assert config["variables"]["manifestRef"] == m.sha
    # 3. the execution: SUCCEEDED, every stage SUCCEEDED, triggered with this release
    ex = spin.wait_for_execution(APPLICATION, pipeline=PIPELINE, timeout=120,
                                 expected_status="SUCCEEDED")
    assert ex.id == release["execution"]["id"]
    assert ex.data["trigger"]["parameters"]["releaseId"] == release["id"]
    assert {s["refId"]: s["status"] for s in ex.stages()} == {
        "webhook": "SUCCEEDED", "gate<1": "SUCCEEDED", "gate<2": "SUCCEEDED",
        "gate": "SUCCEEDED", "deployA": "SUCCEEDED", "deployB": "SUCCEEDED"}
    timing["execution_seconds"] = round((ex.data["endTime"] - ex.data["startTime"]) / 1000, 1)
    # 4. the webhook stage called the stand-in with the merge commit
    assert release["webhook_stage"]["called"] == 1
    assert release["webhook_stage"]["body"]["manifestRef"] == m.sha
    assert ex.stage("webhook")["context"]["webhook"]["statusCode"] == "OK"
    # 5. deployManifest fetched the manifest from GHES at the exact merge commit
    for stage, t in zip(("deployA", "deployB"), targets, strict=True):
        ctx = ex.stage(stage)["context"]
        art = ctx["manifestArtifact"]
        assert art["reference"] == (f"http://ghes.acme.test/{REPO_NAME}/raw/{m.sha}/"
                                    "manifests/rollout.yaml")
        assert art["version"] == m.sha and ctx["account"] == t.account
        live = {o["kind"]: o for o in ctx["outputs.manifests"]}
        assert set(live) == {"Rollout", "Service", "VirtualService"}
        assert live["Rollout"]["metadata"]["namespace"] == t.namespace
    # ... and GHES served it at that commit, once per account (the emulator's journal)
    fetched = y.events.list(kind="ghes.raw.request", where={"repo": REPO_NAME})
    assert [e.data["path"] for e in fetched if e.data["path"].startswith(m.sha)] == [
        f"{m.sha}/manifests/rollout.yaml"] * len(targets), [e.data for e in fetched]
    assert all(e.data["status"] == 200 for e in fetched)
    ledger = spin.applied()
    for t in targets:
        mine = sorted((r["kind"], r["name"]) for r in ledger
                      if r["account"] == t.account and r["execution"] == ex.id)
        assert mine == [("Rollout", ROLLOUT), ("Service", "release-app-canary"),
                        ("Service", "release-app-stable"), ("VirtualService", ROLLOUT)], mine
        assert {r["namespace"] for r in ledger if r["account"] == t.account} == {t.namespace}
    # 6. Echo events reached the stand-in (every delivery 200)
    deliveries = ex.events()
    types = {d["type"] for d in deliveries}
    assert {"orca:pipeline:starting", "orca:pipeline:complete", "orca:stage:complete"} <= types
    assert all(d["delivered"] and 200 <= d["status"] < 300 for d in deliveries), [
        (d["type"], d["status"]) for d in deliveries if d["status"] >= 300]
    # 7. in every target: the Rollout with Spinnaker's metadata, Healthy, VirtualService 100/0
    def check(t: Target) -> dict[str, Any]:
        c = y.cluster(t.cluster)
        state = c.wait_rollout(ROLLOUT, namespace=t.namespace, timeout=180)
        ro = c.get("rollouts.argoproj.io", ROLLOUT, namespace=t.namespace)
        assert ro is not None
        assert_spinnaker_metadata(ro, t)
        pod_ann = ro["spec"]["template"]["metadata"]["annotations"]
        assert pod_ann["release-app.example/revision"] == revision
        assert pod_ann["artifact.spinnaker.io/location"] == t.namespace
        for kind, name in (("virtualservices.networking.istio.io", ROLLOUT),
                           ("service", "release-app-stable")):
            obj = c.get(kind, name, namespace=t.namespace)
            assert obj is not None
            assert_spinnaker_metadata(obj, t)
        assert state.weights == {f"{ROLLOUT}/primary": {"stable": 100, "canary": 0}}
        assert state.canary is None and state.stable is not None
        return {"stable_hash": state.stable_hash}

    hashes = dict(zip([t.account for t in targets], parallel(check, targets), strict=True))
    # 8. Rollouts notifications from every target reached the stand-in, cluster identified
    for t in targets:
        cs = release["clusters"][t.notify_as]
        assert cs["status"] == "healthy" and cs["account"] == t.account, cs
        assert cs["notified_completed"], cs
        assert {n["namespace"] for n in cs["notifications"]} == {t.namespace}
    unmatched = y.app.json("GET", "/unmatched")["unmatched"]
    assert not [u for u in unmatched if u["kind"] == "rollouts.notification"], unmatched
    # 9. the PR carries the stand-in's comment: through the API and in the PR's state file
    accounts = ", ".join(t.account for t in targets)
    comments = gh.api("GET", f"/repos/{REPO_NAME}/issues/{m.pr}/comments")
    assert [c["body"] for c in comments] == [f"Deployed {m.sha} to {accounts}"]
    assert comments[0]["user"]["login"].startswith("release-bot")
    owner, name = REPO_NAME.split("/")
    pull = y.state.read("ghes", "repos", owner, name, "pulls", m.pr)
    assert pull["merged"] is True and pull["merge_commit_sha"] == m.sha
    assert [c["body"] for c in pull["comments"]] == [f"Deployed {m.sha} to {accounts}"]
    actions = [e.get("action") or e.get("event") for e in pull["timeline"]]
    assert "merged" in str(pull["timeline"]) and actions[-1] in ("commented", "comment_created",
                                                                 "created"), pull["timeline"]
    # 10. every image a pod asked for is declared
    undeclared = undeclared_by_cluster(env)
    assert all(not v for v in undeclared.values()), undeclared
    timing["stable_hashes"] = hashes
    return timing


def assert_baseline(y: Yard, stack: Stack, targets: Sequence[Target], previous_epoch: int
                    ) -> None:
    """After a reset: no Rollout in any target (deleted through the ledger), GHES at its seed,
    no releases at the stand-in, a clean state tree, the previous epoch under history/."""
    for t in targets:
        assert y.cluster(t.cluster).get("rollouts.argoproj.io", ROLLOUT,
                                        namespace=t.namespace) is None
    assert y.spinnaker.applied() == []
    assert y.github.branch_sha(REPO_NAME, "main") == stack.seed_sha
    assert y.github.api("GET", f"/repos/{REPO_NAME}/pulls?state=all") == []
    assert y.app.json("GET", "/releases")["releases"] == []
    health = y.app.json("GET", "/healthz")
    assert health["ok"] and health["releases"] == 0, health
    y.state.sync()
    state = y.state.path
    for rel in ("spinnaker/executions", "spinnaker/applied", "spinnaker/echo",
                f"ghes/repos/{REPO_NAME}/pulls", "ghes/deliveries"):
        files = list((state / rel).rglob("*.yaml")) if (state / rel).exists() else []
        assert files == [], (rel, files[:5])
    assert (state / "spinnaker" / "accounts.yaml").is_file()  # baseline entity
    if previous_epoch:
        hist = state / "history" / f"epoch-{previous_epoch}"
        assert hist.is_dir(), sorted(p.name for p in (state / "history").iterdir())


def first_release(y: Yard, stack: Stack, targets: Sequence[Target], tag: str
                  ) -> tuple[Merged, dict[str, Any], dict[str, Any]]:
    m = merge_pr(y, {"README.md": f"# release-app\n\nrelease {tag}\n"},
                 branch=f"first-{tag}", title=f"First release {tag}")
    release = wait_release(y, m.sha)
    timing = assert_release_chain(y, stack.env, m, release, targets, revision="1")
    return m, release, timing


# -- tests ----------------------------------------------------------------------------------------
def test_environment_healthy_with_spinnaker_accounts(stack: Stack) -> None:
    ep, env = stack.ep, stack.env
    assert {"ghes", "spinnaker"} <= set(ep.components)
    assert ep.info["app"]["url"].startswith("http://127.0.0.1:")
    st = env.status()
    assert st.healthy, st.problems()
    wiring = {c.name: (c.level, c.detail) for c in st.wiring}
    assert wiring["emulator spinnaker"][0] == "ok"
    for account in ("target-a", "target-b"):
        level, detail = wiring[f"spinnaker account {account}"]
        assert level == "ok" and f"-> {account} (https://my-{env.name}-{account}" in detail
    accounts = yaml.safe_load((env.layout.share_config / "spinnaker/accounts.yaml").read_text())
    assert [a["context"] for a in accounts["accounts"]] == ["target-a", "target-b"]
    health = stack.session.app.json("GET", "/healthz")  # type: ignore[union-attr]
    assert health["ok"] and health["kube_contexts"] == {"target-a": "ok", "target-b": "ok"}
    stack.numbers.put("vm_after_up", stack.sampler.sample())


def test_first_release_three_times_with_reset(stack: Stack) -> None:
    runs = []
    previous = 0
    for i in (1, 2, 3):
        t0 = time.monotonic()
        y = new_yard(stack, f"first-release-{i}")
        reset_s = round(time.monotonic() - t0, 1)
        assert_baseline(y, stack, THREE, previous)
        m, release, timing = first_release(y, stack, THREE, f"run{i}")
        runs.append({"run": i, "reset_seconds": reset_s, **timing, "sha": m.sha[:12]})
        previous = y.epoch
    stack.numbers.put("first_release_runs", runs)
    y = new_yard(stack, "after-first-release")
    assert_baseline(y, stack, THREE, previous)


def test_second_release_shows_a_canary_in_both_targets(stack: Stack) -> None:
    y = new_yard(stack, "second-release")
    first_release(y, stack, THREE, "base")
    spin = y.spinnaker
    before = {e.id for e in spin.executions(APPLICATION, pipeline=PIPELINE)}
    seen: dict[str, dict[str, Any]] = {}

    def watch(t: Target) -> dict[str, Any]:
        probe = y.cluster(t.cluster).rollout(ROLLOUT, namespace=t.namespace)
        canary_seen: dict[str, Any] | None = None
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                s = probe.state()
            except Exception:  # noqa: BLE001 - mid-update reads
                time.sleep(0.3)
                continue
            w = s.weights.get(f"{ROLLOUT}/primary", {})
            if canary_seen is None and s.canary is not None and w.get("canary", 0) > 0:
                canary_seen = {"weights": w, "canary_rs": s.canary.name, "phase": s.phase}
            if (canary_seen and s.phase == "Healthy" and s.canary is None
                    and w == {"stable": 100, "canary": 0}):
                return {"canary": canary_seen, "final_stable": s.stable_hash}
            time.sleep(0.3)
        raise AssertionError(f"{t.cluster}: canary seen {canary_seen}, last {s}")

    results: dict[str, Any] = {}
    threads = [threading.Thread(target=lambda t=t: results.__setitem__(t.cluster, watch(t)))
               for t in THREE]
    for th in threads:
        th.start()
    m = merge_pr(y, {"manifests/rollout.yaml": manifest("2")}, branch="rev-2",
                 title="Roll out revision 2")
    for th in threads:
        th.join(300)
    assert set(results) == {"target-a", "target-b"}, results
    release = wait_release(y, m.sha)
    timing = assert_release_chain(y, stack.env, m, release, THREE, revision="2")
    ex = spin.wait_for_execution(APPLICATION, pipeline=PIPELINE, excluding=before)
    assert ex.id == release["execution"]["id"]
    for t in THREE:
        r = results[t.cluster]
        assert r["canary"]["weights"] == {"stable": 50, "canary": 50}, r
        assert r["final_stable"] == timing["stable_hashes"][t.account]["stable_hash"]
        cs = release["clusters"][t.notify_as]
        assert cs["steps_completed"], cs  # the canary steps were notified
    seen.update(results)
    stack.numbers.put("second_release", {**timing, "canary": seen})


def test_webhook_stage_failure_deploys_nothing(stack: Stack) -> None:
    y = new_yard(stack, "webhook-stage-failure")
    assert y.app.json("POST", "/admin/config", json={"webhook_stage_fail": True,
                                                     "webhook_stage_status": 400})
    m = merge_pr(y, {"README.md": "fail\n"}, branch="fail-webhook", title="Will fail")
    release = wait_release(y, m.sha, timeout=120)
    elapsed = round(time.monotonic() - m.started, 1)
    assert release["state"] == "failed", release
    ex = y.spinnaker.wait_for_execution(APPLICATION, pipeline=PIPELINE, timeout=60,
                                        expected_status="TERMINAL")
    statuses = {s["refId"]: s["status"] for s in ex.stages()}
    assert statuses["webhook"] == "TERMINAL" and statuses["deployA"] == "NOT_STARTED" \
        and statuses["deployB"] == "NOT_STARTED", statuses
    webhook = ex.stage("webhook")["context"]
    assert webhook["webhook"]["statusCodeValue"] == 400, webhook
    assert release["webhook_stage"]["called"] == 1
    assert "TERMINAL" in release["reason"] or "webhook" in release["reason"], release["reason"]
    assert y.spinnaker.applied() == []
    for t in THREE:
        c = y.cluster(t.cluster)
        assert c.get("rollouts.argoproj.io", ROLLOUT, namespace=t.namespace) is None
    comments = y.github.api("GET", f"/repos/{REPO_NAME}/issues/{m.pr}/comments")
    assert comments and comments[0]["body"].startswith(f"Release {release['id']} of {m.sha}")
    assert elapsed < 60, elapsed  # a 4xx fails at once (no 5-minute retry)
    stack.numbers.put("webhook_failure", {"seconds": elapsed, "reason": release["reason"]})


def test_partial_failure_one_target_missing_namespace(stack: Stack) -> None:
    """target-b lacks the fixed namespace: deployB fails like the recording
    (failures/deploy-namespace-missing), target-a gets the new version."""
    y = new_yard(stack, "partial-failure")
    b = y.cluster("target-b")
    ns = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "release-app"}}
    b.delete(ns, wait=True)
    try:
        m = merge_pr(y, {"README.md": "partial\n"}, branch="partial", title="Partial")
        release = wait_release(y, m.sha, timeout=180)
        assert release["state"] == "failed", release
        ex = y.spinnaker.wait_for_execution(APPLICATION, pipeline=PIPELINE, timeout=120,
                                            expected_status="TERMINAL")
        ex.wait(timeout=30)
        stages = {s["refId"]: s for s in ex.stages()}
        assert stages["webhook"]["status"] == "SUCCEEDED"
        assert stages["deployB"]["status"] == "TERMINAL"
        # Recorded: the failing branch ends the execution while the sibling still runs; the
        # sibling then becomes CANCELED (or it had already SUCCEEDED).
        assert stages["deployA"]["status"] in ("SUCCEEDED", "CANCELED"), stages["deployA"]
        exc = stages["deployB"]["context"]["kato.tasks"][0]["exception"]
        assert exc == recorded_namespace_missing("golden-ref-b", "release-app"), exc
        # The ledger says exactly where the new version is: all of it in target-a (deployA's
        # Clouddriver operation completes although the stage is CANCELED, as recorded),
        # nothing in target-b.
        ledger = y.wait_until(
            y.spinnaker.applied, lambda rs: len([r for r in rs if r["account"] == "target-a"])
            == 4, timeout=60, description="deployA's operation to finish applying")
        by_account = {a: sorted((r["kind"], r["name"]) for r in ledger if r["account"] == a)
                      for a in ("target-a", "target-b")}
        assert by_account["target-b"] == []
        assert by_account["target-a"] == [("Rollout", ROLLOUT), ("Service", "release-app-canary"),
                                          ("Service", "release-app-stable"),
                                          ("VirtualService", ROLLOUT)]
        assert {r["execution"] for r in ledger} == {ex.id}
        a = y.cluster("target-a")
        state_a = a.wait_rollout(ROLLOUT, namespace="release-app", timeout=180)
        assert state_a.weights == {f"{ROLLOUT}/primary": {"stable": 100, "canary": 0}}
        assert b.get("namespace", "release-app") is None
        assert "deployB" in release["reason"] or "TERMINAL" in release["reason"], release
        stack.numbers.put("partial_failure", {
            "stages": {k: v["status"] for k, v in stages.items()},
            "deployB_error": exc["message"],
            "release_reason": release["reason"],
            "release_clusters": {k: v["status"] for k, v in release["clusters"].items()},
            "ledger": by_account, "target_a_phase": state_a.phase})
    finally:
        b.apply(ns)
        b.kubectl("wait", "--for=jsonpath={.status.phase}=Active", "namespace/release-app",
                  "--timeout=60s")


def test_unexpected_kube_context_name_fails_clearly(stack: Stack) -> None:
    """A context name the app does not expect (here: the stand-in configured for `prod-b`)
    gives its clear error, at /healthz and on the release."""
    y = new_yard(stack, "context-name")
    hub: YardCluster = y.cluster("hub")
    targets = "[{account: target-a, context: target-a}, {account: target-b, context: prod-b}]"
    hub.kubectl("set", "env", "deployment/release-api", "-n", "app",
                f"STANDIN_KUBE__TARGETS={targets}")
    try:
        hub.kubectl("rollout", "status", "deployment/release-api", "-n", "app", "--timeout=120s",
                    timeout=150)
        expected = ("kube context 'prod-b' not found in kubeconfig /etc/standin/kube/config "
                    "(contexts: target-a, target-b)")
        health = y.wait_until(lambda: y.app.json("GET", "/healthz"),
                              lambda h: not h["ok"], timeout=60, interval=1.0,
                              description="the stand-in reporting the context problem")
        assert health["kube_contexts"]["prod-b"].endswith(expected), health
        wait_webhook_path(y)
        m = merge_pr(y, {"README.md": "ctx\n"}, branch="ctx", title="Context")
        release = wait_release(y, m.sha, timeout=180)
        assert release["state"] == "failed" and expected in release["reason"], release
        stack.numbers.put("context_error", release["reason"])
    finally:
        hub.kubectl("set", "env", "deployment/release-api", "-n", "app",
                    "STANDIN_KUBE__TARGETS-")
        hub.kubectl("rollout", "status", "deployment/release-api", "-n", "app", "--timeout=120s",
                    timeout=150)
        y.app.wait_healthy(timeout=60)
        y.wait_until(lambda: y.app.json("GET", "/healthz"), lambda h: h["ok"], timeout=60,
                     interval=1.0, description="the stand-in healthy again")
        wait_webhook_path(y)  # the next test's merge must not race the Service either
    y.reset()


def test_no_undeclared_image_and_teardown(stack: Stack) -> None:
    env = stack.env
    assert undeclared_by_cluster(env) == {k: [] for k in env.clusters}
    st = env.status()
    assert st.healthy, st.problems()
    if KEEP:
        return
    t0 = time.monotonic()
    stack.backend.stop()
    stack.numbers.put("down_seconds", round(time.monotonic() - t0, 1))
    containers, network = leftovers(f"my-{env.name}-", f"mockyard-{env.name}")
    assert containers == [] and not network
