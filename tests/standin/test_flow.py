"""End-to-end release scenarios: real GHES emulator -> stand-in -> fake Gate / fake clusters."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from .conftest import APP_ID, NAMESPACE, SECRET, Stack


def drive_success(s: Stack, rid: str) -> None:
    """The pipeline runs: webhook stage, the recorded Echo events, execution SUCCEEDED."""
    ex = s.wait_execution()
    assert s.driver.webhook_stage(ex).status_code == 200
    s.wait_state(rid, "webhook_stage_called")
    s.gate.set_execution(ex.id, "SUCCEEDED")
    for resp in s.driver.send(s.driver.events(ex)):
        assert resp.status_code == 200, resp.text


def test_merged_pr_rolls_out_and_comments(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Progressing", "Progressing", step=1, canary="bbb222")
    pr = s.merge_change()
    sha = pr["merge_commit_sha"]
    rel = s.released()
    rid = rel["id"]
    assert rel["sha"] == sha and rel["pr"] == pr["number"] and rel["source"] == "pull_request"

    s.wait_state(rid, "triggered")
    # Gate calls in order, shaped as recorded.
    paths = [f"{m} {p.split('?')[0]}" for m, p, _ in s.gate.calls()]
    assert paths[:5] == ["GET /applications/release-app", "POST /applications/release-app/tasks",
                         paths[2], "GET /applications/release-app",
                         "GET /v2/pipelineTemplates/standin-release"]
    assert paths[2].startswith("GET /tasks/")
    assert "POST /v2/pipelineTemplates/create" in paths
    [(_, _, saved)] = s.gate.calls("POST", "/pipelines")[:1]
    assert saved["type"] == "templatedPipeline" and saved["schema"] == "v2"
    assert saved["template"] == {"artifactAccount": "front50ArtifactCredentials",
                                 "reference": "spinnaker://standin-release",
                                 "type": "front50/pipelineTemplate"}
    variables = saved["variables"]
    assert variables["manifestRef"] == sha
    assert variables["manifestRepoUrl"] == f"{s.ghes_url}/acme/release-app"
    assert variables["callbackUrl"] == f"{s.standin_url}/spinnaker/webhook-stage"
    assert (variables["accountA"], variables["accountB"]) == ("target-a", "target-b")
    assert variables["namespace"] == NAMESPACE
    [(_, path, trig)] = s.gate.calls("POST", "/pipelines/release-app/")
    assert path == "/pipelines/release-app/deploy-release-app"
    assert trig["type"] == "manual" and trig["parameters"] == {
        "releaseId": rid, "repo": "acme/release-app", "sha": sha, "pr": str(pr["number"])}
    # The manifest URL the template builds really serves the merged file from GHES.
    raw = f"{variables['manifestRepoUrl']}/raw/{sha}/{variables['manifestPath']}"
    import httpx
    assert 'revision: "2"' in httpx.get(raw).text

    drive_success(s, rid)
    s.wait_state(rid, "deploying")
    for cluster in ("target-a", "target-b"):
        assert s.driver.notify(cluster, "step-completed", step=1).json()["matched"]
    # Pipeline succeeded, Rollouts still progressing: not rolled out.
    s.wait(lambda: s.release(rid)["clusters"]["target-a"]["phase"] == "Progressing",
           "cluster read")
    time.sleep(0.1)
    assert s.release(rid)["state"] == "deploying"

    s.set_rollouts("Healthy", "Healthy", step=2, stable="bbb222", canary="bbb222")
    for cluster in ("target-a", "target-b"):
        s.driver.notify(cluster, "completed")
    done = s.wait_state(rid, "rolled_out")
    assert done["execution"]["status"] == "SUCCEEDED"
    for cluster in ("target-a", "target-b"):
        c = done["clusters"][cluster]
        assert c["status"] == "healthy" and c["phase"] == "Healthy"
        assert c["stable_hash"] == c["canary_hash"] == "bbb222" and c["current_step"] == 2
        assert c["notified_completed"] and c["steps_completed"] == ["1"]
    # The comment is made after the state changes.
    s.wait(lambda: "ghes.comment" in [e["kind"] for e in s.release(rid)["timeline"]],
           "ghes.comment on the timeline")
    done = s.release(rid)
    kinds = [e["kind"] for e in done["timeline"]]
    for kind in ("github.webhook", "ghes.read", "gate.saved", "gate.triggered",
                 "spinnaker.webhook_stage", "spinnaker.echo", "rollouts.notification",
                 "kube.rollouts", "ghes.comment"):
        assert kind in kinds, kind
    states = [e["to"] for e in done["timeline"] if e["kind"] == "state"]
    assert states == ["received", "pipeline_ready", "triggered", "webhook_stage_called",
                      "deploying", "rolled_out"]
    s.wait(lambda: s.comments(pr["number"]), "PR comment")
    assert s.comments(pr["number"]) == [f"Deployed {sha} to target-a, target-b"]
    # The comment was made as the App's bot.
    [c] = s.admin.api("GET", f"/repos/acme/release-app/issues/{pr['number']}/comments")
    assert c["user"]["login"] == "release-bot[bot]"
    # The push of the merge was received and ignored with its reason.
    deliveries = s.http.get("/github/deliveries").json()["deliveries"]
    push = [d for d in deliveries if d["event"] == "push"]
    assert push and push[0]["outcome"] == "ignored" and "release_on_push" in push[0]["reason"]


def test_pipeline_success_without_healthy_rollout_is_not_rolled_out(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Healthy", "Progressing", stable="bbb222", canary="bbb222")
    pr = s.merge_change()
    rid = s.released()["id"]
    drive_success(s, rid)
    s.wait_state(rid, "deploying")
    reads = s.kube.reads("cluster-b")
    s.wait(lambda: s.kube.reads("cluster-b") > reads + 5, "several reconcile passes")
    rel = s.release(rid)
    assert rel["state"] == "deploying"
    assert rel["execution"]["status"] == "SUCCEEDED"
    assert rel["clusters"]["target-a"]["status"] == "healthy"
    assert rel["clusters"]["target-b"]["status"] == "progressing"
    assert s.comments(pr["number"]) == []
    # A Healthy phase whose controller has not observed the new spec does not count either.
    from .fakes import rollout
    s.kube.put("cluster-b", rollout("release-app", NAMESPACE, "Healthy", generation=3,
                                    observed=2))
    time.sleep(0.1)
    assert s.release(rid)["state"] == "deploying"
    # Then the release times out, naming what it waited for.
    s.clock.offset = 10_000
    rel = s.wait_state(rid, "failed")
    assert "timed out" in rel["reason"] and "target-b Rollout Healthy" in rel["reason"]
    assert "target-a" not in rel["reason"].split("waiting for:")[1]
    s.wait(lambda: s.comments(pr["number"]), "failure comment")
    assert s.comments(pr["number"])[0].startswith(f"Release {rid} of ")


def test_webhook_stage_failure_injection(stack: Stack) -> None:
    s = stack
    cfg = s.http.post("/admin/config", json={"webhook_stage_fail": True,
                                             "webhook_stage_status": 503}).json()
    assert cfg == {"webhook_stage_fail": True, "webhook_stage_status": 503}
    pr = s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    resp = s.driver.webhook_stage(ex)
    assert resp.status_code == 503
    rel = s.wait_state(rid, "failed")
    assert rel["reason"] == "webhook stage answered 503 (failure injected)"
    # Spinnaker then reports the failed pipeline (recorded failure events): recorded, no change.
    s.driver.send(s.driver.events(ex, "deploy_failure"))
    rel = s.release(rid)
    assert rel["state"] == "failed" and rel["execution"]["status"] == "TERMINAL"
    assert rel["reason"] == "webhook stage answered 503 (failure injected)"
    s.wait(lambda: s.comments(pr["number"]), "failure comment")
    assert "webhook stage answered 503" in s.comments(pr["number"])[0]
    # Reset restores the configured behaviour.
    s.http.post("/admin/reset")
    assert s.http.get("/admin/config").json()["webhook_stage_fail"] is False


def test_recorded_pipeline_failure_fails_release(stack: Stack) -> None:
    s = stack
    s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    s.driver.webhook_stage(ex)
    s.driver.send(s.driver.events(ex, "deploy_failure"))
    rel = s.wait_state(rid, "failed")
    assert rel["reason"] == (f"pipeline execution {ex.id} TERMINAL "
                             "(Deploy to account B TERMINAL)")


def test_duplicate_and_out_of_order_echo_events(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Healthy", "Healthy")
    s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    events = s.driver.events(ex)
    types = [e["details"]["type"] for e in events]
    assert types[-1] == "orca:pipeline:complete"
    # pipeline:complete first, then everything again in reverse, then all duplicated.
    shuffled = [events[-1], *reversed(events[:-1]), *events]
    s.driver.send(shuffled)
    rel = s.wait_state(rid, "rolled_out")
    assert rel["execution"]["status"] == "SUCCEEDED"
    stages = rel["execution"]["stages"]
    assert {k: v["status"] for k, v in stages.items()} == {
        "webhook": "SUCCEEDED", "deployA": "SUCCEEDED", "deployB": "SUCCEEDED"}
    echo = [e for e in rel["timeline"] if e["kind"] == "spinnaker.echo"]
    assert len(echo) == len(shuffled)
    assert sum(1 for e in echo if e["duplicate"]) == len(events)


def test_echo_events_before_trigger_answer_are_buffered(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Healthy", "Healthy")
    s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    s.wait_state(rid, "triggered")
    # Same events, but an execution the stand-in has not heard of yet: buffered, unmatched.
    other = type(ex)(ex.id + "X", ex.application, ex.name, {}, ex.config)
    resp = s.driver.send(s.driver.events(other)[:1])[0]
    assert resp.status_code == 202 and resp.json()["matched"] is False
    unmatched = s.http.get("/unmatched").json()["unmatched"]
    assert unmatched[-1]["execution_id"] == other.id
    # Correlation by trigger parameter (releaseId) when the execution id is unknown.
    s.driver.send(s.driver.events(ex))
    s.wait_state(rid, "rolled_out")


def test_redelivered_webhook_does_not_start_second_release(stack: Stack) -> None:
    s = stack
    s.merge_change()
    rid = s.released()["id"]
    delivery = s.admin.wait_for_delivery(event="pull_request", action="closed", app_id=APP_ID)
    assert delivery["status_code"] == 202
    s.admin.redeliver(delivery["id"])
    again = s.wait(lambda: [d for d in s.admin.deliveries(event="pull_request", app_id=APP_ID)
                            if d.get("redelivery")], "redelivery")
    assert again[-1]["status_code"] == 200
    time.sleep(0.05)
    assert [r["id"] for r in s.releases()] == [rid]
    entry = [d for d in s.http.get("/github/deliveries").json()["deliveries"]
             if d["event"] == "pull_request" and d.get("action") == "closed"][0]
    assert entry["release"] == rid and len(entry["redeliveries"]) == 1
    assert any(e["kind"] == "github.redelivery" for e in s.release(rid)["timeline"])


def _signed(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_signatures_and_ignored_events(stack: Stack) -> None:
    s = stack
    body = json.dumps({"zen": "Keep it logically awesome.", "hook_id": 1}).encode()
    base = {"X-GitHub-Event": "ping", "Content-Type": "application/json"}
    bad = s.http.post("/github/webhook", content=body, headers={
        **base, "X-GitHub-Delivery": "d-bad", "X-Hub-Signature-256": _signed(body, "wrong")})
    assert bad.status_code == 401
    missing = s.http.post("/github/webhook", content=body,
                          headers={**base, "X-GitHub-Delivery": "d-none"})
    assert missing.status_code == 401
    ok = s.http.post("/github/webhook", content=body, headers={
        **base, "X-GitHub-Delivery": "d-ok", "X-Hub-Signature-256": _signed(body)})
    assert ok.status_code == 200 and ok.json()["outcome"] == "ping"
    # A ping from the emulator itself (real headers and HMAC).
    s.admin.ping(APP_ID)
    s.wait(lambda: [d for d in s.admin.deliveries(event="ping") if d["status_code"] == 200],
           "emulator ping accepted")
    # PR opened and closed without merge: ignored, with reasons; no release.
    s.admin.create_branch("acme", "release-app", "idea")
    s.admin.commit_files("acme", "release-app", {"notes.txt": "x\n"}, branch="idea")
    pr = s.admin.open_pr("acme", "release-app", head="idea", title="Idea")
    s.admin.close_pr("acme", "release-app", pr["number"])
    s.admin.drain_webhooks(5)
    s.wait(lambda: len([d for d in s.http.get("/github/deliveries").json()["deliveries"]
                        if d["event"] == "pull_request"]) >= 2, "pull_request deliveries")
    reasons = {d.get("action"): d.get("reason")
               for d in s.http.get("/github/deliveries").json()["deliveries"]
               if d["event"] == "pull_request"}
    assert reasons["opened"] == "pull_request action 'opened' does not start a release"
    assert reasons["closed"] == "pull request closed without merge"
    assert s.releases() == []
    rejected = [u for u in s.http.get("/unmatched").json()["unmatched"]
                if u["kind"] == "github.webhook"]
    assert len(rejected) == 2


def test_unknown_kube_context_is_a_clear_error(stack: Stack) -> None:
    from .conftest import TOKENS
    from .fakes import kubeconfig

    s = stack
    s.set_rollouts("Healthy", "Healthy")
    s.kubeconfig.write_text(kubeconfig(s.kube_url, TOKENS,
                                       {"target-a": "cluster-a", "kind-target-b": "cluster-b"}))
    health = s.http.get("/healthz").json()
    assert health["ok"] is False
    assert "kube context 'target-b' not found" in health["kube_contexts"]["target-b"]
    pr = s.merge_change()
    rid = s.released()["id"]
    drive_success(s, rid)
    rel = s.wait_state(rid, "failed")
    assert rel["reason"].startswith("target-b: kube context 'target-b' not found in kubeconfig")
    assert "(contexts: target-a, kind-target-b)" in rel["reason"]
    assert rel["clusters"]["target-b"]["status"] == "error"
    s.wait(lambda: s.comments(pr["number"]), "failure comment")


def test_gate_save_not_yet_visible_is_retried(stack: Stack) -> None:
    s = stack
    s.gate.visibility_delay = 0.05
    s.gate.hide_reads = 3
    s.merge_change()
    rid = s.released()["id"]
    rel = s.wait_state(rid, "triggered")
    reads = s.gate.calls("GET", "/applications/release-app/pipelineConfigs/deploy-release-app")
    # One read before the save (does it exist?), at least 3 hidden reads, then the visible one.
    assert len(reads) >= 5
    saved = [e for e in rel["timeline"] if e["kind"] == "gate.saved"][0]
    assert saved["visible_after_s"] >= 0.05 and saved["update"] is False

    # A second release updates the same pipeline config (by id) instead of adding one.
    s.gate.hide_reads = 0
    first_id = s.gate.config("release-app", "deploy-release-app")["id"]
    s.merge_change(branch="second", revision="3")
    rid2 = s.wait(lambda: [r["id"] for r in s.releases() if r["id"] != rid], "second")[0]
    rel2 = s.wait_state(rid2, "triggered")
    saves = s.gate.calls("POST", "/pipelines")
    saves = [b for m, p, b in saves if p == "/pipelines"]
    assert saves[-1]["id"] == first_id
    assert [e for e in rel2["timeline"] if e["kind"] == "gate.saved"][0]["update"] is True
    # The template was created once, then left alone (no update per release).
    assert len(s.gate.calls("POST", "/v2/pipelineTemplates/")) == 1


def test_gate_never_shows_pipeline_fails_release(stack: Stack) -> None:
    s = stack
    s.gate.hide_reads = 10_000
    s.merge_change()
    rid = s.released()["id"]
    rel = s.wait_state(rid, "failed")
    assert "pipeline release-app/deploy-release-app after save: not visible after 0.5s" in \
        rel["reason"]


def test_rollout_abort_notification_fails_release(stack: Stack) -> None:
    s = stack
    s.set_rollouts("Progressing", "Progressing")
    s.merge_change()
    rid = s.released()["id"]
    ex = s.wait_execution()
    s.driver.webhook_stage(ex)
    resp = s.driver.notify("target-b", "aborted")
    assert resp.json()["matched"]
    rel = s.wait_state(rid, "failed")
    assert rel["reason"] == "Rollout release-app aborted in target-b"
    assert rel["clusters"]["target-b"]["status"] == "aborted"
    # Unknown cluster, and header/path mismatch.
    assert s.driver.notify("target-z", "completed").status_code == 404


def test_reset_clears_everything(stack: Stack) -> None:
    s = stack
    s.merge_change()
    rid = s.released()["id"]
    s.wait_state(rid, "triggered")
    s.http.post("/admin/config", json={"webhook_stage_fail": True})
    out = s.http.post("/admin/reset").json()
    assert out == {"reset": True, "releases_cleared": 1}
    assert s.releases() == []
    assert s.http.get("/github/deliveries").json()["deliveries"] == []
    assert s.http.get("/unmatched").json()["unmatched"] == []
    assert s.http.get(f"/releases/{rid}").status_code == 404
    assert s.http.get("/admin/config").json()["webhook_stage_fail"] is False
    # Webhook-stage calls for the forgotten release are now unknown.
    ex = s.wait_execution()
    assert s.driver.webhook_stage(ex).status_code == 404


def test_push_is_ignored_unless_enabled(stack: Stack) -> None:
    s = stack
    body = json.dumps({
        "ref": "refs/heads/main", "after": "a" * 40, "deleted": False,
        "repository": {"full_name": "acme/release-app", "default_branch": "main"},
        "installation": {"id": 401}}).encode()
    resp = s.http.post("/github/webhook", content=body, headers={
        "X-GitHub-Event": "push", "X-GitHub-Delivery": "p-1",
        "Content-Type": "application/json", "X-Hub-Signature-256": _signed(body)})
    assert resp.status_code == 200 and resp.json()["outcome"] == "ignored"
    assert "release_on_push" in resp.json()["reason"]
    assert s.releases() == []
