"""The single, commented waiver list of the conformance suite, and comparison helpers.

A waiver is a regular expression over comparison paths plus the reason the recorded value
cannot (or need not) be reproduced. ``test_conformance.py`` reports per group how many
leaves matched and how many paths were waived.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .normalize import Comparison, compare

LIVE = (r"((outputs\.manifests|resultObjects\[\d+\]\.manifests)\[[^\]]+\]"
        r"|(context|outputs)\.manifest)")
"""Live objects read back from the cluster: deploy results and findArtifactsFromResource's
``manifest``."""
WAIVERS: list[tuple[str, str]] = [
    # Live objects read back from the API server carry server-populated fields
    # (spec defaults like clusterIP/protocol/sessionAffinity, status, managedFields, uid,
    # resourceVersion, creationTimestamp, generation). The RecordingDeployer stores the
    # applied object; kubectl readback (KubectlDeployer) returns the real ones.
    (LIVE + r"\.(spec|status)", "server-populated fields of live objects"),
    (LIVE + r"\.metadata\.(uid|managedFields|resourceVersion|creationTimestamp|generation"
     r"|selfLink)", "server-populated metadata of live objects"),
    (LIVE + r"\.metadata\.annotations\.deployment\.kubernetes\.io/revision",
     "set by the Deployment controller (no controller in the RecordingDeployer)"),
    # Webhook response headers: Python's http.server version and timing of the local sink.
    (r"\.webhook\.headers\.(Server|Date|Content-Length)", "local sink, not the capture's"),
    (r"\.stackTrace$", "Java stack trace: the first line is reproduced, frames truncated"),
    # The Gate-side request id of a Clouddriver call is a hash of Orca's request; not
    # reproducible, normalized to <SHA> where it appears.
]
"""Applies to every execution comparison."""

SCENARIO_WAIVERS: dict[str, list[tuple[str, str]]] = {
    "deploy-namespace-missing": [
        (r"stages\[deployA\]\.(status|endTime|tasks\[\d+\]\.(status|endTime))",
         "recorded while deployA was still RUNNING at the moment the execution turned "
         "TERMINAL (it becomes CANCELED later, as gate-api/exec-by-id shows); the emulator "
         "result is compared after the siblings settled"),
        (r"stages\[deployA\]\.context\.(outputs\.|stableManifests|messages|failedManifests"
         r"|artifacts|kato\.task|deploy\.server\.groups|kato\.result\.expected)",
         "deployA's monitorDeploy and deployB's failing monitorDeploy finish at about the same "
         "time (one ~10 s Kato poll each): in the recording A's finished first, in the "
         "emulator either may; A is then canceled one task earlier or later"),
        (r"stages\[deployA\]\.tasks\[\d+\]\.startTime", "same race"),
        (r"stages\[deployA\]\.outputs\.", "same: deployA mid-way at the recording"),
    ],
    "webhook-500-default": [
        (r"stages\[webhook\]\.context\.exception\.details\.errors\[0\]",
         "elapsed time in the TimeoutException text is wall-clock (scaled run)"),
    ],
    "webhook-unknown-host": [
        (r"\.exception\.details\.(stackTrace|errors\[0\])",
         "elapsed time in the TimeoutException text (scaled run); first line compared below"),
    ],
}
SCENARIO_WAIVERS["expr-lenient-fields"] = [
    (r"stages\[2\]\.context\.exception\.details\.errors\[\d\]",
     "the two summary keys embed the sink's host name, so their Java HashMap order (and the "
     "order of the errors) depends on the host; the summary itself is compared"),
]
SCENARIO_WAIVERS["corpus"] = [
    (r"current_stage\]?\.(value\.)?(context\.(variables\[current_stage\]|"
     r"expressionEvaluationSummary)|tasks)",
     "#currentStage() returns Orca's live stage object; which pass's snapshot ends up nested "
     "in the stored value is an artefact of when Jackson serialized it (the evaluator's own "
     "corpus test checks the expression results)"),
]
SCENARIO_WAIVERS["skip-expression-evaluation/trigger.json"] = [
    (r"stages\[[01]\]\.(status|tasks\[2\]\.(status|startTime)|context\.kato\.)",
     "the artifact stages were canceled mid-kubectl in the recording (the text stages failed "
     "first); in the emulator all four applies take equal time, so they may fail first"),
]
_PATCHED = (r"stages\[0\]\.(context\.(kato\.tasks\[0\]\.resultObjects\[0\]\.)?|outputs\.)?"
            r"(outputs\.)?manifests\[\d\]\.metadata\.(labels\.patched-|annotations\."
            r"(golden\.example/merge|kubernetes\.io/change-cause))")
SCENARIO_WAIVERS["patch-manifest/strategies"] = [
    (_PATCHED, "the final recording shows the \"Deploy base\" stage's live objects with the "
     "labels and annotations the later patch stages added, although its Echo stage:complete "
     "event shows them without: not reproducible from the run itself; the emulator keeps "
     "them as returned at deploy time"),
]
for _case in ("bake-manifest/broken-kustomization", "bake-manifest/missing-kustomization-path"):
    SCENARIO_WAIVERS[_case] = [
        (r"stages\[0\]\.context\.exception\.details\.(responseBody|errors\[0\])$",
         "kustomize's own error text depends on its version (Rosco 1.25.4 bundles v3.8.5, the "
         "emulator runs the configured binary); the shape, the 'Bake failed: Error: ' prefix "
         "and the /tmp/rosco-<n> path are checked in test_bake_failure_shape"),
    ]
for _case in ("webhook-500-continue", "webhook-500-halt-branch", "webhook-500-parallel-default",
              "webhook-500-complete-other-branches"):
    SCENARIO_WAIVERS[_case] = SCENARIO_WAIVERS["webhook-unknown-host"]
SCENARIO_WAIVERS["exec-by-name"] = SCENARIO_WAIVERS["deploy-namespace-missing"]

WAIVED_SCENARIOS: dict[str, str] = {}
"""Whole scenarios not compared, with the reason (none at present)."""

SET_KEYS = {"createdArtifacts", "outputs.createdArtifacts", "artifacts", "boundArtifacts",
            "outputs.boundArtifacts", "optionalArtifacts", "allArtifacts"}
"""Java ``HashSet<Artifact>`` in Clouddriver: iteration order depends on object hash codes
(differs between the two recorded accounts); compared as sets."""


LIVE_SETS = {"outputs.manifests"}
"""Live objects of a deploy (Clouddriver ``Set<KubernetesManifest>``): order varies between
runs and accounts in the recordings; compared by kind and name."""


def _by_kind_name(m: Any) -> tuple[str, str]:
    if isinstance(m, Mapping):
        return str(m.get("kind")), str((m.get("metadata") or {}).get("name"))
    return "", str(m)


def _sort_sets(value: Any, parent: str | None = None) -> Any:
    if isinstance(value, Mapping):
        out = {}
        for k, v in value.items():
            if (k in LIVE_SETS or (k == "manifests" and parent == "resultObjects")) and \
                    isinstance(v, list):
                out[k] = sorted((_sort_sets(x) for x in v), key=_by_kind_name)
                continue
            if k == "resultObjects" and isinstance(v, list):
                out[k] = [_sort_sets(x, "resultObjects") for x in v]
                continue
            if k in SET_KEYS and isinstance(v, list):
                v = sorted((_sort_sets(x) for x in v),
                           key=lambda a: (str(a.get("type")), str(a.get("name")),
                                          str(a.get("location"))) if isinstance(a, Mapping)
                           else ("", str(a), ""))
            out[k] = _sort_sets(v)
        return out
    if isinstance(value, list):
        return [_sort_sets(v) for v in value]
    return value


def compare_execution(recorded: Mapping[str, Any], actual: Mapping[str, Any],
                      scenario: str | None = None) -> Comparison:
    waivers = list(WAIVERS) + SCENARIO_WAIVERS.get(scenario or "", [])
    return compare(_sort_sets(copy.deepcopy(dict(recorded))),
                   _sort_sets(copy.deepcopy(dict(actual))), waivers=waivers)


def stage_statuses(ex: Mapping[str, Any]) -> dict[str, Any]:
    return {s["refId"]: (s["status"], [t["status"] for t in s["tasks"]])
            for s in ex["stages"]}


def explain(c: Comparison, limit: int = 40) -> str:
    lines = [f"{c.matched}/{c.leaves} leaves match ({c.ratio:.1%}), {len(c.diffs)} diffs, "
             f"{len(c.waived)} waived"]
    lines += [f"  {d}" for d in c.diffs[:limit]]
    return "\n".join(lines)
