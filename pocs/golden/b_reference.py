"""Scenario B: the reference pipeline (v2 template: webhook -> two parallel deployManifest).

Writes fixtures/spinnaker/1.25.4/reference/. Run: uv run python pocs/golden/b_reference.py
"""

from __future__ import annotations

import common
from common import APP, ensure_namespace, instance, manual_trigger
from lib import SINK_SVC, Capture, objects_yaml, session

NS = "golden-ref"


def stage_views(final: dict) -> dict:
    return {
        "generated": "derived view: per-stage id/type/status/context/outputs/tasks copied from execution-final.json",
        "stages": [
            {k: s.get(k) for k in ("id", "refId", "type", "name", "status", "startTime", "endTime",
                                   "requisiteStageRefIds", "parentStageId", "syntheticStageOwner",
                                   "context", "outputs", "tasks")}
            for s in final.get("stages", [])
        ],
    }


def capture_run(cap: Capture, name: str, pipeline_name: str, params: dict, namespaces: list[str],
                hook_prefix: str, full: bool = True) -> dict:
    seq = cap.sink_seq()
    ex = cap.trigger(APP, pipeline_name, manual_trigger(**params), record=f"{name}-trigger")
    final = cap.poll(ex, name=name, full_snapshots=full)
    cap.save(f"{name}-stages.json", stage_views(final))
    cap.hook_requests(seq, name, prefix=hook_prefix)
    cap.echo_events(ex, seq, name)
    for ns in namespaces:
        cap.save(f"{name}-objects-{ns}.yaml", objects_yaml(ns))
    return final


def main() -> None:
    ensure_namespace(NS, NS + "-b")
    with session("reference") as cap:
        common.ensure_app(cap)
        common.ensure_template(cap)
        cap.call("template", "GET", f"/v2/pipelineTemplates/{common.TEMPLATE_ID}")
        repo, commit = common.ensure_repo(cap, revision="rev-1", namespace=NS)
        cap.save("manifest-rollout.yaml", common.manifest("rollout.yaml", NS, REVISION="rev-1"))
        pipe = instance("ref-parallel", commit, callback=f"{SINK_SVC}/hook/reference")
        cap.save("pipeline-instance.json", pipe)
        common.save_and_wait(cap, pipe, record="save-pipeline")
        cap.call("pipeline-config", "GET", f"/applications/{APP}/pipelineConfigs/ref-parallel")
        final = capture_run(cap, "run1", "ref-parallel", {"releaseId": "r-001", "requester": "alice"},
                            [NS, NS + "-b"], "/hook/reference")
        cap.finish(extra={"execution": final.get("id"), "status": final.get("status"), "commit": commit})


if __name__ == "__main__":
    main()
