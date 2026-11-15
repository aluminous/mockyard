"""The stand-in reports each release as a check run on its commit."""

from __future__ import annotations

import asyncio
from typing import Any

from mockyard.standin import Standin, load_config
from mockyard.standin.outbound import OutboundError
from mockyard.standin.releases import Release

from .conftest import Stack
from .test_flow import drive_success


def runs(s: Stack, sha: str) -> list[dict[str, Any]]:
    return s.admin.check_runs("acme", "release-app", sha, check_name="mockyard-release",
                              filter="all")


def test_release_check_run_success(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Progressing", "Progressing", step=1, canary="bbb222")
    pr = s.merge_change()
    sha = pr["merge_commit_sha"]
    rid = s.released()["id"]
    started = s.admin.wait_for_check("acme", "release-app", sha, check_name="mockyard-release",
                                     status="in_progress")
    assert started["app"]["slug"] == "release-bot" and started["external_id"] == rid
    drive_success(s, rid)
    s.wait_state(rid, "deploying")
    s.wait(lambda: "deploying" in (s.admin.check_run("acme", "release-app", started["id"])
                                   ["output"]["summary"] or ""), "progress summary")
    s.set_rollouts("Healthy", "Healthy", step=2, stable="bbb222", canary="bbb222")
    for cluster in ("target-a", "target-b"):
        s.driver.notify(cluster, "completed")
    s.wait_state(rid, "rolled_out")
    done = s.admin.wait_for_check("acme", "release-app", sha, check_name="mockyard-release",
                                  conclusion="success")
    assert done["id"] == started["id"] and done["output"]["title"] == "Rolled out"
    assert "target-a: healthy" in done["output"]["summary"]
    assert len(runs(s, sha)) == 1  # one run, updated in place
    kinds = [e["kind"] for e in s.release(rid)["timeline"]]
    assert "ghes.check_run" in kinds and "ghes.check_run_failed" not in kinds


def test_release_check_run_failure(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Progressing", "Progressing")
    pr = s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    s.driver.webhook_stage(ex)
    s.driver.notify("target-b", "aborted")
    s.wait_state(rid, "failed")
    run = s.admin.wait_for_check("acme", "release-app", pr["merge_commit_sha"],
                                 check_name="mockyard-release", conclusion="failure")
    assert run["output"]["title"] == "Release failed"
    assert "Rollout release-app aborted in target-b" in run["output"]["summary"]


class FailingGithub:
    def __init__(self, status: int | None) -> None:
        self.status = status
        self.calls = 0

    async def installation_id(self, owner: str, repo: str) -> int:
        return 1

    async def create_check_run(self, *a: Any) -> dict[str, Any]:
        self.calls += 1
        raise OutboundError("ghes", "POST", "/check-runs", "answered", self.status)


def test_check_errors_never_break_the_release() -> None:
    async def run() -> None:
        standin = Standin(load_config(environ={}))
        try:
            for status, disabled in ((403, True), (500, False), (None, False)):
                fake = FailingGithub(status)
                standin.github = fake  # type: ignore[assignment]
                rel = Release("r1", "acme/app", "a" * 40, "pull_request", 0.0)
                await standin._report_check(rel)  # must not raise
                await standin._report_check(rel)
                assert rel.github["check_run"].get("disabled", False) is disabled
                assert fake.calls == (1 if disabled else 2)  # 403: stop retrying
                assert [e["kind"] for e in rel.timeline][-1] == "ghes.check_run_failed"
            off = Standin(load_config(environ={"STANDIN_GITHUB__CHECK_RUN": "false"}))
            off.github = FailingGithub(500)  # type: ignore[assignment]
            rel = Release("r2", "acme/app", "a" * 40, "pull_request", 0.0)
            await off._report_check(rel)
            assert rel.timeline == [] and off.github.calls == 0  # type: ignore[attr-defined]
            await off.client.aclose()
        finally:
            await standin.client.aclose()

    asyncio.run(run())
