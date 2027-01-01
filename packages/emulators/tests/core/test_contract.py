"""The state contract: the same events give the same tree, whichever transport carried them."""

from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from mockyard_emulators.core.app import BackgroundServer, ControlRuntime, build_control_app
from mockyard_emulators.core.client import AdminClient, AsyncAdminClient
from mockyard_emulators.core.projector import Projector, read_watermark
from mockyard_emulators.core.sync import StateSync

from .conftest import fake_clock, populate, tree


def _wait_projected(admin: AdminClient, seq: int) -> None:
    import time

    deadline = time.monotonic() + 5
    while (admin.watermark().projected or 0) < seq:
        assert time.monotonic() < deadline, "direct projection did not catch up"
        time.sleep(0.01)


def test_mount_and_sync_transports_yield_identical_trees(tmp_path: Path) -> None:
    direct = tmp_path / "direct"
    synced = tmp_path / "synced"
    runtime = ControlRuntime.create(
        journal_path=tmp_path / "journal.jsonl", state_dir=direct, debounce=0.02, clock=fake_clock()
    )
    with BackgroundServer(build_control_app(runtime)) as srv:
        base = srv.url + "/__admin"
        admin = AdminClient(base)
        populate(runtime.journal)
        half = runtime.journal.last_seq

        async def sync_now() -> int:
            async with AsyncAdminClient(base) as client:
                projector = Projector(synced, debounce=0.02)
                try:
                    return await StateSync(client, projector).catch_up()
                finally:
                    await projector.aclose()

        assert asyncio.run(sync_now()) == half
        # more events after a first sync: the second sync resumes from the local watermark
        for i in range(30):
            runtime.journal.append(
                "mocks",
                "mocks.request",
                {"i": i},
                entity=f"mocks/standin/hits/{i % 7}",
                state={"i": i},
            )
        runtime.journal.bump_epoch()
        runtime.journal.append("ghes", "ghes.t", entity="config-status/ghes", state={"ok": True})
        last = runtime.journal.last_seq
        assert asyncio.run(sync_now()) == last
        _wait_projected(admin, last)

        # state files match the admin API at the watermark
        assert read_watermark(synced) == last
        for record in admin.entities():
            doc = yaml.safe_load((synced / f"{record.path}.yaml").read_text())
            meta = doc.pop("meta")
            assert doc == record.state and meta["seq"] == record.seq
        admin.close()

    assert tree(direct) == tree(synced)
    assert (direct / "history" / "epoch-1").is_dir() and (direct / "history" / "epoch-2").is_dir()


def test_live_sync_follows_long_poll(tmp_path: Path) -> None:
    runtime = ControlRuntime.create(state_dir=tmp_path / "direct", debounce=0.01)
    with BackgroundServer(build_control_app(runtime)) as srv:

        async def scenario() -> None:
            async with AsyncAdminClient(srv.url + "/__admin") as client:
                projector = Projector(tmp_path / "synced", debounce=0.01)
                task = asyncio.create_task(StateSync(client, projector, wait=5).run())
                await asyncio.sleep(0.05)
                ev = runtime.journal.append("ghes", "ghes.t", entity="ghes/live", state={"a": 1})
                assert await projector.wait_projected(ev.seq, timeout=5)
                task.cancel()
                await projector.aclose()

        asyncio.run(scenario())
    assert (tmp_path / "synced/ghes/live.yaml").exists()


def test_sync_rebuilds_when_remote_journal_restarts(tmp_path: Path) -> None:
    synced = tmp_path / "synced"

    def run_control(n: int, kind: str) -> None:
        runtime = ControlRuntime.create()
        with BackgroundServer(build_control_app(runtime)) as srv:
            for i in range(n):
                runtime.journal.append("ghes", kind, entity=f"ghes/{kind}{i}", state={"i": i})

            async def sync_now() -> int:
                async with AsyncAdminClient(srv.url + "/__admin") as client:
                    projector = Projector(synced, debounce=0.01)
                    try:
                        return await StateSync(client, projector).catch_up()
                    finally:
                        await projector.aclose()

            assert asyncio.run(sync_now()) == n

    run_control(5, "old")
    run_control(2, "new")  # a fresh control: its journal is behind our watermark
    assert sorted(p.name for p in (synced / "ghes").iterdir()) == ["new0.yaml", "new1.yaml"]
