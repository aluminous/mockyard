"""Scenario A: Gate API shapes (templates, templated pipeline save, triggers, listing, errors).

Writes fixtures/spinnaker/1.25.4/gate-api/. Run: uv run python pocs/golden/a_gate_api.py
"""

from __future__ import annotations

import copy
import time

import common
from common import APP, TEMPLATE_ID, ensure_namespace, instance, manual_trigger
from lib import SINK_SVC, session


def main() -> None:
    ensure_namespace("golden-ref", "golden-ref-b")
    with session("gate-api") as cap:
        # --- before anything exists ------------------------------------------------
        cap.call("applications-initial", "GET", "/applications", note="no application created yet")
        cap.call("credentials", "GET", "/credentials")
        cap.call("credentials-expand", "GET", "/credentials", params={"expand": "true"})
        cap.call("credential-target-a", "GET", "/credentials/target-a")
        cap.call("artifact-credentials", "GET", "/artifacts/credentials")

        # --- pipeline save before the application exists -----------------------------
        orphan = common.plain_pipeline("orphan-pipeline", [
            {"refId": "1", "requisiteStageRefIds": [], "type": "wait", "name": "Wait", "waitTime": 1}])
        orphan["application"] = "refapp-noapp"
        cap.save_pipeline(orphan, name="save-pipeline-unknown-application")
        time.sleep(3)
        cap.call("pipeline-configs-unknown-application", "GET", "/applications/refapp-noapp/pipelineConfigs")
        cap.call("application-unknown", "GET", "/applications/refapp-noapp")
        cap.call("applications-after-orphan-save", "GET", "/applications")

        # --- create the application -------------------------------------------------
        if cap.gate.get(f"/applications/{APP}").status_code != 200:
            cap.ensure_application(APP, record=True)
        cap.call("application", "GET", f"/applications/{APP}")
        cap.call("applications", "GET", "/applications")

        # --- templates --------------------------------------------------------------
        tpl = common.template()
        if cap.gate.get(f"/v2/pipelineTemplates/{TEMPLATE_ID}").status_code == 200:
            cap.call("template-delete-preexisting", "DELETE", f"/v2/pipelineTemplates/{TEMPLATE_ID}")
        cap.call("template-create", "POST", "/v2/pipelineTemplates/create", json_body=tpl)
        cap.call("template-list", "GET", "/v2/pipelineTemplates")
        cap.call("template-list-scopes", "GET", "/v2/pipelineTemplates", params={"scopes": "global"})
        cap.call("template-get", "GET", f"/v2/pipelineTemplates/{TEMPLATE_ID}")
        updated = copy.deepcopy(tpl)
        updated["metadata"]["description"] = "Updated description (golden capture)"
        cap.call("template-update", "POST", f"/v2/pipelineTemplates/update/{TEMPLATE_ID}", json_body=updated)
        cap.call("template-get-after-update", "GET", f"/v2/pipelineTemplates/{TEMPLATE_ID}")
        cap.call("template-create-tagged", "POST", "/v2/pipelineTemplates/create", params={"tag": "stable"},
                 json_body=updated)
        cap.call("template-get-tag", "GET", f"/v2/pipelineTemplates/{TEMPLATE_ID}", params={"tag": "stable"})
        cap.call("template-versions", "GET", "/v2/pipelineTemplates/versions")
        cap.call("template-dependents-before", "GET", f"/v2/pipelineTemplates/{TEMPLATE_ID}/dependents")
        cap.call("template-create-duplicate", "POST", "/v2/pipelineTemplates/create", json_body=tpl,
                 note="create again with the same id")
        throwaway = copy.deepcopy(tpl)
        throwaway["id"] = "golden-throwaway"
        cap.call("template-create-throwaway", "POST", "/v2/pipelineTemplates/create", json_body=throwaway)
        cap.call("template-delete", "DELETE", "/v2/pipelineTemplates/golden-throwaway")
        cap.call("template-get-deleted", "GET", "/v2/pipelineTemplates/golden-throwaway")
        cap.call("template-get-unknown", "GET", "/v2/pipelineTemplates/no-such-template")
        bad_schema = copy.deepcopy(tpl)
        bad_schema["schema"] = "1"
        cap.call("template-create-wrong-schema", "POST", "/v2/pipelineTemplates/create", json_body=bad_schema)
        cap.call("template-create-malformed-json", "POST", "/v2/pipelineTemplates/create",
                 content="{not json", headers={"Content-Type": "application/json"})
        no_id = copy.deepcopy(tpl)
        no_id.pop("id")
        cap.call("template-create-missing-id", "POST", "/v2/pipelineTemplates/create", json_body=no_id)
        # v1 endpoint for comparison
        cap.call("template-v1-list", "GET", "/pipelineTemplates")

        # --- manifests repo ---------------------------------------------------------
        repo, commit = common.ensure_repo(cap, revision="gate-api")

        # --- plan -------------------------------------------------------------------
        pipe = instance("ref-api", commit)
        cap.call("plan", "POST", "/v2/pipelineTemplates/plan", json_body=pipe)
        cap.call("plan-missing-variable", "POST", "/v2/pipelineTemplates/plan",
                 json_body={**pipe, "variables": {k: v for k, v in pipe["variables"].items() if k != "manifestRef"}})
        cap.call("plan-unknown-template", "POST", "/v2/pipelineTemplates/plan",
                 json_body={**pipe, "template": {**pipe["template"], "reference": "spinnaker://no-such-template"}})

        # --- save the templated pipeline and time its visibility ---------------------
        t0 = time.time()
        cap.save_pipeline(copy.deepcopy(pipe), name="save-templated-pipeline")
        save_done = time.time()
        cfg, waited = cap.wait_config(APP, "ref-api")
        visible = {"saveRequestSeconds": round(save_done - t0, 3),
                   "visibleAfterSaveReturnedSeconds": round(waited, 3)}
        cap.save("visibility-timing.json", {"generated": "measured by a_gate_api.py", **visible})
        cap.call("pipeline-configs", "GET", f"/applications/{APP}/pipelineConfigs")
        cap.call("pipeline-config", "GET", f"/applications/{APP}/pipelineConfigs/ref-api")
        cap.call("template-dependents-after", "GET", f"/v2/pipelineTemplates/{TEMPLATE_ID}/dependents")
        pipeline_id = cfg["id"]

        # --- trigger by name / by id / v2 -------------------------------------------
        seq = cap.sink_seq()
        ex_name = cap.trigger(APP, "ref-api", manual_trigger(releaseId="r-by-name", requester="alice"),
                              record="trigger-by-name")
        final = cap.poll(ex_name, name="exec-by-name")
        cap.echo_events(ex_name, seq, "exec-by-name")
        ex_id = cap.trigger(APP, pipeline_id, manual_trigger(releaseId="r-by-id"), record="trigger-by-id")
        cap.poll(ex_id, name="exec-by-id")
        resp = cap.call("trigger-v2", "POST", f"/pipelines/v2/{APP}/ref-api",
                        json_body=manual_trigger(releaseId="r-v2"), note="v2 trigger via Echo")
        if resp.status_code < 300:
            body = resp.json()
            ref = body.get("ref") or ""
            ex_v2 = ref.rsplit("/", 1)[-1] if ref else body.get("executionId") or body.get("eventId")
            for _ in range(60):
                if cap.gate.get(f"/pipelines/{ex_v2}").status_code == 200:
                    break
                time.sleep(1)
            cap.poll(ex_v2, name="exec-v2-trigger")
        r1 = cap.call("trigger-missing-required-parameter", "POST", f"/pipelines/{APP}/ref-api",
                      json_body=manual_trigger(requester="nobody"))
        r2 = cap.call("trigger-no-body", "POST", f"/pipelines/{APP}/ref-api")
        for resp, label in ((r1, "exec-missing-required-parameter"), (r2, "exec-no-body")):
            if resp.status_code == 202:
                cap.poll(resp.json()["ref"].rsplit("/", 1)[-1], name=label)
        cap.call("trigger-unknown-pipeline", "POST", f"/pipelines/{APP}/no-such-pipeline",
                 json_body=manual_trigger(releaseId="x"))
        cap.call("trigger-unknown-application", "POST", "/pipelines/no-such-app/ref-api",
                 json_body=manual_trigger(releaseId="x"))
        cap.call("trigger-malformed-body", "POST", f"/pipelines/{APP}/ref-api", content="{oops",
                 headers={"Content-Type": "application/json"})

        # --- listing ----------------------------------------------------------------
        cap.call("executions-list", "GET", f"/applications/{APP}/pipelines")
        cap.call("executions-limit-1", "GET", f"/applications/{APP}/pipelines", params={"limit": 1})
        cap.call("executions-statuses-succeeded", "GET", f"/applications/{APP}/pipelines",
                 params={"limit": 5, "statuses": "SUCCEEDED"})
        cap.call("executions-statuses-terminal-running", "GET", f"/applications/{APP}/pipelines",
                 params={"limit": 5, "statuses": "TERMINAL,RUNNING"})
        cap.call("executions-expand-false", "GET", f"/applications/{APP}/pipelines",
                 params={"limit": 1, "expand": "false"})
        cap.call("executions-unknown-application", "GET", "/applications/no-such-app/pipelines")
        cap.call("execution-get", "GET", f"/pipelines/{ex_name}")
        cap.call("execution-get-unknown", "GET", "/pipelines/01ZZZZZZZZZZZZZZZZZZZZZZZZ")
        cap.call("evaluate-expression", "GET", f"/pipelines/{ex_name}/evaluateExpression",
                 params={"expression": "${trigger.parameters.releaseId}"})

        # --- cancel -----------------------------------------------------------------
        slow = instance("ref-api-slow", commit, callback=f"{SINK_SVC}/hook/slow/90")
        common.save_and_wait(cap, slow, record="save-slow-pipeline")
        ex_slow = cap.trigger(APP, "ref-api-slow", manual_trigger(releaseId="r-cancel"), record="trigger-slow")
        common.wait_running(cap, ex_slow)
        time.sleep(5)
        cap.call("cancel", "PUT", f"/pipelines/{ex_slow}/cancel", params={"reason": "golden capture cancel"})
        cap.poll(ex_slow, name="exec-canceled")
        cap.call("cancel-again-after-terminal", "PUT", f"/pipelines/{ex_slow}/cancel")
        cap.call("cancel-unknown", "PUT", "/pipelines/01ZZZZZZZZZZZZZZZZZZZZZZZZ/cancel")

        # --- error cases on save ----------------------------------------------------
        cap.save_pipeline(instance("ref-api-unknown-template", commit, template_id="no-such-template"),
                          name="save-unknown-template")
        bad_vars = instance("ref-api-missing-var", commit)
        bad_vars["variables"].pop("manifestRef")
        cap.save_pipeline(bad_vars, name="save-missing-variable")
        cap.call("save-malformed-body", "POST", "/pipelines", content="{nope",
                 headers={"Content-Type": "application/json"})
        cap.call("save-no-name", "POST", "/pipelines", json_body={"application": APP, "stages": []})
        time.sleep(3)
        for name in ("ref-api-unknown-template", "ref-api-missing-var"):
            cfg = cap.pipeline_config(APP, name)
            if cfg:
                try:
                    ex = cap.trigger(APP, name, manual_trigger(releaseId="x"), record=f"trigger-{name}")
                    cap.poll(ex, name=f"exec-{name}")
                except RuntimeError:
                    pass
        cap.call("pipeline-configs-final", "GET", f"/applications/{APP}/pipelineConfigs")
        # delete endpoints
        cap.call("pipeline-delete", "DELETE", f"/pipelines/{APP}/ref-api-unknown-template")
        cap.call("pipeline-delete-unknown", "DELETE", f"/pipelines/{APP}/never-existed")
        # added after the first capture; kept last so earlier file numbers stay stable
        cap.save_pipeline(instance("ref-api", commit), name="save-existing-name-without-id")
        cap.save_pipeline({**instance("ref-api", commit), "id": pipeline_id}, name="save-existing-name-with-id")
        cap.finish(extra={"visibility": visible, "executions": {"byName": ex_name, "byId": ex_id}})


if __name__ == "__main__":
    main()
