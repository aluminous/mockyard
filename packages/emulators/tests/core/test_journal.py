from __future__ import annotations

import asyncio
import copy
import json
import threading
from pathlib import Path

import pytest

from mockyard_emulators.core.journal import (
    REDACTED,
    Event,
    EventDraft,
    Journal,
    JournalCorrupt,
    Redactor,
    entity_path,
    format_ts,
    quote_segment,
    unquote_segment,
    validate_entity_path,
)
from mockyard_emulators.core.store import StateStore

from .conftest import fake_clock, populate


def test_event_fields_and_ts_format(journal: Journal) -> None:
    ev = journal.append("ghes", "ghes.push", {"ref": "refs/heads/main"}, correlation="c-1")
    assert ev.seq == 1 and ev.epoch == 1 and ev.source == "ghes" and ev.kind == "ghes.push"
    assert ev.ts == "2026-01-01T00:00:00.000Z"
    assert ev.correlation == "c-1" and ev.test is None and ev.entity is None
    assert Event.from_dict(json.loads(ev.to_json())) == ev


def test_format_ts_milliseconds() -> None:
    from datetime import UTC, datetime

    assert format_ts(datetime(2026, 3, 4, 5, 6, 7, 891_999, tzinfo=UTC)) == (
        "2026-03-04T05:06:07.891Z"
    )


def test_seq_monotonic_under_threads_and_tasks() -> None:
    journal = Journal()
    seen: list[int] = []
    lock = threading.Lock()

    def worker(n: int) -> None:
        for i in range(500):
            ev = journal.append("ghes", "ghes.t", {"w": n, "i": i})
            with lock:
                seen.append(ev.seq)

    async def tasks() -> list[int]:
        async def one(n: int) -> list[int]:
            out = []
            for i in range(200):
                out.append(journal.append("mocks", "mocks.t", {"w": n, "i": i}).seq)
                await asyncio.sleep(0)
            return out

        results = await asyncio.gather(*(one(n) for n in range(5)))
        return [s for r in results for s in r]

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    task_seqs = asyncio.run(tasks())
    for t in threads:
        t.join()
    total = 8 * 500 + 5 * 200
    assert sorted(seen + task_seqs) == list(range(1, total + 1))
    assert [e.seq for e in journal.read()] == list(range(1, total + 1))


def test_append_many_is_atomic_and_consecutive(journal: Journal) -> None:
    drafts = [EventDraft("ghes", "ghes.a"), EventDraft("ghes", "ghes.b")]
    assert [e.seq for e in journal.append_many(drafts)] == [1, 2]
    with pytest.raises(TypeError):
        journal.append_many(
            [EventDraft("ghes", "ghes.c"), EventDraft("ghes", "x", {"o": object()})]
        )
    assert journal.last_seq == 2


def test_read_and_limit(journal: Journal) -> None:
    for i in range(10):
        journal.append("ghes", "ghes.t", {"i": i})
    assert [e.seq for e in journal.read(3, 4)] == [4, 5, 6, 7]
    assert journal.read(10) == []


def test_wait_for_wakes_on_append_from_thread(journal: Journal) -> None:
    async def scenario() -> tuple[list[Event], list[Event]]:
        timer = threading.Timer(0.05, lambda: journal.append("ghes", "ghes.late"))
        timer.start()
        got = await journal.wait_for(0, timeout=5)
        empty = await journal.wait_for(journal.last_seq, timeout=0.05)
        return got, empty

    got, empty = asyncio.run(scenario())
    assert [e.kind for e in got] == ["ghes.late"] and empty == []


def test_epoch_and_test_events(journal: Journal) -> None:
    started = journal.set_test("t1")
    ev = journal.append("ghes", "ghes.a")
    bump = journal.bump_epoch()
    after = journal.append("ghes", "ghes.b")
    cleared = journal.set_test(None)
    assert started.kind == "control.test.started" and started.test == "t1"
    assert ev.test == "t1" and ev.epoch == 1
    assert bump.kind == "control.epoch.bumped" and bump.epoch == 2 and bump.data == {"previous": 1}
    assert bump.test == "t1" and after.epoch == 2 and after.test == "t1"
    assert cleared.test is None and cleared.data == {"previous": "t1"}
    assert journal.epoch == 2 and journal.test is None


def test_reopen_recovers_seq_epoch_test(tmp_path: Path) -> None:
    path = tmp_path / "j" / "journal.jsonl"
    j = Journal(path, clock=fake_clock())
    populate(j)
    j.set_test("still-running")
    last, epoch = j.last_seq, j.epoch
    j.close()
    j2 = Journal(path)
    assert (j2.last_seq, j2.epoch, j2.test) == (last, epoch, "still-running")
    assert j2.append("ghes", "ghes.more").seq == last + 1
    j2.close()


def test_reopen_tolerates_truncated_last_line(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    j = Journal(path)
    for i in range(5):
        j.append("ghes", "ghes.t", {"i": i})
    j.close()
    raw = path.read_bytes()
    path.write_bytes(raw[:-20])  # cut into the last line
    j2 = Journal(path)
    assert j2.last_seq == 4
    assert j2.append("ghes", "ghes.t", {"i": "new"}).seq == 5
    j2.close()
    lines = path.read_text().splitlines()
    assert [json.loads(line)["seq"] for line in lines] == [1, 2, 3, 4, 5]


def test_reopen_rejects_corruption_in_the_middle(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    j = Journal(path)
    for _ in range(3):
        j.append("ghes", "ghes.t")
    j.close()
    lines = path.read_text().splitlines(keepends=True)
    lines[1] = "{broken\n"
    path.write_text("".join(lines))
    with pytest.raises(JournalCorrupt):
        Journal(path)


def test_journal_file_is_exclusive(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    j = Journal(path)
    with pytest.raises(RuntimeError, match="already open"):
        Journal(path)
    j.close()


def test_store_rebuild_from_journal_file(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    j = Journal(path, clock=fake_clock())
    populate(j)
    live = StateStore.from_events(j.read())
    j.close()
    rebuilt = StateStore.from_journal_file(path)
    assert rebuilt.list() == live.list() and rebuilt.epoch == 2
    assert [r.path for r in rebuilt.list()] == [
        "clusters/target-a/rollouts/default/app",
        "spinnaker/executions/02HX",
    ]


# ---------------------------------------------------------------------------------- redaction


def test_redaction_nested_case_insensitive_non_mutating() -> None:
    original = {
        "request": {
            "headers": {
                "AUTHORIZATION": "Bearer x",
                "Cookie": "a=b",
                "X-Hub-Signature-256": "sha256=1",
                "Accept": "json",
            },
            "header_list": [["Set-Cookie", "s=1"], ["Content-Type", "text/plain"]],
        },
        "items": [{"Token": "t"}, {"client_secret": "s"}, {"api-password": "p"}],
        "private_key": "-----BEGIN",
        "token": None,
        "keep": "value",
    }
    snapshot = copy.deepcopy(original)
    out = Redactor().redact(original)
    assert original == snapshot  # not mutated
    h = out["request"]["headers"]
    assert h["X-Hub-Signature-256"] == REDACTED
    # what identifies the kind of credential is kept, the credential is not
    assert h["AUTHORIZATION"] == f"Bearer {REDACTED}" and h["Cookie"] == f"a={REDACTED}"
    assert h["Accept"] == "json"
    assert out["request"]["header_list"] == [
        ["Set-Cookie", f"s={REDACTED}"],
        ["Content-Type", "text/plain"],
    ]
    assert out["items"] == [
        {"Token": REDACTED},
        {"client_secret": REDACTED},
        {"api-password": REDACTED},
    ]
    assert out["private_key"] == REDACTED and out["token"] is None and out["keep"] == "value"
    # the copy is independent of the input
    original["request"]["headers"]["Accept"] = "changed"
    assert out["request"]["headers"]["Accept"] == "json"


def test_redaction_exemptions() -> None:
    data = {
        "next_page_token": "p1",
        "Page-Token": "p2",
        "sync_token": "s",
        "api_token": "secret",
        "cursor_token": "c",
    }
    assert Redactor().redact(data) == {
        "next_page_token": "p1",
        "Page-Token": "p2",
        "sync_token": "s",
        "api_token": REDACTED,
        "cursor_token": REDACTED,
    }
    out = Redactor(exempt_keys=["Cursor-Token"]).redact(data)
    assert out["cursor_token"] == "c" and out["api_token"] == REDACTED
    assert Redactor().redact(data, exempt_keys=["cursor_token"])["cursor_token"] == "c"


def test_registered_secrets_are_scrubbed_everywhere(journal: Journal) -> None:
    journal.register_secret("ghp_supersecret")
    ev = journal.append(
        "ghes",
        "ghes.clone",
        {"url": "https://x:ghp_supersecret@ghes/acme/app.git", "list": ["ghp_supersecret"]},
        entity="ghes/repos/acme/app",
        state={"remote": "ghp_supersecret!"},
    )
    assert ev.data == {"url": f"https://x:{REDACTED}@ghes/acme/app.git", "list": [REDACTED]}
    assert ev.state == {"remote": f"{REDACTED}!"}
    with pytest.raises(ValueError):
        journal.register_secret("abc")


def test_journal_does_not_keep_caller_objects(journal: Journal) -> None:
    state = {"labels": ["a"]}
    ev = journal.append("ghes", "ghes.t", entity="ghes/x", state=state)
    state["labels"].append("b")
    assert ev.state == {"labels": ["a"]}


def test_non_json_values_rejected(journal: Journal) -> None:
    for bad in ({"x": {1, 2}}, {"x": float("nan")}, {1: "int key"}):
        with pytest.raises(TypeError):
            journal.append("ghes", "ghes.t", bad)  # type: ignore[arg-type]
    assert journal.last_seq == 0


# ----------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "path",
    [
        "ghes/repos/acme/app/pulls/1",
        "config-status",
        "mocks/stand-in/unmatched/000012",
        "clusters/target-a/rollouts/default/app.v2",
        "_x/-y",
        "ghes/repos/acme/app/branches/feature%2Fx",
        "%2Eenv",
    ],
)
def test_valid_entity_paths(path: str) -> None:
    assert validate_entity_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/abs/path",
        "a/../b",
        "..",
        "a/./b",
        "a//b",
        "a/",
        ".hidden",
        "a/.watermark",
        "a\\b",
        "a/b c",
        "a/ü",
        "a/%2e",  # lowercase escape: not canonical
        "a/%2",
        "a/b%",
        "a/" + "x" * 129,
        "history/epoch-1",
        "bodies/abc",
        "x" * 600,
    ],
)
def test_invalid_entity_paths(path: str) -> None:
    with pytest.raises(ValueError):
        validate_entity_path(path)


def test_entity_path_quotes_raw_parts() -> None:
    assert entity_path("ghes", "repos", "acme", "app", "pulls", 7) == "ghes/repos/acme/app/pulls/7"
    assert entity_path("ghes", "branches", "feature/x") == "ghes/branches/feature%2Fx"
    assert entity_path("mocks", ".env") == "mocks/%2Eenv"
    assert entity_path("mocks", "a.b") == "mocks/a.b"  # only a leading dot is quoted
    assert entity_path("x", "..") == "x/%2E."
    assert entity_path("x", "ü b") == "x/%C3%BC%20b"
    assert entity_path("x", "50%") == "x/50%25"  # callers must not pre-quote
    for raw in ["feature/x", ".env", "ü b", "50%", "..", "a~b:c", 42]:
        seg = quote_segment(raw)
        assert validate_entity_path(seg) == seg and unquote_segment(seg) == str(raw)
    with pytest.raises(ValueError):
        entity_path("x", "")
    with pytest.raises(ValueError):
        entity_path("x", "ü" * 30)  # 180 characters once quoted
    with pytest.raises(ValueError):
        entity_path("history", "x")
    with pytest.raises(TypeError):
        entity_path("x", True)  # type: ignore[arg-type]


def test_draft_rules() -> None:
    with pytest.raises(ValueError):
        EventDraft("ghes", "ghes.t", entity="ghes/x")  # neither state nor deleted
    with pytest.raises(ValueError):
        EventDraft("ghes", "ghes.t", entity="ghes/x", state={"a": 1}, deleted=True)
    with pytest.raises(ValueError):
        EventDraft("ghes", "ghes.t", state={"a": 1})  # state without entity
    with pytest.raises(ValueError):
        EventDraft("ghes", "ghes.t", entity="ghes/x", state={"meta": 1})  # reserved key
    with pytest.raises(ValueError):
        EventDraft("Bad Source", "ghes.t")
    with pytest.raises(ValueError):
        EventDraft("ghes", "not a kind")
