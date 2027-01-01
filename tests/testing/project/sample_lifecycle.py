"""Isolation, automatic mock verification and failure artifacts (tests/testing)."""

import httpx
import pytest

from mockyard_emulators.ghes.client import GhesError

SEEN = {}


def test_first_creates_a_repo(yard):
    yard.github.create_repo("acme/leaky", {"a.txt": "1\n"})
    SEEN["epoch"] = yard.epoch
    assert yard.state.entity("ghes/repos/acme/leaky") is not None
    assert yard.state.read("ghes/repos/acme/leaky")["name"] == "leaky"


def test_second_sees_only_the_baseline(yard):
    assert yard.epoch > SEEN["epoch"]
    assert yard.state.entity("ghes/repos/acme/leaky") is None
    with pytest.raises(GhesError):
        yard.github.repo("acme/leaky")
    yard.state.sync()
    assert not yard.state.file("ghes/repos/acme/leaky").exists()
    assert yard.state.file("ghes/repos/acme/seeded").exists()
    assert (yard.state.path / "history" / f"epoch-{SEEN['epoch']}" / "ghes" / "repos" / "acme"
            / "leaky.yaml").exists()
    assert [e.kind for e in yard.events][0] == "control.epoch.bumped"


def test_unmatched_call_fails_a_passing_test(yard):
    assert httpx.get(yard.mocks.url("receiver", "/nope")).status_code == 501


def test_unmet_expectation_fails_a_passing_test(yard):
    yard.mocks.service("receiver").expect(method="GET", path="/ping", times=1)


def test_real_failure_writes_artifacts(yard):
    httpx.get(yard.mocks.url("receiver", "/also-unmatched"))
    yard.github.create_repo("acme/broken", {"x.txt": "x\n"})
    raise AssertionError("deliberate failure")
