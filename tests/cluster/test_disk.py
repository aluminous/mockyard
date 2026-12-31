"""Free disk space in `status` and `doctor` (cluster/disk.py), with faked readings."""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import FakeRunner
from test_environment import ps, single

from mockyard.cli.output import print_status
from mockyard.cluster import disk
from mockyard.cluster.doctor import run_doctor
from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.status import DISK_HINT, Check, EnvironmentStatus, status_hint

GIB = disk.GIB


def df(free_kb: int, mount: str = "/var", total_kb: int = 100 * 1024**2) -> str:
    return ("Filesystem     1024-blocks      Used Available Capacity Mounted on\n"
            f"/dev/vda4 {total_kb} {total_kb - free_kb} {free_kb} 50% {mount}\n"
            f"/dev/vda4 {total_kb} {total_kb - free_kb} {free_kb} 50% {mount}\n")


def fake_usage(monkeypatch: pytest.MonkeyPatch, free: dict[str, int]) -> None:
    """Host readings by a substring of the path (device = position); others have 50 GiB."""
    def usage(path: Path) -> tuple[int, disk.Space]:
        for i, (key, n) in enumerate(free.items()):
            if key in str(path):
                return i + 1, disk.Space(str(path), n, 200 * GIB)
        return 0, disk.Space(str(path), 50 * GIB, 200 * GIB)

    monkeypatch.setattr(disk, "usage", usage)


def test_parse_df_and_sizes() -> None:
    [a, b] = disk.parse_df(df(1536 * 1024))
    assert a == b == disk.Space("/var", 1536 * 1024**2, 100 * GIB)
    assert disk.parse_df("") == [] and disk.parse_df("df: /x: No such file\n") == []
    assert disk.human(1536 * 1024**2) == "1.5 GiB" and disk.human(300 * 1024**2) == "300 MiB"


def test_host_low_warns_then_fails_and_names_the_folder(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folders = [("the environment folder", tmp_path / ".mockyard" / "x"),
               ("the fetch cache", tmp_path / "cache")]
    fake_usage(monkeypatch, {})
    [ok] = disk.host_checks(folders)  # one filesystem: one check naming both
    assert ok.level == "ok" and "the environment folder" in ok.detail and "cache" in ok.detail
    assert ok.detail.startswith("50.0 GiB free of 200.0 GiB on the host filesystem of")
    fake_usage(monkeypatch, {"cache": int(1.5 * GIB), ".mockyard": 300 * disk.MIB})
    cache, env = disk.host_checks(list(reversed(folders)))
    assert cache.level == "warn" and "1.5 GiB free" in cache.detail
    assert "below 2.0 GiB" in cache.detail and "the fetch cache" in cache.detail
    assert env.level == "fail" and "300 MiB free" in env.detail
    assert "at or below 512 MiB" in env.detail and "cannot write kubeconfigs" in env.detail

    def broken(path: Path) -> tuple[int, disk.Space]:
        raise OSError("stale file handle")

    monkeypatch.setattr(disk, "usage", broken)
    assert {(c.level, "cannot read" in c.detail) for c in disk.host_checks(folders)} == {
        ("warn", True)}


def test_usage_reads_a_folder_that_does_not_exist_yet(tmp_path: Path) -> None:
    dev, space = disk.usage(tmp_path / "not" / "yet")
    assert dev == tmp_path.stat().st_dev and 0 < space.free <= space.total


def test_node_low_fails_where_jenkins_stops() -> None:
    runner = FakeRunner()
    engine = ContainerEngine("podman", runner)
    runner.on("exec", "node-1", "df", stdout=df(900 * 1024))
    with_jenkins = disk.node_check(engine, "node-1", jenkins=True)
    assert with_jenkins.name == "disk" and with_jenkins.level == "fail"
    assert "900 MiB free of 100.0 GiB on the node's /var" in with_jenkins.detail
    assert "Jenkins marks its nodes offline at 1 GiB free" in with_jenkins.detail
    assert "`podman image prune`" in with_jenkins.detail
    plain = disk.node_check(engine, "node-1", jenkins=False)  # nothing stops at 1 GiB there
    assert plain.level == "warn" and "image pulls, pod writes and etcd fail" in plain.detail
    runner.on("exec", "node-1", "df", stdout=df(400 * 1024))
    assert disk.node_check(engine, "node-1", jenkins=False).level == "fail"
    runner.on("exec", "node-1", "df", stdout=df(1536 * 1024))
    assert disk.node_check(engine, "node-1", jenkins=True).level == "warn"
    runner.on("exec", "node-1", "df", stdout=df(30 * 1024**2))
    fine = disk.node_check(engine, "node-1", jenkins=True)
    assert fine.level == "ok" and fine.detail == (
        "30.0 GiB free of 100.0 GiB on the node's /var (images, pod storage, Jenkins home)")
    pressed = disk.node_check(engine, "node-1", jenkins=False, pressure=True)
    assert pressed.level == "fail" and "DiskPressure (30.0 GiB free" in pressed.detail


def test_node_unreachable_says_so_and_does_not_fail() -> None:
    runner = FakeRunner()
    engine = ContainerEngine("podman", runner)
    runner.on("exec", "node-1", "df", rc=125, stderr="Error: cannot connect to Podman")
    c = disk.node_check(engine, "node-1", jenkins=True)
    assert c.level == "warn" and c.ok and "cannot read the free space of node node-1" in c.detail
    runner.on("exec", "node-1", "df", stdout="")  # an image without df
    assert disk.node_check(engine, "node-1", jenkins=True).level == "warn"
    assert disk.node_check(engine, "node-1", jenkins=True, pressure=True).level == "fail"


def test_doctor_runtime_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mockyard.cluster.engine.sys.platform", "darwin")
    runner = FakeRunner()
    engine = ContainerEngine("podman", runner)

    def check(free_kb: int, running: bool = False, jenkins: bool = True) -> Check:
        runner.on("machine", "ssh", stdout=df(free_kb, "/var/lib/containers"))
        return disk.runtime_check(engine, 3, already_running=running, jenkins=jenkins)

    roomy = check(40 * 1024**2)
    assert roomy.name == "disk (runtime)" and roomy.level == "ok"
    assert "/var/lib/containers where the containers run; 3 cluster(s) take about 3.8 GiB" \
        in roomy.detail
    tight = check(4 * 1024**2)  # enough now, not after `up`
    assert tight.level == "warn" and "leaves less than 2.0 GiB" in tight.detail
    assert check(4 * 1024**2, running=True).level == "ok"  # the environment is already in it
    assert check(1536 * 1024, running=True).level == "warn"
    full = check(800 * 1024)
    assert full.level == "fail" and "Jenkins marks its nodes offline" in full.detail
    assert check(800 * 1024, jenkins=False).level == "warn"
    runner.on("machine", "ssh", rc=125, stderr="Error: vm is not running")
    gone = disk.runtime_check(engine, 3, already_running=False, jenkins=True)
    assert gone.level == "warn" and "cannot read the free space" in gone.detail
    docker = disk.runtime_check(ContainerEngine("docker", runner), 3, already_running=False,
                                jenkins=True)  # Docker Desktop: no way into its VM
    assert docker.level == "warn" and docker.ok


def test_status_reports_host_and_node_disk(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner()
    env = single(tmp_path, runner)
    runner.on("ps", stdout=ps(("my-solo-main", "running", env.network)))
    env.hub.kubeconfig.parent.mkdir(parents=True)
    env.hub.kubeconfig.write_text("apiVersion: v1\n")
    runner.on("exec", "my-solo-main-control-plane", "df", stdout=df(200 * 1024))
    fake_usage(monkeypatch, {".mockyard": 100 * disk.MIB})
    st = env.status()
    (c,) = st.clusters
    [node] = [k for k in c.checks if k.name == "disk"]  # read although the API does not answer
    assert node.level == "fail" and "200 MiB free" in node.detail
    assert [k.level for k in st.host] == ["fail", "ok"] and st.hint == DISK_HINT
    problems = st.to_dict()["problems"]
    assert any(p.startswith("main: disk: 200 MiB free") for p in problems)
    assert any(p.startswith("disk (host): 100 MiB free") for p in problems)
    print_status(st)
    out = capsys.readouterr().out
    assert "FAIL  disk (host): 100 MiB free" in out and "ok    disk (host): 50.0 GiB" in out
    assert len(runner.commands("exec", "df")) == 1  # one exec per node, nothing more
    fast = env.status(probes=False)  # `up` and the test backend: no disk reading
    assert fast.host == [] and not any(k.name == "disk" for k in fast.clusters[0].checks)
    assert len(runner.commands("exec", "df")) == 1


def test_run_doctor_lists_host_and_runtime_disk(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mockyard.cluster.engine.sys.platform", "linux")
    runner = FakeRunner()
    runner.on("podman", "version", stdout={"Client": {"Version": "5"}, "Server": {"Version": "5"}})
    runner.on("sh", "-c", stdout=df(700 * 1024, "/var/lib/containers"))
    fake_usage(monkeypatch, {".mockyard": int(1.5 * GIB)})
    checks = [c for c in run_doctor(None, workspace=tmp_path, runner=runner, offline=True,
                                    network=False) if c.name.startswith("disk")]
    [low] = [c for c in checks if c.name == "disk (host)" and ".mockyard" in c.detail]
    assert low.level == "warn" and "1.5 GiB free" in low.detail
    [runtime] = [c for c in checks if c.name == "disk (runtime)"]
    assert runtime.level == "warn"  # no Jenkins: 700 MiB is not yet a fail
    assert "700 MiB free" in runtime.detail


def test_disk_hint_wins_over_recreate() -> None:
    st = EnvironmentStatus("x", True, "n", True)
    st.wiring = [Check("jenkins disk", "fail", "offline"), Check("tcp:a:80", "fail", "x")]
    assert status_hint(st) == DISK_HINT
    st.wiring = [Check("jenkins disk", "warn", "low"), Check("registry", "fail", "x")]
    assert status_hint(st) != DISK_HINT  # a warning does not take the hint
