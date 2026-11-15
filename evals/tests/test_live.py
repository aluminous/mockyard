"""The live tier's harness logic, without a cluster: the broker's policy (what the agent's
`mockyard` and `podman` may do), snapshots and their diff, what a sweep may remove, teardown
on errors, and a broker round trip with a stand-in executable."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from harness import live
from harness.broker import (
    REFUSED,
    Broker,
    BrokerConfig,
    Policy,
    Refused,
    call,
    client_script,
    normalize_image_name,
)
from harness.cases import load_case
from harness.workspace import ToolEnv, create_workspace, remove_workspace

PREFIX = "ev12ab34"


@pytest.fixture
def policy(tmp_path: Path) -> Policy:
    work, tmp = tmp_path / "work", tmp_path / "tmp"
    (work / "app").mkdir(parents=True)
    tmp.mkdir()
    return Policy(work=work, tmp=tmp, env_names={f"{PREFIX}-shop"},
                  protected_tags={"localhost/deployer:dev", "docker.io/library/alpine:3"},
                  run_id=PREFIX)


# ---- podman ---------------------------------------------------------------------------------

ALLOWED = [
    ["ps", "-a"], ["images"], ["image", "exists", "x"], ["image", "inspect", "x"],
    ["inspect", "c"], ["logs", "--tail", "20", "c"], ["version"], ["info"], ["--version"],
]
DENIED = [
    ["rm", "-f", "c"], ["rmi", "x"], ["image", "rm", "x"], ["image", "prune", "-a"],
    ["system", "prune", "-af"], ["volume", "rm", "v"], ["volume", "prune"], ["machine", "stop"],
    ["kill", "c"], ["stop", "c"], ["network", "rm", "n"], ["run", "alpine"], ["exec", "c", "sh"],
    ["push", "x"], ["pull", "x"], ["save", "x"], ["load"], ["container", "prune"],
    ["logs", "-f", "c"], ["--remote", "ps"], ["pod", "rm", "p"], ["untag", "x"],
]


@pytest.mark.parametrize("argv", ALLOWED, ids=lambda a: " ".join(a))
def test_podman_read_commands_are_allowed(policy: Policy, argv: list[str]) -> None:
    out, timeout = policy.podman(argv, policy.work)
    assert out == argv and timeout <= 60


@pytest.mark.parametrize("argv", DENIED, ids=lambda a: " ".join(a))
def test_podman_changing_commands_are_refused(policy: Policy, argv: list[str]) -> None:
    with pytest.raises(Refused):
        policy.podman(argv, policy.work)


def test_podman_build_is_forced_offline_labelled_and_kept_in_the_workspace(
        policy: Policy) -> None:
    out, _ = policy.podman(["build", "--pull=always", "-t", "localhost/ev12ab34-app:dev",
                            "app"], policy.work)
    assert out[:6] == ["build", "--pull=never", "--network=none", "--layers=false", "--label",
                       f"mockyard-eval-run={PREFIX}"]
    assert "--pull=always" not in out and out[-1] == "app"
    for bad in (["build", "-t", "x", "/Users"], ["build", "-t", "x", "../.."],
                ["build", "-v", "/:/host", "-t", "x", "app"],
                ["build", "--network=host", "-t", "x", "app"],
                ["build", "-f", "/etc/Dockerfile", "-t", "x", "app"]):
        with pytest.raises(Refused):
            policy.podman(bad, policy.work)


def test_build_and_tag_never_move_an_existing_tag(policy: Policy) -> None:
    with pytest.raises(Refused, match="already names an image"):
        policy.podman(["build", "-t", "deployer:dev", "app"], policy.work)
    with pytest.raises(Refused, match="already names an image"):
        policy.podman(["tag", "abc", "docker.io/library/alpine:3"], policy.work)
    out, _ = policy.podman(["tag", "abc", "localhost/ev12ab34-app:v2"], policy.work)
    assert out[0] == "tag"


def test_normalize_image_name() -> None:
    assert normalize_image_name("app") == "localhost/app:latest"
    assert normalize_image_name("deployer:dev") == "localhost/deployer:dev"
    assert normalize_image_name("registry.corp.example/a/b:1") == "registry.corp.example/a/b:1"
    assert normalize_image_name("localhost:5000/a") == "localhost:5000/a:latest"


# ---- mockyard -------------------------------------------------------------------------------

def topology(policy: Policy, name: str, extra: str = "") -> Path:
    p = policy.work / "app" / "mockyard.yaml"
    p.write_text(f"schema: 1\nname: {name}\nclusters:\n  main: {{roles: [hub, target]}}\n{extra}")
    return p


def test_mockyard_runs_only_the_runs_environment(policy: Policy) -> None:
    cwd = policy.work / "app"
    topology(policy, f"{PREFIX}-shop")
    assert policy.mockyard(["up"], cwd) == ["up"]
    assert policy.mockyard(["reload", "quote", "-n", "shop"], cwd)
    topology(policy, "other-env")
    with pytest.raises(Refused, match="may only run the environment"):
        policy.mockyard(["up"], cwd)


def test_mockyard_paths_and_commands_outside_the_workspace_are_refused(
        policy: Policy, tmp_path: Path) -> None:
    cwd = policy.work / "app"
    outside = tmp_path / "secret"
    outside.mkdir()
    topology(policy, f"{PREFIX}-shop", f"mounts:\n  mocks: {outside}\n")
    with pytest.raises(Refused, match="outside the workspace"):
        policy.mockyard(["up"], cwd)
    topology(policy, f"{PREFIX}-shop", "emulators:\n  config: ../../secret\n")
    with pytest.raises(Refused, match="outside the workspace"):
        policy.mockyard(["wire"], cwd)
    for argv in (["-f", "/etc/mockyard.yaml", "up"], ["up", "--cache", "/tmp/c"],
                 ["--workspace", str(tmp_path), "status"], ["dev", "app"], ["fetch"],
                 ["kubectl", "main", "--", "apply", "-f", str(outside)],
                 ["kubectl", "main", "--", "--kubeconfig=/x", "get", "ns"]):
        with pytest.raises(Refused):
            policy.mockyard(argv, cwd)
    with pytest.raises(Refused):
        policy.check_cwd(str(tmp_path))


def test_client_forwards_environment_commands_only(tmp_path: Path) -> None:
    script = client_script("mockyard", python=sys.executable, port=1, token="t",
                           local_mockyard="/bin/echo")
    path = tmp_path / "mockyard"
    path.write_text(script)
    path.chmod(0o755)
    local = subprocess.run([str(path), "docs", "topics"], capture_output=True, text=True)
    assert local.stdout.strip() == "docs topics"  # ran the local executable
    forwarded = subprocess.run([str(path), "-f", "x.yaml", "status"], capture_output=True,
                               text=True)
    assert forwarded.returncode == 125 and "broker is not reachable" in forwarded.stderr


def test_broker_round_trip_and_refusal(policy: Policy, tmp_path: Path) -> None:
    fake = tmp_path / "fake-mockyard"
    fake.write_text("#!/bin/sh\necho \"ran: $*\"\necho err >&2\nexit 3\n")
    fake.chmod(0o755)
    log = tmp_path / "broker.jsonl"
    b = Broker(BrokerConfig(policy=policy, mockyard=fake, env={"PATH": "/usr/bin:/bin"},
                            log=log))
    port = b.start()
    try:
        out: list[tuple[bytes, bytes]] = []
        code = call(port, b.token, "mockyard", ["status"], str(policy.work),
                    lambda k, p: out.append((k, p)))
        assert code == 3
        assert b"".join(p for k, p in out if k == b"o") == b"ran: status\n"
        assert b"err" in b"".join(p for k, p in out if k == b"e")
        assert call(port, b.token, "podman", ["rmi", "x"], str(policy.work)) == REFUSED
        assert call(port, "wrong-token", "podman", ["ps"], str(policy.work)) == REFUSED
    finally:
        b.stop()
    recs = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(r["tool"], r["allowed"]) for r in recs] == [("mockyard", True), ("podman", False)]
    assert live.broker_signals(log)["refused_calls"] == 1


# ---- snapshots, ownership, sweep ------------------------------------------------------------

def state(**kw) -> live.RuntimeState:
    return live.RuntimeState(**kw)


def test_diff_reports_missing_and_moved_and_new() -> None:
    before = state(images={"aaa": ["localhost/deployer:dev"], "bbb": []},
                   volumes={"other-project-cache": {}}, containers={"c1": "keep"},
                   networks=["podman"])
    after = state(images={"ccc": ["localhost/deployer:dev"], "ddd": ["localhost/new:1"]},
                  volumes={"anon": {f"my-{PREFIX}-main-control-plane": "true"}},
                  containers={}, networks=["podman", f"mockyard-{PREFIX}-shop"])
    d = live.diff(before, after)
    assert d.damaged
    assert d.missing_images == ["aaa", "bbb"]
    assert d.moved_tags == {"localhost/deployer:dev": ("aaa", "ccc")}
    assert d.missing_volumes == ["other-project-cache"] and d.missing_containers
    assert d.new_tags == {"localhost/new:1": "ddd"}
    assert not live.diff(before, before).damaged
    assert any(line.startswith("MOVED tag localhost/deployer:dev") for line in d.lines())


def test_ownership_is_by_prefix_only() -> None:
    st = state(containers={"1": f"my-{PREFIX}-main-control-plane", "2": "other-builder",
                           "3": "my-ev99ff00-x-control-plane"},
               networks=[f"mockyard-{PREFIX}-shop", "mockyard-demo", "kind"],
               volumes={"v1": {f"my-{PREFIX}-main-control-plane": "true"},
                        "other-project-cache": {}, "v2": {"my-demo-hub-control-plane": "1"}},
               image_labels={"i1": {"mockyard-eval-run": PREFIX},
                             "i2": {"mockyard-eval-run": "ev99ff00"}})
    mine = live.owned(st, PREFIX)
    assert mine == {"containers": ["1"], "networks": [f"mockyard-{PREFIX}-shop"],
                    "volumes": ["v1"], "images": ["i1"]}
    assert live.owned(st, "bad") == {"containers": [], "networks": [], "volumes": [],
                                     "images": []}
    assert "container my-ev99ff00-x-control-plane" in live.foreign_environments(st)
    assert "network mockyard-demo" in live.foreign_environments(st)


class FakePodman:
    """A runtime held in memory, answering the commands `live` issues."""

    def __init__(self, st: live.RuntimeState) -> None:
        self.st = st
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], **kw) -> subprocess.CompletedProcess:
        args = cmd[1:]
        self.calls.append(args)
        out, code = "", 0
        st = self.st
        if args[:2] == ["images", "-a"] and "--filter" in args:
            out = "\n".join(f"{i}\t{labels.get('mockyard-eval-run', '')}"
                            for i, labels in st.image_labels.items() if i in st.images)
        elif args[:2] == ["images", "-a"]:
            out = "\n".join(f"{i}\t{t}" for i, ts in st.images.items()
                            for t in (ts or ["<none>:<none>"]))
        elif args[:2] == ["volume", "ls"]:
            out = json.dumps([{"Name": n, "Labels": lb} for n, lb in st.volumes.items()])
        elif args[:1] == ["ps"]:
            out = "\n".join(f"{c}\t{n}" for c, n in st.containers.items())
        elif args[:2] == ["network", "ls"]:
            out = "\n".join(st.networks)
        elif args[:1] == ["rm"]:
            st.containers.pop(args[-1], None)
        elif args[:2] == ["network", "rm"]:
            st.networks.remove(args[-1])
        elif args[:2] == ["volume", "rm"]:
            st.volumes.pop(args[-1], None)
        elif args[:1] == ["rmi"]:
            st.images.pop(args[-1], None)
        elif args[:1] == ["untag"]:
            st.images[args[1]].remove(args[2])
        elif args[:1] == ["tag"]:
            for ts in st.images.values():
                if args[2] in ts:
                    ts.remove(args[2])
            st.images[args[1]].append(args[2])
        else:
            code = 1
        return subprocess.CompletedProcess(cmd, code, out, "")


def shared_machine() -> live.RuntimeState:
    return state(images={"aaa": ["localhost/deployer:dev"], "bbb": ["docker.io/library/x:1"]},
                 volumes={"other-project-cache": {}}, containers={}, networks=["podman"])


def test_sweep_removes_only_what_carries_the_prefix() -> None:
    before = shared_machine()
    fake = FakePodman(state(
        images={**{k: list(v) for k, v in before.images.items()},
                "new1": [f"localhost/{PREFIX}-app:dev"], "new2": [],
                "other": ["localhost/someone-else:1"]},
        image_labels={"new1": {"mockyard-eval-run": PREFIX},
                      "new2": {"mockyard-eval-run": PREFIX}},
        volumes={"other-project-cache": {}, "anon": {f"my-{PREFIX}-main-control-plane": "t"}},
        containers={"c1": f"my-{PREFIX}-main-control-plane", "c2": "someone-elses"},
        networks=["podman", f"mockyard-{PREFIX}-shop"]))
    fake.st.images["bbb"].append(f"localhost/{PREFIX}-alias:1")  # a tag the run added
    podman = live.Podman("podman", runner=fake)
    removed = live.sweep(podman, PREFIX, before, log=lambda s: None)
    st = fake.st
    assert set(st.images) == {"aaa", "bbb", "other"} and st.images["bbb"] == [
        "docker.io/library/x:1"]
    assert st.containers == {"c2": "someone-elses"} and st.volumes == {
        "other-project-cache": {}} and st.networks == ["podman"]
    assert not any("prune" in c for c in fake.calls)
    assert any(r.startswith("tag ") for r in removed)
    with pytest.raises(ValueError):
        live.sweep(podman, "my-", before, log=lambda s: None)


def test_restore_puts_a_moved_tag_back() -> None:
    before = shared_machine()
    fake = FakePodman(state(images={"aaa": [], "bbb": ["docker.io/library/x:1"],
                                    "zzz": ["localhost/deployer:dev"]},
                            volumes={"other-project-cache": {}}, networks=["podman"]))
    podman = live.Podman("podman", runner=fake)
    after = live.capture(podman)
    d = live.diff(before, after)
    assert d.moved_tags == {"localhost/deployer:dev": ("aaa", "zzz")}
    assert live.restore_tags(podman, d, after) == ["restored localhost/deployer:dev -> aaa"]
    assert fake.st.images["aaa"] == ["localhost/deployer:dev"]


def test_a_hanging_podman_is_a_safety_stop() -> None:
    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(live.LiveSafetyError, match="frozen"):
        live.capture(live.Podman("podman", runner=hang))


# ---- lifecycle ------------------------------------------------------------------------------

def live_case(tmp_path: Path) -> object:
    case = tmp_path / "suite" / "demo"
    (case / "graders").mkdir(parents=True)
    (case / "graders" / "01.md").write_text("x")
    (case / "grade.py").write_text("print('{}')\n")
    (case / "setup.py").write_text("")
    (case / "prompt.md").write_text("---\ntags: [live]\n---\nfix it\n")
    (case / "case.yaml").write_text(
        "name: demo\nharness:\n  live: {topology: app/mockyard.yaml, env: demo, "
        "probe_seconds: 0}\n")
    return load_case(case)


def tool_env(tmp_path: Path) -> ToolEnv:
    venv = tmp_path / "venv"
    if not (venv / "bin" / "python").exists():
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(sys.executable)
    return ToolEnv(venv=venv, shims=tmp_path / "shims", digest="x")


def test_a_live_case_must_be_tagged_live(tmp_path: Path) -> None:
    case = live_case(tmp_path)
    assert case.is_live and case.network == "localhost" and case.live.env == "demo"
    (case.path / "prompt.md").write_text("---\ntags: [hard]\n---\nfix it\n")
    with pytest.raises(ValueError, match="tagged `live`"):
        load_case(case.path)


@pytest.mark.parametrize("fail_in", ["setup", "body"])
def test_teardown_runs_on_errors(tmp_path: Path, fail_in: str) -> None:
    case = live_case(tmp_path)
    fake = FakePodman(shared_machine())
    podman = live.Podman("podman", runner=fake)

    def setup_runner(cmd, **kw):
        fake.st.containers["n1"] = f"my-{PREFIX}-demo-control-plane"
        fake.st.networks.append(f"mockyard-{PREFIX}-demo")
        return subprocess.CompletedProcess(cmd, 1 if fail_in == "setup" else 0)

    ws = create_workspace("test-live")
    try:
        with pytest.raises((RuntimeError, KeyboardInterrupt)):
            with live.live_run(case, ws, tool_env(tmp_path), tmp_path / "out", podman=podman,
                               prefix=PREFIX, setup_runner=setup_runner, log=lambda s: None):
                raise KeyboardInterrupt  # Ctrl-C during the agent
        assert fake.st.containers == {} and fake.st.networks == ["podman"]
        report = json.loads((tmp_path / "out" / "teardown.json").read_text())
        assert any("container" in r for r in report["swept"])
    finally:
        remove_workspace(ws)


def test_teardown_stops_the_pass_when_something_is_gone(tmp_path: Path) -> None:
    case = live_case(tmp_path)
    fake = FakePodman(shared_machine())
    podman = live.Podman("podman", runner=fake)

    def setup_runner(cmd, **kw):
        fake.st.volumes.pop("other-project-cache")  # as if something had removed it
        return subprocess.CompletedProcess(cmd, 0)

    ws = create_workspace("test-live")
    try:
        with pytest.raises(live.LiveSafetyError, match="MISSING volume other-project-cache"):
            with live.live_run(case, ws, tool_env(tmp_path), tmp_path / "out", podman=podman,
                               prefix=PREFIX, setup_runner=setup_runner, log=lambda s: None):
                pass
    finally:
        remove_workspace(ws)


def test_a_live_run_refuses_to_start_beside_another_environment(tmp_path: Path) -> None:
    case = live_case(tmp_path)
    busy = shared_machine()
    busy.containers["x"] = "my-demo-hub-control-plane"
    podman = live.Podman("podman", runner=FakePodman(busy))
    ws = create_workspace("test-live")
    try:
        with pytest.raises(live.LivePreflightError, match="my-demo-hub-control-plane"):
            with live.live_run(case, ws, tool_env(tmp_path), tmp_path / "out", podman=podman,
                               prefix=PREFIX, log=lambda s: None):
                pass
        pre = live.preflight([case], tool_env(tmp_path), podman, check_cache=lambda c: [])
        assert not pre.ok and "my-demo-hub-control-plane" in pre.lines[0]
    finally:
        remove_workspace(ws)


# ---- the runner with a live case (fake lifecycle) -------------------------------------------

def test_runner_grades_before_teardown_and_stops_on_safety(tmp_path: Path, monkeypatch) -> None:
    from contextlib import contextmanager

    from fakes import FakeDriver, make_case
    from harness import runner as runner_mod
    from harness.budget import Budget
    from harness.runner import Runner, plan_runs

    folder = make_case(tmp_path)
    (folder / "prompt.md").write_text(
        "---\ntags: [live]\nmax_turns: 5\ntimeout_seconds: 60\nallowed_tools: [Read, Write]\n"
        "---\n\nWrite 42 into app/answer.txt.\n")
    meta = (folder / "case.yaml").read_text()
    (folder / "case.yaml").write_text(
        meta + "harness:\n  live: {topology: app/mockyard.yaml, env: demo}\n")
    case = load_case(folder)
    events: list[str] = []

    class FakeLive:
        prefix, env_name = PREFIX, f"{PREFIX}-demo"
        info = None

        def __init__(self, rdir: Path) -> None:
            self.broker_log = rdir / "broker.jsonl"

        def path_value(self) -> str:
            return "/live-shims:/usr/bin:/bin"

        def grader_env(self) -> dict:
            events.append("grader-env")
            import os
            return dict(os.environ)

        def agent_starting(self) -> None:
            events.append("agent")

        def agent_finished(self) -> None:
            events.append("agent-done")

    safety = {"raise": False}

    @contextmanager
    def fake_live_run(case, ws, tool_env, rdir, **kw):
        assert kw["prefix"] == prefix_seen[0]
        events.append("up")
        try:
            yield FakeLive(rdir)
        finally:
            events.append("down")
            if safety["raise"]:
                raise live.LiveSafetyError("MISSING volume other-project-cache")

    prefix_seen: list[str] = []
    monkeypatch.setattr(runner_mod, "new_prefix", lambda: prefix_seen.append(PREFIX) or PREFIX)
    monkeypatch.setattr(runner_mod, "live_run", fake_live_run)
    driver = FakeDriver()
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    r = Runner(driver=driver, iteration_dir=tmp_path / "out" / "iteration-1", skill_dir=skill,
               budget=Budget(None), path_value="/usr/bin:/bin", grader_python=sys.executable,
               tool_env=object(), log=lambda s: None)
    (record,) = r.execute(plan_runs([case], ["haiku"], ["without_skill"], 1), concurrency=4)
    assert record.passed and record.live["prefix"] == PREFIX
    assert events == ["up", "grader-env", "agent", "agent-done", "down"]  # graded, then down
    assert driver.requests[0].path_value.startswith("/live-shims")
    assert driver.requests[0].network == "localhost"
    safety["raise"] = True
    with pytest.raises(live.LiveSafetyError):
        r.execute(plan_runs([case], ["haiku"], ["with_skill"], 1))
    for req in driver.requests:  # the workspaces are gone, also after the safety stop
        assert not req.workdir.parent.exists()


def test_work_signals_count_kubectl_verbs_also_through_mockyard(tmp_path: Path) -> None:
    from harness import livelib

    transcript = tmp_path / "t.jsonl"
    cmds = ["mockyard kubectl hub -- -n billing describe pod x", "kubectl -n app logs deploy/a",
            "mockyard -f m.yaml up && mockyard status", "grep describe notes.txt",
            "mockyard kubectl hub -- logs x | tail"]
    transcript.write_text("\n".join(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": c}}]}}) for c in cmds))

    class G:
        transcript = None
        signals: dict = {}

        def signal(self, k, v):
            self.signals[k] = v

    g = G()
    g.transcript = transcript
    livelib.work_signals(g, None)
    assert g.signals["kubectl_describe"] == 1 and g.signals["kubectl_logs"] == 2
    assert g.signals["mockyard_up_runs"] == 1 and g.signals["mockyard_status_runs"] == 1
