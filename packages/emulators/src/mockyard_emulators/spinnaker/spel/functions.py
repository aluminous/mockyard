"""Helper functions Orca registers in the SpEL context (kork + orca-core providers).

Sources (orca ``version-2.19.0``, kork ``v7.99.1``): ``ExpressionsSupport``
(``JsonExpressionFunctionProvider``, ``StringExpressionFunctionProvider``),
``StageExpressionFunctionProvider``, ``UrlExpressionFunctionProvider``,
``DeployedServerGroupsExpressionFunctionProvider``,
``ManifestLabelValueExpressionFunctionProvider``,
``ArtifactExpressionFunctionProvider``, orca-front50 ``PipelineExpressionFunctionProvider``.

Functions whose first Java parameter is ``PipelineExecution`` are "execution aware": Orca
rewrites ``#stage('x')`` to ``#stage( #root.execution, 'x')`` before parsing, so they receive
whatever ``execution`` is in the root object.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any

import yaml

from mockyard_emulators.spinnaker.spel.beans import ExecutionView, artifact_bean, view_of
from mockyard_emulators.spinnaker.spel.errors import CCE, IAE, NFE, NPE, JavaThrowable, Unsupported
from mockyard_emulators.spinnaker.spel.evaluator import FunctionSpec, HelperError
from mockyard_emulators.spinnaker.spel.javatypes import (
    Bean,
    JClass,
    JEntry,
    JEnum,
    JFloat,
    JHashMap,
    from_json,
)
from mockyard_emulators.spinnaker.spel.render import (
    double_to_string,
    float_to_string,
    java_to_string,
    parse_int,
    parse_java_double,
)

#: ``fetcher(url) -> text``; raise any exception for a failed download.
Fetcher = Callable[[str], str]
#: ``pipeline_lookup(application, pipeline_name) -> pipeline id or None``.
PipelineLookup = Callable[[str, str], "str | None"]

# --------------------------------------------------------------------------- JSON (Jackson)


def _json_string(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def jackson_dumps(v: Any) -> str:
    """``new ObjectMapper().writeValueAsString(v)`` (compact; Java number formatting)."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, JFloat):
        f = float(v)
        return _non_finite(f) or float_to_string(f)
    if isinstance(v, float):
        return _non_finite(v) or double_to_string(v)
    if isinstance(v, int):
        return str(int(v))
    if isinstance(v, str):
        return _json_string(str(v))
    if isinstance(v, Mapping):
        return (
            "{"
            + ",".join(
                f"{_json_string(java_to_string(k))}:{jackson_dumps(x)}" for k, x in v.items()
            )
            + "}"
        )
    if isinstance(v, list | tuple):
        return "[" + ",".join(jackson_dumps(x) for x in v) + "]"
    if isinstance(v, JEnum):
        return _json_string(v.name)
    if isinstance(v, JClass):
        return _json_string(v.name)
    if isinstance(v, JEntry):
        return "{" + f"{_json_string(java_to_string(v.key))}:{jackson_dumps(v.value)}" + "}"
    if isinstance(v, Bean):
        return jackson_dumps(v.plain() if v.plain is not None else {})
    raise Unsupported(f"JSON serialisation of {type(v).__name__}")


def _non_finite(f: float) -> str | None:
    if f != f:
        return '"NaN"'
    if math.isinf(f):
        return '"Infinity"' if f > 0 else '"-Infinity"'
    return None


def _reject_constant(name: str) -> Any:
    raise ValueError(f"Non-standard token '{name}'")


def jackson_loads(text: str) -> Any:
    """``mapper.readValue(text, Map/List)`` with Jackson number typing (Integer/Long/Double)."""
    return _type_json(json.loads(text, parse_constant=_reject_constant))


def _type_json(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _type_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_type_json(x) for x in v]
    return from_json(v)


# --------------------------------------------------------------------------- kork functions


def to_json(o: Any) -> str:
    try:
        converted = jackson_dumps(o)
        if "${" in converted:
            raise HelperError("result for toJson cannot contain an expression")
        return converted
    except JavaThrowable as e:
        raise HelperError(f"#toJson({java_to_string(o)}) failed", e) from None


def to_int(s: str | None) -> int:
    return parse_int(s)  # type: ignore[arg-type]


def to_float(s: str | None) -> JFloat:
    if s is None:
        raise JavaThrowable(NPE, None)
    try:
        return JFloat(parse_java_double(s))
    except ValueError:
        raise JavaThrowable(NFE, f'For input string: "{s}"') from None


def to_boolean(s: str | None) -> bool:
    return s is not None and s.lower() == "true"


def to_base64(s: str | None) -> str:
    if s is None:
        raise JavaThrowable(NPE, None)
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def from_base64(s: str | None) -> str:
    if s is None:
        raise JavaThrowable(NPE, None)
    try:
        data = base64.b64decode(s.encode("latin-1"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as e:
        raise JavaThrowable(IAE, str(e)) from None
    return data.decode("utf-8", errors="replace")


def alphanumerical(s: str | None) -> str:
    if s is None:
        raise JavaThrowable(NPE, None)
    return re.sub(r"[^A-Za-z0-9]", "", s)


# --------------------------------------------------------------------------- URL functions


def read_json(text: str | None) -> Any:
    try:
        if text is None:
            raise JavaThrowable(NPE, None)
        value = jackson_loads(text)
        if text.startswith("["):
            if not isinstance(value, list):
                raise JavaThrowable(
                    "com.fasterxml.jackson.databind.exc.MismatchedInputException",
                    "Cannot deserialize instance of `java.util.ArrayList` out of "
                    "START_OBJECT token",
                )
        elif not isinstance(value, dict):
            raise JavaThrowable(
                "com.fasterxml.jackson.databind.exc.MismatchedInputException",
                "Cannot deserialize instance of `java.util.LinkedHashMap` out of "
                "VALUE_NUMBER_INT token"
                if isinstance(value, int)
                else "Cannot deserialize instance of `java.util.LinkedHashMap`",
            )
        return value
    except JavaThrowable as e:
        raise HelperError(f"#readJson({text}) failed", e) from None
    except ValueError as e:
        cause = JavaThrowable("com.fasterxml.jackson.core.JsonParseException", str(e))
        raise HelperError(f"#readJson({text}) failed", cause) from None


def _yaml_value(v: Any) -> Any:
    if isinstance(v, dict):
        return {(k if isinstance(k, str) else k): _yaml_value(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_yaml_value(x) for x in v]
    if isinstance(v, bool | str | int | float) or v is None:
        return from_json(v)
    raise Unsupported(
        f"YAML value of type {type(v).__name__} (SnakeYAML would build a Java object)"
    )


def read_yaml(text: str | None) -> Any:
    try:
        if text is None:
            raise JavaThrowable(NPE, None)
        return _yaml_value(yaml.safe_load(text))
    except yaml.YAMLError as e:
        cause = JavaThrowable("org.yaml.snakeyaml.error.YAMLException", str(e))
        raise HelperError(f"#readYaml({text}) failed", cause) from None
    except JavaThrowable as e:
        raise HelperError(f"#readYaml({text}) failed", e) from None


def read_all_yaml(text: str | None) -> list[Any]:
    try:
        if text is None:
            raise JavaThrowable(NPE, None)
        return [_yaml_value(d) for d in yaml.safe_load_all(text)]
    except yaml.YAMLError as e:
        cause = JavaThrowable("org.yaml.snakeyaml.error.YAMLException", str(e))
        raise HelperError(f"#readAllYaml({text}) failed", cause) from None
    except JavaThrowable as e:
        raise HelperError(f"#readAllYaml({text}) failed", e) from None


def read_properties(text: str) -> JHashMap:
    """``java.util.Properties.load`` (common subset: ``=``/``:``/space separators, comments,
    line continuations, backslash escapes)."""
    out = JHashMap()
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        line = raw.lstrip(" \t\f") if not buf else raw.lstrip(" \t\f")
        if not buf and (not line or line[0] in "#!"):
            continue
        trailing = len(line) - len(line.rstrip("\\"))
        if trailing % 2 == 1:
            buf += line[:-1]
            continue
        logical.append(buf + line)
        buf = ""
    if buf:
        logical.append(buf)
    for line in logical:
        key, i = [], 0
        while i < len(line):
            ch = line[i]
            if ch == "\\" and i + 1 < len(line):
                key.append(_unescape(line[i + 1]))
                i += 2
                continue
            if ch in "=: \t\f":
                break
            key.append(ch)
            i += 1
        while i < len(line) and line[i] in " \t\f":
            i += 1
        if i < len(line) and line[i] in "=:":
            i += 1
        while i < len(line) and line[i] in " \t\f":
            i += 1
        value = re.sub(r"\\(.)", lambda m: _unescape(m.group(1)), line[i:])
        out["".join(key)] = value
    return out


def _unescape(ch: str) -> str:
    return {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(ch, ch)


class UrlFunctions:
    def __init__(self, fetcher: Fetcher | None) -> None:
        self.fetcher = fetcher

    def from_url(self, url: str | None) -> str:
        if self.fetcher is None:
            raise Unsupported(
                "#fromUrl/#jsonFromUrl/#yamlFromUrl/#propertiesFromUrl need a fetcher"
            )
        try:
            if url is None:
                raise JavaThrowable(NPE, None)
            return self.fetcher(url)
        except Unsupported:
            raise
        except JavaThrowable as e:
            raise HelperError(f"#from({url}) failed", e) from None
        except Exception as e:  # noqa: BLE001 - any fetch failure becomes Orca's wrapper
            raise HelperError(
                f"#from({url}) failed", JavaThrowable("java.io.IOException", str(e))
            ) from None

    def json_from_url(self, url: str | None) -> Any:
        return read_json(self.from_url(url))

    def yaml_from_url(self, url: str | None) -> Any:
        return read_yaml(self.from_url(url))

    def properties_from_url(self, url: str | None) -> JHashMap:
        try:
            return read_properties(self.from_url(url))
        except JavaThrowable as e:
            raise HelperError(f"#propertiesFromUrl({url}) failed", e) from None


# --------------------------------------------------------------------------- stage functions


def _require(execution: Bean | None) -> ExecutionView:
    if execution is None:
        raise JavaThrowable(NPE, None)
    return view_of(execution)


def _exec_id(execution: Bean) -> Any:
    return execution.getters["id"]()


def _fmt(v: Any) -> str:
    return "null" if v is None else str(v)


def stage(execution: Bean | None, id_or_name: str | None) -> Bean:
    view = _require(execution)
    for s in view.execution.get("stages") or []:
        if id_or_name is not None and (s.get("name") == id_or_name or s.get("id") == id_or_name):
            return view.stage_bean(s)
    raise HelperError(
        f"Unable to locate [{_fmt(id_or_name)}] using #stage({_fmt(id_or_name)}) in execution "
        f"{_fmt(_exec_id(execution))}"  # type: ignore[arg-type]
    )


def stage_by_ref_id(execution: Bean | None, ref_id: str | None) -> Bean:
    view = _require(execution)
    if ref_id is None:
        raise HelperError(
            f"Stage refId must not be null in #stageByRefId in execution "
            f"{_fmt(_exec_id(execution))}"  # type: ignore[arg-type]
        )
    for s in view.execution.get("stages") or []:
        if s.get("refId") == ref_id:
            return view.stage_bean(s)
    raise HelperError(
        f"Unable to locate [{ref_id}] using #stageByRefId({ref_id}) in execution "
        f"{_fmt(_exec_id(execution))}"  # type: ignore[arg-type]
    )


def stage_exists(execution: Bean | None, id_or_name: str | None) -> bool:
    view = _require(execution)
    return any(
        id_or_name is not None and (s.get("name") == id_or_name or s.get("id") == id_or_name)
        for s in view.execution.get("stages") or []
    )


def judgment(execution: Bean | None, id_or_name: str | None) -> Any:
    view = _require(execution)
    for s in view.execution.get("stages") or []:
        ctx = s.get("context")
        if (
            id_or_name is not None
            and s.get("name") == id_or_name
            and ctx is not None
            and s.get("type") == "manualJudgment"
            and ctx.get("judgmentInput") is not None
        ):
            value = ctx.get("judgmentInput")
            if not isinstance(value, str):
                raise JavaThrowable(
                    CCE, f"class {type(value).__name__} cannot be cast to class java.lang.String"
                )
            return value
    raise HelperError(
        f"Unable to locate manual Judgment stage [{_fmt(id_or_name)}] using "
        f"#judgment({_fmt(id_or_name)}) in execution {_fmt(_exec_id(execution))}. "  # type: ignore[arg-type]
        "Stage doesn't exist or doesn't contain judgmentInput in its context "
    )


def cf_service_key(execution: Bean | None, id_or_name: str | None) -> dict[str, Any]:
    """Orca ``CloudFoundryServiceKeyExpressionFunctionProvider.cfServiceKey``: the service
    key a ``createServiceKey`` stage produced, else an empty map
    (expressions-stages/corpus.json: ``{}`` for a deployManifest stage). The lookup inside a
    matching stage (first ``kato.tasks[].resultObjects[].serviceKey``) is assumed."""
    view = _require(execution)
    for s in view.execution.get("stages") or []:
        if s.get("type") != "createServiceKey" or id_or_name not in (s.get("name"), s.get("id")):
            continue
        details: dict[str, Any] = JHashMap({})
        for task in (s.get("context") or {}).get("kato.tasks") or []:
            for result in (task or {}).get("resultObjects") or []:
                key = (result or {}).get("serviceKey")
                if isinstance(key, Mapping):
                    details.update(key)
                    return details
        return details
    return {}


def make_current_stage(current: Mapping[str, Any] | None) -> Callable[[Bean | None], Bean]:
    def current_stage(execution: Bean | None) -> Bean:
        if current is None:
            raise HelperError("An execution context is required for this function")
        view = _require(execution)
        sid = str(current.get("id", ""))
        for s in view.execution.get("stages") or []:
            if str(s.get("id", "")).lower() == sid.lower():
                return view.stage_bean(s)
        raise HelperError(f"No stage found with id '{sid}'")

    return current_stage


_DEPLOY_STAGE_TYPES = ("deploy", "createServerGroup", "cloneServerGroup", "rollingPush")


def deployed_server_groups(execution: Bean | None, ids: list[str | None]) -> list[dict[str, Any]]:
    view = _require(execution)
    out: list[dict[str, Any]] = []
    for s in view.execution.get("stages") or []:
        ctx = s.get("context") or {}
        if not (
            s.get("type") in _DEPLOY_STAGE_TYPES
            and "deploy.server.groups" in ctx
            and s.get("status") == "SUCCEEDED"
        ):
            continue
        if ids and s.get("name") not in ids and s.get("id") not in ids:
            continue
        region = ctx.get("region")
        if region is None and isinstance(ctx.get("availabilityZones"), Mapping):
            zones = ctx["availabilityZones"]
            region = next(iter(zones), None)
        if region is None:
            continue
        details: dict[str, Any] = JHashMap(
            {
                "account": ctx.get("account"),
                "capacity": ctx.get("capacity"),
                "parentStage": ctx.get("parentStage"),
                "region": region,
            }
        )
        for d in ctx.get("deploymentDetails") or []:
            if isinstance(d, Mapping) and d.get("region") == region:
                details.update(d)
        groups = (ctx.get("deploy.server.groups") or {}).get(region)
        if groups:
            details["serverGroup"] = groups[0]
        deployments: list[Any] = []
        for task in ctx.get("kato.tasks") or []:
            for result in (task or {}).get("resultObjects") or []:
                deployments.extend((result or {}).get("deployments") or [])
        details["deployments"] = deployments
        out.append(details)
    return out


def manifest_label_value(
    execution: Bean | None, stage_name: str | None, kind: str | None, label_key: str | None
) -> Any:
    if kind not in ("Deployment", "ReplicaSet"):
        raise JavaThrowable(
            IAE, "Only Deployments and ReplicaSets are valid kinds for this function"
        )
    if label_key is None:
        raise JavaThrowable(IAE, "A labelKey is required for this function")
    view = _require(execution)
    found = None
    for s in view.execution.get("stages") or []:
        if (
            s.get("name") == stage_name
            and s.get("type") == "deployManifest"
            and (s.get("status") == "SUCCEEDED")
        ):
            found = s
            break
    if found is None:
        raise HelperError("A valid Deploy Manifest stage name is required for this function")
    manifests = (found.get("context") or {}).get("manifests")
    if not manifests:
        raise HelperError("No manifest could be found in the context of the specified stage")
    manifest = next(
        (m for m in manifests if isinstance(m, Mapping) and m.get("kind") == kind), None
    )
    if manifest is None:
        raise HelperError(
            f"No manifest of kind {kind} could be found on the context of the specified stage"
        )
    node: Any = manifest
    for part in ("spec", "template", "metadata", "labels", *label_key.split(".")):
        if not isinstance(node, Mapping) or part not in node:
            raise HelperError(
                "No label of specified key found on matching manifest spec.template.metadata.labels"
            )
        node = node[part]
    return node


def _resolved_artifact(execution: Bean | None, key: str | None, field: str) -> Bean:
    view = _require(execution)
    trigger = view.execution.get("trigger") or {}
    for ea in trigger.get("resolvedExpectedArtifacts") or []:
        bound = (ea or {}).get("boundArtifact")
        if bound is not None:
            if key is None:
                raise JavaThrowable(NPE, None)
            if key == bound.get(field):
                bean = artifact_bean(bound)
                assert bean is not None
                return bean
    raise HelperError(
        f"Unable to locate resolved artifact {_fmt(key)} in trigger execution "
        f"{_fmt(_exec_id(execution))}."  # type: ignore[arg-type]
    )


def resolved_artifacts(execution: Bean | None) -> list[Any]:
    view = _require(execution)
    out: list[Any] = []
    for s in view.execution.get("stages") or []:
        out.extend((s.get("outputs") or {}).get("artifacts") or [])
    return out


def _pipeline_functions(lookup: PipelineLookup | None) -> dict[str, Callable[..., Any]]:
    def need() -> PipelineLookup:
        if lookup is None:
            raise Unsupported("#pipelineId* needs a pipeline lookup (Front50)")
        return lookup

    def pipeline_id(execution: Bean | None, name: str | None) -> Any:
        fn = need()
        if not name:
            raise HelperError("pipelineName must be specified for function #pipelineId")
        app = _require(execution).execution.get("application")
        pid = fn(app, name)
        if pid is None:
            raise HelperError(
                f"Pipeline with name '{name}' could not be found on application {app}"
            )
        return pid

    def pipeline_id_or_null(execution: Bean | None, name: str | None) -> Any:
        fn = need()
        if not name:
            raise HelperError("pipelineName must be specified for function #pipelineIdOrNull")
        return fn(_require(execution).execution.get("application"), name)

    def pipeline_id_in_application(
        execution: Bean | None, name: str | None, app: str | None
    ) -> Any:
        fn = need()
        if not name:
            raise HelperError(
                "pipelineName must be specified for function #pipelineIdInApplication"
            )
        if not app:
            raise HelperError(
                "applicationName must be specified for function #pipelineIdInApplication"
            )
        return fn(app, name)

    return {
        "pipelineId": pipeline_id,
        "pipelineIdOrNull": pipeline_id_or_null,
        "pipelineIdInApplication": pipeline_id_in_application,
    }


URL_FUNCTIONS = ("fromUrl", "jsonFromUrl", "yamlFromUrl", "propertiesFromUrl")


def function_specs(
    current_stage: Mapping[str, Any] | None = None,
    *,
    fetcher: Fetcher | None = None,
    pipeline_lookup: PipelineLookup | None = None,
) -> dict[str, FunctionSpec]:
    """Every helper function Orca 2.19 registers, keyed by name."""
    url = UrlFunctions(fetcher)
    pipe = _pipeline_functions(pipeline_lookup)
    s, o, e = "String", "Object", "PipelineExecution"
    specs = [
        FunctionSpec("toJson", (o,), to_json),
        FunctionSpec("toInt", (s,), to_int),
        FunctionSpec("toFloat", (s,), to_float),
        FunctionSpec("toBoolean", (s,), to_boolean),
        FunctionSpec("toBase64", (s,), to_base64),
        FunctionSpec("fromBase64", (s,), from_base64),
        FunctionSpec("alphanumerical", (s,), alphanumerical),
        FunctionSpec("fromUrl", (s,), url.from_url),
        FunctionSpec("jsonFromUrl", (s,), url.json_from_url),
        FunctionSpec("yamlFromUrl", (s,), url.yaml_from_url),
        FunctionSpec("propertiesFromUrl", (s,), url.properties_from_url),
        FunctionSpec("readJson", (s,), read_json),
        FunctionSpec("readYaml", (s,), read_yaml),
        FunctionSpec("readAllYaml", (s,), read_all_yaml),
        FunctionSpec("currentStage", (e,), make_current_stage(current_stage)),
        FunctionSpec("stageByRefId", (e, s), stage_by_ref_id),
        FunctionSpec("stage", (e, s), stage),
        FunctionSpec("stageExists", (e, s), stage_exists),
        FunctionSpec("judgment", (e, s), judgment),
        FunctionSpec("judgement", (e, s), judgment),
        FunctionSpec("deployedServerGroups", (e, s), deployed_server_groups, varargs=True),
        FunctionSpec("manifestLabelValue", (e, s, s, s), manifest_label_value),
        FunctionSpec("cfServiceKey", (e, s), cf_service_key),
        FunctionSpec(
            "triggerResolvedArtifact", (e, s), lambda ex, n: _resolved_artifact(ex, n, "name")
        ),
        FunctionSpec(
            "triggerResolvedArtifactByType", (e, s), lambda ex, t: _resolved_artifact(ex, t, "type")
        ),
        FunctionSpec("resolvedArtifacts", (e,), resolved_artifacts),
        FunctionSpec("pipelineId", (e, s), pipe["pipelineId"]),
        FunctionSpec("pipelineIdOrNull", (e, s), pipe["pipelineIdOrNull"]),
        FunctionSpec("pipelineIdInApplication", (e, s, s), pipe["pipelineIdInApplication"]),
    ]
    return {spec.name: spec for spec in specs}


#: Names Orca treats as execution aware (first parameter PipelineExecution).
EXECUTION_AWARE = tuple(
    n for n, sp in function_specs().items() if sp.params[:1] == ("PipelineExecution",)
)
KNOWN_FUNCTIONS = tuple(function_specs())

__all__ = [
    "EXECUTION_AWARE",
    "KNOWN_FUNCTIONS",
    "URL_FUNCTIONS",
    "Fetcher",
    "PipelineLookup",
    "function_specs",
    "jackson_dumps",
    "jackson_loads",
    "read_properties",
]
