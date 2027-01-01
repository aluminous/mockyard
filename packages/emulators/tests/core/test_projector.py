from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

import pytest
import yaml

from mockyard_emulators.core.journal import Event, Journal
from mockyard_emulators.core.projector import (
    HAVE_LIBYAML,
    ProjectionError,
    Projector,
    TreeWriter,
    project,
    read_watermark,
)

from .conftest import fake_clock, populate, tree


async def aiter_events(events: Iterable[Event]) -> AsyncIterator[Event]:
    for e in events:
        yield e


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def test_entity_yaml_format(tmp_path: Path, journal: Journal) -> None:
    journal.append(
        "ghes",
        "ghes.pr",
        entity="ghes/repos/acme/app/pulls/1",
        state={"title": "Fix", "z_first": 1, "a_second": 2, "body": "one\ntwo\n", "empty": {}},
    )
    project(tmp_path, journal.read())
    text = (tmp_path / "ghes/repos/acme/app/pulls/1.yaml").read_text()
    assert text == (
        "title: Fix\n"
        "z_first: 1\n"
        "a_second: 2\n"
        "body: |\n"
        "  one\n"
        "  two\n"
        "empty: {}\n"
        "meta:\n"
        "  seq: 1\n"
        "  epoch: 1\n"
        "  updated: '2026-01-01T00:00:00.000Z'\n"
    )
    assert HAVE_LIBYAML  # this machine has the C dumper; output above is what it produces


def test_events_jsonl_and_watermark(tmp_path: Path, journal: Journal) -> None:
    for i in range(3):
        journal.append("ghes", "ghes.t", {"i": i})
    assert project(tmp_path, journal.read()) == 3
    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == [e.to_dict() for e in journal.read()]
    assert read_watermark(tmp_path) == 3
    assert (tmp_path / ".watermark").read_text() == "3\n"


def test_replay_is_idempotent_and_resumes(tmp_path: Path, journal: Journal) -> None:
    populate(journal)
    events = journal.read()
    project(tmp_path / "once", events)
    project(tmp_path / "twice", events[:5])
    project(tmp_path / "twice", events)  # overlaps the first 5: they are skipped
    assert tree(tmp_path / "once") == tree(tmp_path / "twice")


def test_recovery_drops_event_lines_past_watermark(tmp_path: Path, journal: Journal) -> None:
    for i in range(4):
        journal.append("ghes", "ghes.t", {"i": i})
    events = journal.read()
    project(tmp_path, events[:2])
    # simulate a crash after events.jsonl was appended but before the watermark moved
    with open(tmp_path / "events.jsonl", "a") as fh:
        fh.write(events[2].to_json() + "\n" + events[3].to_json()[:10])
    writer = TreeWriter(tmp_path)
    assert writer.watermark == 2
    writer.apply(events)
    seqs = [json.loads(x)["seq"] for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert seqs == [1, 2, 3, 4]


def test_refuses_foreign_non_empty_directory(tmp_path: Path) -> None:
    (tmp_path / "precious.txt").write_text("hi")
    with pytest.raises(ProjectionError):
        TreeWriter(tmp_path)


def test_delete_removes_file_and_prunes_empty_dirs(tmp_path: Path, journal: Journal) -> None:
    journal.append("ghes", "ghes.a", entity="ghes/repos/acme/app/pulls/1", state={"n": 1})
    journal.append("ghes", "ghes.b", entity="ghes/repos/acme/other", state={"n": 2})
    project(tmp_path, journal.read())
    assert (tmp_path / "ghes/repos/acme/app/pulls/1.yaml").exists()
    journal.append("ghes", "ghes.c", entity="ghes/repos/acme/app/pulls/1", deleted=True)
    project(tmp_path, journal.read())
    assert not (tmp_path / "ghes/repos/acme/app").exists()  # pulls/ and app/ pruned
    assert (tmp_path / "ghes/repos/acme/other.yaml").exists()  # siblings untouched
    journal.append("ghes", "ghes.d", entity="ghes/repos/acme/other", deleted=True)
    journal.append("ghes", "ghes.e", entity="ghes/never/existed", deleted=True)
    project(tmp_path, journal.read())
    assert not (tmp_path / "ghes").exists()
    assert (tmp_path / "events.jsonl").exists()


def test_body_offloading(tmp_path: Path, journal: Journal) -> None:
    big = "y" * (64 * 1024 + 1)
    small = "z" * (64 * 1024)
    journal.append("ghes", "ghes.a", {"payload": big}, entity="ghes/a", state={"log": big})
    journal.append("ghes", "ghes.b", entity="ghes/b", state={"logs": [big], "small": small})
    project(tmp_path, journal.read())
    digest = hashlib.sha256(big.encode()).hexdigest()
    ref = {"body_ref": f"bodies/{digest}", "bytes": len(big)}
    assert (tmp_path / "bodies" / digest).read_text() == big
    assert len(list((tmp_path / "bodies").iterdir())) == 1  # stored once
    assert load(tmp_path / "ghes/a.yaml")["log"] == ref
    b = load(tmp_path / "ghes/b.yaml")
    assert b["logs"] == [ref] and b["small"] == small
    first = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[0])
    assert first["data"]["payload"] == ref and first["state"]["log"] == ref


def test_epoch_rotation_and_history_retention(tmp_path: Path, journal: Journal) -> None:
    for epoch in range(1, 9):
        journal.append("ghes", "ghes.t", entity=f"ghes/e{epoch}", state={"epoch": epoch})
        journal.bump_epoch()
    project(tmp_path, journal.read(), history_keep=3)
    history = sorted(p.name for p in (tmp_path / "history").iterdir())
    assert history == ["epoch-6", "epoch-7", "epoch-8"]
    assert load(tmp_path / "history/epoch-7/ghes/e7.yaml")["epoch"] == 7
    assert not (tmp_path / "ghes").exists()  # epoch 9 started clean
    current = (tmp_path / "events.jsonl").read_text().splitlines()
    assert [json.loads(x)["kind"] for x in current] == ["control.epoch.bumped"]
    old = (tmp_path / "history/epoch-8/events.jsonl").read_text().splitlines()
    assert [json.loads(x)["epoch"] for x in old] == [8, 8]


def test_rotation_is_batching_independent(tmp_path: Path, journal: Journal) -> None:
    populate(journal)
    events = journal.read()
    project(tmp_path / "all", events)
    writer = TreeWriter(tmp_path / "one-by-one")
    for e in events:
        writer.apply([e])
    assert tree(tmp_path / "all") == tree(tmp_path / "one-by-one")


# ------------------------------------------------------------------------------ async layer


def test_debounce_coalesces_updates(tmp_path: Path, journal: Journal) -> None:
    async def scenario() -> Projector:
        projector = Projector(tmp_path, debounce=0.05)
        for i in range(50):
            ev = journal.append("ghes", "ghes.t", entity="ghes/hot", state={"i": i})
            projector.submit(ev)
        assert projector.watermark == 0  # nothing written yet: write-behind
        assert await projector.wait_projected(50, timeout=5)
        await projector.aclose()
        return projector

    projector = asyncio.run(scenario())
    assert projector.flushes == 1
    assert load(tmp_path / "ghes/hot.yaml")["i"] == 49
    assert read_watermark(tmp_path) == 50
    assert len((tmp_path / "events.jsonl").read_text().splitlines()) == 50


def test_run_from_async_iterator_and_wait(tmp_path: Path, journal: Journal) -> None:
    populate(journal)

    async def scenario() -> None:
        projector = Projector(tmp_path / "async", debounce=0.01)
        await projector.run(aiter_events(journal.read()))
        assert projector.watermark == journal.last_seq
        assert not await projector.wait_projected(journal.last_seq + 1, timeout=0.02)
        await projector.aclose()

    asyncio.run(scenario())
    project(tmp_path / "direct", journal.read())
    assert tree(tmp_path / "async") == tree(tmp_path / "direct")


def test_projector_follows_live_journal(tmp_path: Path, journal: Journal) -> None:
    async def scenario() -> None:
        projector = Projector(tmp_path, debounce=0.01)
        task = asyncio.create_task(projector.run(journal.follow(0)))
        ev = None
        for i in range(5):
            ev = journal.append("ghes", "ghes.t", entity=f"ghes/x{i}", state={"i": i})
            await asyncio.sleep(0.005)
        assert ev is not None and await projector.wait_projected(ev.seq, timeout=5)
        task.cancel()
        await projector.aclose()

    asyncio.run(scenario())
    assert sorted(p.name for p in (tmp_path / "ghes").iterdir()) == [f"x{i}.yaml" for i in range(5)]


def test_reader_never_sees_partial_entity_file(tmp_path: Path) -> None:
    journal = Journal(clock=fake_clock())
    target = tmp_path / "ghes/repos/acme/app.yaml"
    writer = TreeWriter(tmp_path)
    stop = threading.Event()
    problems: list[str] = []
    reads = 0

    def reader() -> None:
        nonlocal reads
        while not stop.is_set():
            try:
                text = target.read_text()
            except FileNotFoundError:
                continue
            reads += 1
            try:
                doc = yaml.load(text, Loader=yaml.CSafeLoader)
                if not (isinstance(doc, dict) and "meta" in doc and len(doc["blob"]) == 2000):
                    problems.append(text[:80])
            except yaml.YAMLError as exc:
                problems.append(str(exc))

    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(500):
            ev = journal.append(
                "ghes",
                "ghes.t",
                entity="ghes/repos/acme/app",
                state={"i": i, "blob": str(i % 10) * 2000, "lines": "a\nb\n" * (i % 50)},
            )
            writer.apply([ev])
    finally:
        stop.set()
        t.join()
    assert reads > 0 and problems == []


def test_throughput_1000_entities(tmp_path: Path, journal: Journal) -> None:
    for i in range(1000):
        journal.append(
            "ghes",
            "ghes.pull_request.opened",
            {"number": i},
            entity=f"ghes/repos/acme/app{i % 20}/pulls/{i}",
            state={"number": i, "title": f"PR {i}", "labels": ["a", "b"], "body": "x\ny\n"},
        )

    async def scenario() -> float:
        projector = Projector(tmp_path, debounce=0.0)
        started = time.perf_counter()
        await projector.run(aiter_events(journal.read()))
        elapsed = time.perf_counter() - started
        await projector.aclose()
        return elapsed

    elapsed = asyncio.run(scenario())
    print(f"\nprojected 1000 distinct entities in {elapsed * 1000:.0f} ms")
    assert len(list((tmp_path / "ghes").rglob("*.yaml"))) == 1000
    assert read_watermark(tmp_path) == 1000


# ----------------------------------------------------------------------- failure and retry


def _without_tmp(files: dict[str, bytes]) -> dict[str, bytes]:
    return {k: v for k, v in files.items() if not k.rsplit("/", 1)[-1].endswith(".tmp")}


def test_retry_after_a_failed_write_anywhere(tmp_path: Path, journal: Journal,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """One file move (entity write, watermark, or a rotation step) fails; the retry in the
    same writer gives exactly the tree of a run without failure: no duplicated events.jsonl
    lines, nothing lost from history/."""
    import mockyard_emulators.core.projector as projector_module

    populate(journal)
    events = journal.read()
    real = projector_module.os.replace
    calls = {"n": 0, "fail": -1}

    def flaky(src: object, dst: object) -> None:
        calls["n"] += 1
        if calls["n"] == calls["fail"]:
            raise OSError(28, "No space left on device (injected)")
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(projector_module.os, "replace", flaky)
    clean = TreeWriter(tmp_path / "clean")
    calls["n"] = 0
    clean.apply(events)
    expected = tree(tmp_path / "clean")
    total = calls["n"]
    assert total > 10
    for i in range(1, total + 1):
        root = tmp_path / f"fail-{i}"
        writer = TreeWriter(root)
        calls.update(n=0, fail=i)
        with pytest.raises(OSError, match="injected"):
            writer.apply(events)
        calls.update(n=0, fail=-1)
        assert writer.apply(events) == events[-1].seq
        assert _without_tmp(tree(root)) == expected, f"failure at move {i}"
        assert read_watermark(root) == events[-1].seq


def test_projector_retry_does_not_duplicate_lines(tmp_path: Path, journal: Journal,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    import mockyard_emulators.core.projector as projector_module

    real = projector_module.atomic_write
    failed: list[Path] = []

    def flaky(path: Path, content: bytes, *, fsync: bool = False) -> None:
        if path.name == "b.yaml" and not failed:
            failed.append(path)
            raise OSError(5, "Input/output error (injected)")
        real(path, content, fsync=fsync)

    monkeypatch.setattr(projector_module, "atomic_write", flaky)

    async def scenario() -> None:
        projector = Projector(tmp_path, debounce=0.01)
        for name in ("a", "b", "c"):
            projector.submit(journal.append("ghes", "ghes.t", entity=f"ghes/{name}",
                                            state={"name": name}))
        with pytest.raises(ProjectionError, match="injected"):
            await projector.flush()
        assert projector.watermark == 0
        await projector.flush()  # the retry
        assert projector.watermark == 3
        await projector.aclose()

    asyncio.run(scenario())
    assert failed
    lines = [json.loads(x)["seq"] for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert lines == [1, 2, 3]
    assert [load(tmp_path / f"ghes/{n}.yaml")["name"] for n in "abc"] == ["a", "b", "c"]
    assert read_watermark(tmp_path) == 3
