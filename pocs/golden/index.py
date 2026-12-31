"""Generate fixtures/spinnaker/1.25.4/README.md: every file, how it was produced, versions.

Run after the scenario scripts: uv run python pocs/golden/index.py
"""

from __future__ import annotations

import json
import re

from lib import FIXTURES

SCENARIOS = {
    "gate-api": ("A", "a_gate_api.py", "Gate API shapes: credentials, applications, v2 templates, plan, save, "
                 "triggers (name, id, v2), listing, cancel, error cases"),
    "reference": ("B", "b_reference.py", "Reference v2-template pipeline: webhook then two parallel deployManifest "
                  "stages (target-a, target-b), full polling snapshots"),
    "variants": ("C", "c_variants.py", "Sequential template, ConfigMap/Secret versioning, namespaceOverride, "
                 "skipExpressionEvaluation, re-runs"),
    "failures": ("D", "d_failures.py", "Webhook and deploy failure modes, failure policies, stageEnabled, cancel"),
    "echo": ("E", "e_echo.py", "Echo REST delivery when the receiver fails; per-endpoint event summaries"),
    "expressions": ("F", "f_expressions.py", "SpEL expression corpus (corpus.json) and the executions it came from"),
    "versions": ("G", "g_versions.py", "Image identities, bundled tool versions, effective configuration"),
    "github-artifact": ("H", "h_github_artifact.py", "github/file artifacts served by Mockyard's GHES emulator"),
    "stages": ("S2", "j_preconditions.py, k_wait_judgment.py, m_manifests.py, p_bake.py, q_child_pipeline.py, "
               "r_composite.py, s_expressions2.py (session 2)", "Session 2: checkPreconditions, wait, manualJudgment, "
               "findArtifactsFromResource, patchManifest, deleteManifest, bakeManifest (Kustomize), pipeline, "
               "a composite v2 template, stage helper expressions, versions with Rosco"),
    "features": ("S3", "t_concurrency.py, u_triggers.py, v_artifacts.py, w_run_job.py, x_timeouts.py, y_rollouts.py, "
                 "z_auth.py (session 3; helpers in features.py), za_artifact_expressions.py (session 4: "
                 "artifact-expressions/)", "Session 3: limitConcurrent/keepWaitingPipelines queueing, "
                 "declared and webhook triggers, pipeline expectedArtifacts, runJobManifest, stage timeouts and an execution "
                 "window, deployManifest of a Rollout with the Argo Rollouts controller running, anonymous auth. Findings: "
                 "docs/poc-findings/golden-capture-3.md. Not enumerated by the conformance tests"),
    "expressions-stages": ("S2-F", "s_expressions2.py", "Second expression corpus built from the session-2 executions"),
}

PATTERNS = [
    (r"^\d\d-(.+)\.json$", "Gate exchange `{0}`: request (method, path, headers, body) and response (status, headers, body)"),
    (r"^(.+)-polling\.json$", "Derived, slimmed: status-changing polls (1 s interval) of GET /pipelines/{{id}} for `{0}`"),
    (r"^(.+)-final\.json$", "Raw GET /pipelines/{{id}} body at completion for `{0}`"),
    (r"^(.+)-stages\.json$", "Derived: per-stage context/outputs/tasks view of `{0}-final.json`"),
    (r"^(.+)-webhook-requests\.json$", "Raw HTTP requests received by the sink from webhook stages during `{0}`"),
    (r"^(.+)-echo-events\.json$", "Slimmed Echo REST deliveries (all four endpoint configurations) for `{0}`, arrival order"),
    (r"^(.+)-echo-requests\.json$", "Slimmed Echo REST deliveries in the `{0}` window"),
    (r"^orca_.+\.json$", "Complete unmodified Echo delivery example for this event type"),
    (r"^(.+)-echo-log-excerpt\.json$", "Echo log lines about failed deliveries during `{0}`"),
    (r"^(.+)-objects(?:-(.+))?\.yaml$", "`kubectl get -o yaml` of deployed objects after `{0}`"),
    (r"^(\d{3})-t.+\.json$", "Raw GET /pipelines/{{id}} body, snapshot {0} (written whenever any status changed)"),
    (r"^summary-(.+)\.json$", "Derived: per-endpoint event type/order summary of `{0}`"),
    (r"^_exchanges\.json$", "Index of the Gate exchanges in this folder"),
    (r"^corpus\.json$", "Machine-readable expression corpus (expression, context, output, JSON type, errors)"),
    (r"^corpus-gate-evaluateExpression\.json$", "Gate /pipelines/{{id}}/evaluateExpression result for each corpus expression"),
    (r"^(pipeline.*|template.*|manifest.*|artifact-manifest-template)\.(json|yaml)$", "Input sent to Spinnaker: `{0}`"),
    (r"^visibility-timing\.json$", "Measured delay between pipeline save and Gate serving the config"),
    (r"^ghes-requests\.json$", "Requests Clouddriver sent to the GHES emulator (host-side recording proxy)"),
    (r"^before-objects-(.+)\.yaml$", "`kubectl get -o yaml` in namespace `{0}` before the run"),
    (r"^rosco-requests\.json$", "Orca -> Rosco exchanges recorded by the golden/rosco-proxy reverse proxy"),
    (r"^rosco-clouddriver-requests\.json$", "Rosco -> Clouddriver exchanges (artifact fetch) recorded by golden/clouddriver-proxy"),
    (r"^repository-files.*\.json$", "Files pushed to the Gitea kustomize repository and the commit"),
    (r"^child-pipeline\.json$", "Input: the child pipeline config"),
    (r"^(.+)$", "{0}"),
]


def describe(name: str) -> str:
    for pattern, text in PATTERNS:
        m = re.match(pattern, name)
        if m:
            return text.format(*[g or "" for g in m.groups()])
    return name


def main() -> None:
    versions = FIXTURES / "versions" / "pods-image-ids.json"
    images = json.loads(versions.read_text())["pods"] if versions.exists() else []
    lines = [
        "# Spinnaker 1.25.4 golden capture",
        "",
        "Recorded once from a real Spinnaker 1.25.4 (Gate, Orca, Clouddriver, Front50, Echo, Redis, MinIO) in Kind",
        "under Podman on arm64 (amd64 images under emulation). Produced by the scripts in `pocs/golden/`; the",
        "write-up is `docs/poc-findings/golden.md`. Files are raw recordings unless marked *Derived*.",
        "No recording was hand-edited. IDs, timestamps and IPs are as recorded (not normalised).",
        "",
        "## Raw recordings and slimming",
        "",
        "The complete raw recordings (about 335 MB, mostly Echo events that embed the full execution)",
        "are kept outside git, gzip-compressed, at `pocs/golden/out/raw/<same path>.gz` on the capture",
        "machine. This committed set is regenerated from them by `uv run python pocs/golden/slim.py`",
        "(rules in its docstring and in each slimmed file's `_note`):",
        "",
        "- Echo event files keep every request in arrival order with headers and full `details`;",
        "  `bodyText` becomes `bodyTextLength`/`bodyTextSha256`; `content.execution` becomes a summary",
        "  (id, status, trigger parameters, per-stage id/refId/name/type/status/start/end) plus",
        "  `executionSha256`; stage/task `content.context` over 1 KiB becomes its keys plus `contextSha256`.",
        "- `echo/examples/<plain|wrap|flatten>/<type>.json`: one complete unmodified request per event",
        "  type and endpoint configuration (smallest in the reference run and `failures/webhook-500-default`).",
        "- `*-polling.json`: first, last and every status-changing poll, with `pollIndex`.",
        "- `failures/*/run-webhook-requests.json`: only the case's own webhook path(s); other executions",
        "  that were still retrying in the same window are dropped.",
        "",
        "Session 2 (`stages/`, `expressions-stages/`) was slimmed with `slim.py --only stages/",
        "expressions-stages/`, which leaves the first session's files untouched. Extra session-2 rules:",
        "Echo files keep only `/echo/plain/` deliveries (other endpoints are transforms recorded in",
        "session 1) and the execution summary has `stageCount` + `stagesSha256` instead of the stage list;",
        "`stages/pipeline/*/NN-executions-list.json` keep per-execution summaries except",
        "`child-success-wait` (complete).",
        "",
        "Session 4 (`features/artifact-expressions/`) was recorded on native amd64 in plain containers",
        "(`pocs/golden/docker_stack.py`): the same service images (from ghcr.io/aluminous/cloud-backports)",
        "and configuration, RustFS instead of MinIO, and no cluster behind the two Kubernetes accounts.",
        "",
        "To regenerate the raw recordings, re-run the capture (`pocs/golden/run.sh`, see",
        "`pocs/golden/README.md`); new runs differ in ids and timestamps.",
        "",
        "## Service versions",
        "",
        "| Service | Version (BOM 1.25.4) | Image |",
        "|---|---|---|",
        "| Gate | 1.21.0-20210215200018 | us-docker.pkg.dev/spinnaker-community/docker/gate:1.21.0-20210215200018 |",
        "| Orca | 2.19.0-20210209140018 | us-docker.pkg.dev/spinnaker-community/docker/orca:2.19.0-20210209140018 |",
        "| Clouddriver | 7.3.3-20210322155326 | us-docker.pkg.dev/spinnaker-community/docker/clouddriver:7.3.3-20210322155326 |",
        "| Front50 | 0.26.2-20210216140019 | us-docker.pkg.dev/spinnaker-community/docker/front50:0.26.2-20210216140019 |",
        "| Echo | **2.15.0-20201009170017** (BOM says 2.16.0-20210208200018; image no longer published, see write-up) | gcr.io/spinnaker-marketplace/echo:2.15.0-20201009170017 |",
        "| Rosco (session 2 only) | 0.24.0-20210210110018 | us-docker.pkg.dev/spinnaker-community/docker/rosco:0.24.0-20210210110018 (bundled kustomize v3.8.5) |",
        "",
        "",
        "Running image IDs are in `versions/pods-image-ids.json`; configuration in `versions/spinnaker-config.yaml`.",
        "Session 2 (Rosco on, Orca's Rosco and Rosco's Clouddriver calls through recording proxies): `stages/versions/`.",
        "",
    ]
    for top in sorted(p for p in FIXTURES.iterdir() if p.is_dir()):
        letter, script, what = SCENARIOS.get(top.name, ("?", "?", ""))
        files = sorted(f for f in top.rglob("*") if f.is_file())
        lines += [f"## {letter}. `{top.name}/` ({len(files)} files)", "", f"Produced by `pocs/golden/{script}`. {what}.", ""]
        current = None
        for f in files:
            rel = f.relative_to(top)
            parent = str(rel.parent)
            if parent != current:
                current = parent
                if parent != ".":
                    lines += ["", f"### `{top.name}/{parent}/`", ""]
            if "-snapshots" in parent:
                continue
            lines.append(f"- `{rel.name}`: {describe(rel.name)}")
        snaps = sorted({str(f.relative_to(top).parent) for f in files if "-snapshots" in str(f)})
        for s in snaps:
            n = len(list((top / s).iterdir()))
            lines.append(f"- `{s}/` ({n} files): raw GET /pipelines/{{id}} bodies, one per distinct status state")
        lines.append("")
    del images
    (FIXTURES / "README.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
