"""Compatibility report: what in a template or pipeline the emulator can run.

``mockyard spinnaker check <file> [--json]`` and ``POST /__spinnaker/check`` print it. A
template that is not fully supported is still stored (Gate accepts it); triggering it fails
at once with a ``501`` naming the unsupported parts, except for problems confined to stages
that have a ``stageEnabled`` condition (they fail only if such a stage actually starts).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mockyard.spinnaker.expressions import Expressions, ExpressionsUnavailable
from mockyard.spinnaker.stages import StageRegistry
from mockyard.spinnaker.triggers import declared

COMMON_KEYS = frozenset({"refId", "requisiteStageRefIds", "type", "name", "notifications",
                         "stageEnabled", "failPipeline", "continuePipeline",
                         "completeOtherBranchesThenFail", "failOnFailedExpressions",
                         "comments", "sendNotifications", "isNew", "group",
                         "stageTimeoutMs", "overrideTimeout", "markSuccessfulOnTimeout"})
UNSUPPORTED_STAGE_OPTIONS = {
    "restrictExecutionDuringTimeWindow": "execution windows",
    "restrictedExecutionWindow": "execution windows",
    "skipWindowText": "execution windows",
    "manualSkip": "manual skip",
}
UNSUPPORTED_TYPES_NOTE = {
    # Never recorded:
    "scaleManifest": "scaling manifests (no recording)",
    "undoRolloutManifest": "rollback (no recording)",
    "jenkins": "Jenkins stages (no recording)",
}


CONFIG_FAILURE = "config: "
"""Prefix of a failure that comes from the emulator's configuration (``--config``), not from
the pipeline alone."""


@dataclass
class Report:
    name: str
    kind: str
    stages: list[dict[str, Any]] = field(default_factory=list)
    expressions: list[dict[str, Any]] = field(default_factory=list)
    features: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    """Accepted parts that behave differently from a real installation (triggers the
    emulator never fires, notifications it never sends)."""
    failures: list[str] = field(default_factory=list)
    """Parts real Spinnaker 1.25.4 accepts and then fails at runtime (the emulator fails them
    the same way): the pipeline runs, but not to success."""

    @property
    def blocking(self) -> list[str]:
        """Unsupported parts that make a trigger fail at once."""
        out = [f"feature: {f['feature']} ({f['detail']})" for f in self.features
               if not f["supported"]]
        for s in self.stages:
            if not s["supported"] and not s["conditional"]:
                out += [f"stage {s['name']!r} ({s['type']}): {p}" for p in s["problems"]]
        for e in self.expressions:
            if not e["supported"] and not e["conditional"]:
                out += [f"expression {e['expression']!r} in stage {e['stage']!r}: {p}"
                        for p in e["problems"]]
        return out

    @property
    def supported(self) -> bool:
        return (all(s["supported"] for s in self.stages)
                and all(e["supported"] for e in self.expressions)
                and all(f["supported"] for f in self.features))

    def to_json(self) -> dict[str, Any]:
        unsupported = []
        for f in self.features:
            if not f["supported"]:
                unsupported.append(f"feature: {f['feature']} ({f['detail']})")
        for s in self.stages:
            unsupported += [f"stage {s['name']!r} ({s['type']}): {p}" for p in s["problems"]]
        for e in self.expressions:
            unsupported += [f"expression {e['expression']!r} in stage {e['stage']!r}: {p}"
                            for p in e["problems"]]
        return {"name": self.name, "kind": self.kind, "supported": self.supported,
                "ok": self.supported and not self.failures, "unsupported": unsupported,
                "warnings": self.warnings, "failures": self.failures, "notes": self.notes,
                "stages": self.stages, "expressions": self.expressions, "features": self.features}

    def text(self) -> str:
        verdict = ("NOT fully supported" if not self.supported else
                   f"runs, but WILL FAIL ({len(self.failures)} below)" if self.failures else
                   "supported")
        lines = [f"{self.kind} {self.name}: {verdict}"]
        lines.append("stages:")
        for s in self.stages:
            mark = "ok " if s["supported"] else "NO "
            lines.append(f"  {mark} {s['refId']:<12} {s['type']:<20} {s['name']}")
            for p in s["problems"]:
                lines.append(f"        - {p}")
        if self.expressions:
            ok = sum(1 for e in self.expressions if e["supported"])
            lines.append(f"expressions: {ok}/{len(self.expressions)} supported")
            for e in self.expressions:
                if not e["supported"]:
                    lines.append(f"  NO  {e['expression']}  ({e['stage']}): "
                                 + "; ".join(e["problems"]))
        for f in self.features:
            if not f["supported"]:
                lines.append(f"feature NO: {f['feature']}: {f['detail']}")
        for w in self.warnings:
            lines.append(f"warning: {w}")
        for f in self.failures:
            if f.startswith(CONFIG_FAILURE):
                lines.append(f"WILL FAIL (with this configuration): {f[len(CONFIG_FAILURE):]}")
            else:
                lines.append(f"WILL FAIL (in Spinnaker 1.25.4 too): {f}")
        for n in self.notes:
            lines.append(f"note: {n}")
        return "\n".join(lines)


def _feature(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"feature": name, "supported": ok, "detail": detail}


def _ids(entries: Any) -> list[str]:
    return [str(e["id"]) for e in entries or [] if isinstance(e, Mapping) and e.get("id")]


def _artifact_checks(pipeline: Mapping[str, Any], report: Report, accounts: Any) -> None:
    """References the emulator (and Orca/Clouddriver) fail at runtime: expected artifact ids
    nothing declares, and, with the configuration's ``accounts``, artifact accounts that are
    not configured."""
    stages = [s for s in pipeline.get("stages") or [] if isinstance(s, Mapping)]
    declared = set(_ids(pipeline.get("expectedArtifacts")))
    for stage in stages:
        declared.update(_ids(stage.get("expectedArtifacts")))
    top = {str(e["id"]): e for e in pipeline.get("expectedArtifacts") or []
           if isinstance(e, Mapping) and e.get("id")}
    where = "config/spinnaker/artifacts.yaml"

    def known(name: Any) -> bool:
        return accounts is None or not name or accounts.artifact(str(name)) is not None

    for stage in stages:
        sname = str(stage.get("name") or stage.get("refId") or "?")
        label = f"stage {sname!r} ({stage.get('type')})"
        refs: list[tuple[str, str, str]] = []
        if stage.get("manifestArtifactId"):
            refs.append(("manifestArtifactId", str(stage["manifestArtifactId"]),
                         "No manifest artifact was specified."))
        for aid in stage.get("requiredArtifactIds") or []:
            refs.append(("requiredArtifactIds", str(aid),
                         f"No artifact with id {aid} could be found in the pipeline context."))
        for entry in stage.get("requiredArtifacts") or []:
            if isinstance(entry, Mapping) and entry.get("expectedArtifactId"):
                aid = str(entry["expectedArtifactId"])
                refs.append(("requiredArtifacts", aid, f"No artifact with id {aid} could be "
                             "found in the pipeline context."))
        holder = stage.get("inputArtifact")
        if isinstance(holder, Mapping) and holder.get("id") and not holder.get("artifact"):
            refs.append(("inputArtifact.id", str(holder["id"]),
                         f"Input artifact (id: {holder['id']}, account: {holder.get('account')})"
                         " could not be found in execution"))
        if stage.get("consumeArtifactId"):
            refs.append(("consumeArtifactId", str(stage["consumeArtifactId"]),
                         "no bound artifact"))
        for key, aid, failure in refs:
            if aid not in declared:
                report.failures.append(f"{label}: {key} {aid!r} names no expected artifact "
                                       "(neither the pipeline's nor a stage's expectedArtifacts"
                                       f" declares it): the stage fails `{failure}`")
        art = stage.get("manifestArtifact")
        art = art if isinstance(art, Mapping) else {}
        fetches = stage.get("source") == "artifact" or bool(art)
        name = stage.get("manifestArtifactAccount") or art.get("artifactAccount")
        if fetches and not known(name):
            report.failures.append(f"{CONFIG_FAILURE}{label}: artifact account {name!r} is "
                                   "not configured "
                                   f"({where}): the stage fails `No artifact account found "
                                   "for Artifact(...)`")
        if isinstance(holder, Mapping) and not known(holder.get("account")):
            report.warnings.append(f"{label}: artifact account {holder.get('account')!r} is not "
                                   f"configured ({where}): the repository is cloned without "
                                   "credentials (a private one fails)")
        aid = str(stage.get("manifestArtifactId") or "")
        if fetches and aid in top and not stage.get("manifestArtifactAccount"):
            default = top[aid].get("defaultArtifact")
            if not (isinstance(default, Mapping) and default.get("artifactAccount")):
                report.warnings.append(
                    f"{label}: no manifestArtifactAccount: the artifact bound to {aid!r} (the "
                    "trigger's, or the default) must carry artifactAccount, else the stage "
                    "fails `No manifest artifact account was specified.` (Orca "
                    "ManifestEvaluator)")
    for e in top.values():
        default = e.get("defaultArtifact")
        if e.get("useDefaultArtifact") and isinstance(default, Mapping) and \
                not known(default.get("artifactAccount")):
            report.warnings.append(f"expected artifact {e['id']!r}: the default artifact's "
                                   f"account {default['artifactAccount']!r} is not configured "
                                   f"({where}): fetching it fails")


def check_pipeline(pipeline: Mapping[str, Any], registry: StageRegistry,
                   expressions: Expressions, *, name: str | None = None,
                   kind: str = "pipeline", application: str | None = None,
                   accounts: Any = None) -> Report:
    """``pipeline`` is a pipeline config (stages inline) or a template's ``pipeline``;
    ``accounts`` (``config.Accounts``): also check the artifact accounts it names."""
    report = Report(str(name or pipeline.get("name") or pipeline.get("id") or "?"), kind)
    _artifact_checks(pipeline, report, accounts)
    app = str(application or pipeline.get("application") or "*")
    pname = str(pipeline.get("name") or "*")
    for t in declared(pipeline):
        report.notes.append(f"trigger {t['trigger']} ({t['type']}): {t['note']}")
    if pipeline.get("notifications"):
        report.notes.append("notifications: accepted, never sent (no Slack/email/... senders; "
                            "the Echo REST events carry the same pipeline and stage events)")
    for e in pipeline.get("expectedArtifacts") or []:
        if not isinstance(e, Mapping):
            continue
        fallback = []
        if e.get("usePriorArtifact"):
            fallback.append("a prior execution's artifact")
        if e.get("useDefaultArtifact"):
            fallback.append("its default artifact")
        report.notes.append(f"expected artifact {e.get('id')!r}: bound at trigger time to a "
                            "trigger artifact matching "
                            + json.dumps(e.get("matchArtifact") or {}, sort_keys=True)
                            + (", else " + " or ".join(fallback) if fallback else "")
                            + "; unbound -> the execution fails at startup (Gate 400)")
    if pipeline.get("exclude"):
        report.features.append(_feature("exclude", False, "template stage exclusion has no "
                                        "recording"))
    for stage in pipeline.get("stages") or []:
        if not isinstance(stage, Mapping):
            continue
        stype = str(stage.get("type") or "")
        sname = str(stage.get("name") or stage.get("refId") or "?")
        problems: list[str] = []
        impl = registry.get(stype)
        override = registry.has_override(app, pname, sname)
        if override:
            pass
        elif impl is None:
            note = UNSUPPORTED_TYPES_NOTE.get(stype, "no implementation")
            problems.append(f"stage type {stype!r} is not supported ({note}); add a plugin "
                            "under config/spinnaker/plugins/")
        else:
            problems += impl.check(stage)
            report.failures += [f"stage {sname!r} ({stype}): {f}"
                                for f in impl.predicted_failures(stage)]
            if stage.get("requiredArtifactIds") or stage.get("requiredArtifacts"):
                report.notes.append(
                    f"stage {sname!r}: required artifacts are swapped in by Clouddriver's "
                    "replacers only (docker images into Deployment, ReplicaSet, StatefulSet, "
                    "DaemonSet, Job, CronJob and Pod containers; never into a Rollout or "
                    "another custom resource); one bound nowhere fails the deploy")
            for key, what in UNSUPPORTED_STAGE_OPTIONS.items():
                if stage.get(key) not in (None, False, "", [], {}):
                    problems.append(f"{key} ({what}) is not supported")
            if impl.supported_keys is not None:
                unknown = sorted(set(stage) - set(impl.supported_keys) - COMMON_KEYS
                                 - set(UNSUPPORTED_STAGE_OPTIONS))
                if unknown:
                    report.warnings.append(f"stage {sname!r}: option(s) {', '.join(unknown)} "
                                           "are ignored by the emulator")
        conditional = isinstance(stage.get("stageEnabled"), Mapping)
        report.stages.append({"refId": stage.get("refId"), "name": sname, "type": stype,
                              "supported": not problems, "problems": problems,
                              "conditional": conditional, "plugin": override})
        try:
            found = expressions.find(dict(stage))
        except ExpressionsUnavailable as exc:
            report.warnings.append(f"stage {sname!r}: expressions not checked ({exc})")
            continue
        if impl is not None and not override:
            found = list(found) + [e for e in impl.implicit_expressions(stage)
                                   if e not in found]
        for expr in found:
            try:
                reasons = expressions.unsupported(expr)
            except ExpressionsUnavailable as exc:
                reasons = []
                report.warnings.append(f"expression {expr!r} not checked ({exc})")
            report.expressions.append({"expression": expr, "stage": sname,
                                       "supported": not reasons, "problems": reasons,
                                       "conditional": conditional})
    return report


def check_document(doc: Mapping[str, Any], registry: StageRegistry,
                   expressions: Expressions, *, accounts: Any = None) -> Report:
    """A v2 template (``schema: v2`` with ``pipeline``) or a pipeline config."""
    if isinstance(doc.get("pipeline"), Mapping) and doc.get("id"):
        report = check_pipeline(doc["pipeline"], registry, expressions,
                                name=str(doc.get("id")), kind="template", accounts=accounts)
        return report
    return check_pipeline(doc, registry, expressions, accounts=accounts)
