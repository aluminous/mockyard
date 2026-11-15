"""Scenario F: SpEL expression corpus.

Executions with evaluateVariables stages (one expression per variable), expressions in a
webhook payload/headers and other stage fields, a templated pipeline (plan-time
templateVariables vs runtime expressions) and failOnFailedExpressions on/off.
Also evaluates every core expression through Gate's /pipelines/{id}/evaluateExpression.

Writes fixtures/spinnaker/1.25.4/expressions/ including corpus.json (machine-readable).
Run: uv run python pocs/golden/f_expressions.py
"""

from __future__ import annotations

import json
import time

import common
from common import APP, manual_trigger, plain_pipeline
from lib import SINK_SVC, session

PARAMS = {"x": "42", "name": "Golden App", "flag": "true", "csv": "a,b,c", "ratio": "2.5", "empty": ""}
TRIGGER_EXTRA = {"payload": {"k": "v", "n": 3, "list": [1, 2], "flag": True}, "customField": "custom"}
FROM_URL = f"{SINK_SVC}/hook/fromurl"

# (key, expression, context description)
CORE: list[tuple[str, str, str]] = [
    ("p_x", "${parameters.x}", "trigger parameter, dot access"),
    ("p_x_bracket", "${parameters['x']}", "trigger parameter, bracket access"),
    ("p_name", "${parameters.name}", "parameter with a space"),
    ("p_missing", "${parameters.nope}", "missing parameter key"),
    ("p_whitespace", "${   parameters.x   }", "whitespace inside delimiters"),
    ("trig_type", "${trigger.type}", "trigger field"),
    ("trig_user", "${trigger.user}", "trigger user"),
    ("trig_params_x", "${trigger.parameters.x}", "trigger.parameters"),
    ("trig_payload", "${trigger.payload}", "custom map field on a manual trigger"),
    ("trig_payload_n", "${trigger.payload.n}", "number inside custom trigger map"),
    ("trig_payload_list", "${trigger.payload.list}", "list inside custom trigger map"),
    ("trig_custom", "${trigger.customField}", "custom string field on trigger"),
    ("trig_custom_bracket", "${trigger['customField']}", "custom trigger field, bracket"),
    ("exec_id", "${execution.id}", "execution id"),
    ("exec_app", "${execution.application}", "execution application"),
    ("exec_name", "${execution.name}", "execution (pipeline) name"),
    ("exec_status", "${execution.status}", "execution status while running"),
    ("exec_type", "${execution.type}", "execution type"),
    ("exec_bracket", "${execution['application']}", "execution bracket access"),
    ("exec_stage_count", "${execution.stages.size()}", "method call on execution stages"),
    ("exec_trigger_user", "${execution.trigger.user}", "execution.trigger"),
    ("exec_params", "${execution.trigger.parameters}", "map of parameters (whole-string)"),
    ("int_literal", "${42}", "int literal"),
    ("float_literal", "${2.5}", "float literal"),
    ("bool_literal", "${true}", "boolean literal"),
    ("string_literal", "${'hi'}", "string literal"),
    ("null_literal", "${null}", "null literal"),
    ("list_literal", "${ {1,2,3} }", "inline list"),
    ("map_literal", "${ {'a':1,'b':'two'} }", "inline map"),
    ("toInt", "${#toInt(parameters.x)}", "#toInt"),
    ("toInt_plus", "${#toInt(parameters.x) + 1}", "#toInt arithmetic"),
    ("toInt_bad", "${#toInt('abc')}", "#toInt on non-number"),
    ("toFloat", "${#toFloat(parameters.ratio)}", "#toFloat"),
    ("toFloat_mul", "${#toFloat(parameters.ratio) * 2}", "#toFloat arithmetic"),
    ("toBoolean", "${#toBoolean(parameters.flag)}", "#toBoolean true"),
    ("toBoolean_other", "${#toBoolean('nope')}", "#toBoolean non-boolean string"),
    ("toJson_map", "${#toJson(trigger.payload)}", "#toJson of map"),
    ("toJson_params", "${#toJson(parameters)}", "#toJson of parameters"),
    ("toJson_list", "${#toJson({1,2})}", "#toJson of list"),
    ("toJson_string", "${#toJson('s')}", "#toJson of string"),
    ("readJson", "${#readJson('{\"a\":1,\"b\":[true,null]}')}", "#readJson"),
    ("fromUrl", f"${{#fromUrl('{FROM_URL}')}}", "#fromUrl against the sink"),
    ("jsonFromUrl", f"${{#jsonFromUrl('{FROM_URL}')}}", "#jsonFromUrl against the sink"),
    ("toBase64", "${#toBase64('hello')}", "#toBase64"),
    ("fromBase64", "${#fromBase64('aGVsbG8=')}", "#fromBase64"),
    ("alphanumerical", "${#alphanumerical(parameters.name)}", "#alphanumerical"),
    ("judgment_missing", "${#judgment('Manual Judgment')}", "#judgment with no such stage"),
    ("judgment_alias", "${#judgement('Manual Judgment')}", "#judgement alias, no such stage"),
    ("stage_missing", "${#stage('No such stage').name}", "#stage with unknown name"),
    ("mixed_text", "release-${parameters.x}-final", "text + expression"),
    ("two_exprs", "${parameters.name}/${parameters.x}", "two expressions in one string"),
    ("concat_op", "${parameters.name + '-' + parameters.x}", "string concatenation operator"),
    ("concat_int", "${'n' + 42}", "string + int"),
    ("int_plus_string", "${1 + '2'}", "int + string"),
    ("mixed_bool", "flag is ${true}", "boolean inside mixed string"),
    ("mixed_list", "list is ${ {1,2} }", "list inside mixed string"),
    ("mixed_map", "map is ${ {'a':1,'b':'two'} }", "map inside mixed string"),
    ("mixed_null", "value is ${null}", "null inside mixed string"),
    ("mixed_float", "ratio ${2.5}", "float inside mixed string"),
    ("mixed_double_calc", "half ${7 / 2.0}", "computed double inside mixed string"),
    ("mixed_trigger_map", "payload=${trigger.payload}", "map from context inside mixed string"),
    ("ternary", "${parameters.flag == 'true' ? 'yes' : 'no'}", "ternary"),
    ("ternary_types", "${parameters.flag == 'true' ? 1 : 'no'}", "ternary returning int"),
    ("elvis_missing", "${parameters.nope ?: 'fallback'}", "Elvis on missing"),
    ("elvis_present", "${parameters.x ?: 'fallback'}", "Elvis on present"),
    ("elvis_empty", "${parameters.empty ?: 'fallback'}", "Elvis on empty string"),
    ("safe_nav_missing", "${trigger.nothere?.deeper}", "safe navigation on missing"),
    ("safe_nav_present", "${trigger?.user}", "safe navigation on present"),
    ("unsafe_nav_missing", "${trigger.nothere.deeper}", "property of null without ?."),
    ("eq", "${parameters.x == '42'}", "=="),
    ("ne", "${parameters.x != '42'}", "!="),
    ("eq_int_string", "${parameters.x == 42}", "string == int"),
    ("lt", "${#toInt(parameters.x) < 100}", "<"),
    ("ge", "${#toInt(parameters.x) >= 42}", ">="),
    ("gt_string_int", "${parameters.x > 5}", "string > int"),
    ("and_or", "${true and false or true}", "and/or words"),
    ("and_sym", "${true && false}", "&&"),
    ("or_sym", "${false || true}", "||"),
    ("not_sym", "${!true}", "!"),
    ("not_word", "${not true}", "not"),
    ("arith_add", "${1 + 2}", "int add"),
    ("arith_div_int", "${7 / 2}", "int division"),
    ("arith_mod", "${7 % 3}", "modulo"),
    ("arith_div_float", "${7 / 2.0}", "float division"),
    ("arith_pow", "${2 ^ 10}", "power"),
    ("arith_neg", "${-5 + 2}", "unary minus"),
    ("arith_long", "${2147483647 + 1}", "int overflow"),
    ("arith_div_zero", "${1 / 0}", "division by zero"),
    ("str_contains", "${parameters.name.contains('App')}", "String.contains"),
    ("str_upper", "${parameters.name.toUpperCase()}", "toUpperCase"),
    ("str_lower", "${parameters.name.toLowerCase()}", "toLowerCase"),
    ("str_split", "${parameters.csv.split(',')}", "split -> array"),
    ("str_split_index", "${parameters.csv.split(',')[1]}", "split + index"),
    ("str_split_length", "${parameters.csv.split(',').length}", "array length"),
    ("str_length", "${parameters.name.length()}", "length()"),
    ("str_substring", "${parameters.name.substring(0, 6)}", "substring"),
    ("str_replace", "${parameters.name.replace(' ', '_')}", "replace"),
    ("str_startsWith", "${parameters.name.startsWith('Gold')}", "startsWith"),
    ("str_matches", "${parameters.x matches '[0-9]+'}", "matches operator"),
    ("str_isEmpty", "${parameters.empty.isEmpty()}", "isEmpty"),
    ("str_trim", "${'  pad  '.trim()}", "trim"),
    ("str_index", "${parameters.name[0]}", "string indexing"),
    ("list_size", "${ {1,2,3}.size() }", "list size()"),
    ("list_index", "${ {'a','b'}[0] }", "list index"),
    ("list_index_oob", "${ {'a','b'}[5] }", "list index out of range"),
    ("list_contains", "${ {'a','b'}.contains('b') }", "list contains"),
    ("map_key", "${ {'k':'v'}['k'] }", "map bracket"),
    ("map_dot", "${ {'k':'v'}.k }", "map dot"),
    ("map_missing_key", "${ {'k':'v'}['zz'] }", "map missing key"),
    ("projection", "${ {1,2,3}.![#this * 2] }", "collection projection"),
    ("selection", "${ {1,2,3,4}.?[#this > 2] }", "collection selection"),
    ("params_keys", "${parameters.keySet()}", "map keySet"),
    ("params_size", "${parameters.size()}", "map size"),
    ("earlier_var", "${p_x}", "reference to an earlier variable of the same stage"),
    ("earlier_var_typed", "${int_literal + 1}", "earlier int variable arithmetic"),
    ("earlier_list", "${list_literal[1]}", "earlier list variable indexing"),
    ("nested_concat_key", "${ parameters[ 'na' + 'me' ] }", "computed key"),
    ("nested_template", "${ '${parameters.x}' }", "expression inside a string literal"),
    ("nested_delims", "${parameters.x}${parameters.flag}", "adjacent expressions"),
    ("dollar_no_brace", "$parameters.x", "dollar without brace"),
    ("escaped_like", "\\${parameters.x}", "backslash before ${"),
    ("empty_expression", "${}", "empty expression"),
    ("undefined_var", "${undefinedThing}", "undefined root variable"),
    ("undefined_method", "${parameters.x.noSuchMethod()}", "undefined method"),
    ("null_method", "${parameters.nope.toUpperCase()}", "method on null"),
    ("null_safe_method", "${parameters.nope?.toUpperCase()}", "safe method on null"),
    ("syntax_error", "${parameters.x ==}", "syntax error"),
    ("unclosed", "${parameters.x", "unclosed expression"),
    ("type_ref_math", "${T(java.lang.Math).max(1, 2)}", "T() type reference (Math)"),
    ("type_ref_string", "${T(java.lang.String).valueOf(1)}", "T() type reference (String)"),
    ("type_ref_runtime", "${T(java.lang.Runtime).getRuntime()}", "T() forbidden type"),
    ("new_object", "${new java.lang.String('x')}", "constructor call"),
    ("new_list", "${new java.util.ArrayList()}", "constructor of collection"),
    ("assignment", "${parameters.x = 'changed'}", "assignment"),
    ("current_stage", "${#currentStage()}", "#currentStage helper (may not exist)"),
    ("stage_self_name", "${#stage('Eval core').name}", "#stage on the current stage"),
    ("stage_webhook_status", "${#stage('Notify sink').context.webhook.statusCode}", "webhook stage statusCode"),
    ("stage_webhook_body", "${#stage('Notify sink').context.webhook.body}", "webhook stage response body"),
    ("stage_webhook_body_field", "${#stage('Notify sink').context.webhook.body.accepted}", "field of webhook body"),
    ("stage_webhook_outputs", "${#stage('Notify sink').outputs}", "webhook stage outputs"),
    ("stage_status", "${#stage('Notify sink').status}", "stage status"),
    ("stage_bracket", "${#stage('Notify sink')['context']['webhook']['statusCode']}", "bracket access on stage"),
    ("stages_selection", "${execution.stages.?[type == 'webhook'].size()}", "selection over stages"),
    ("stages_projection", "${execution.stages.![name]}", "projection of stage names"),
    ("has_key", "${parameters.containsKey('x')}", "containsKey"),
    ("instanceof", "${parameters.x instanceof T(String)}", "instanceof"),
    ("between", "${5 between {1, 10}}", "between operator"),
]

REFS: list[tuple[str, str, str]] = [
    ("ref_core_status", "${#stage('Eval core').status}", "#stage of upstream evaluateVariables"),
    ("ref_core_var_count", "${#stage('Eval core').context.variables.size()}", "upstream variables count"),
    ("ref_core_output", "${#stage('Eval core').outputs.p_x}", "upstream outputs"),
    ("ref_core_output_int", "${#stage('Eval core').outputs.int_literal}", "upstream int output"),
    ("ref_core_output_map", "${#stage('Eval core').outputs.map_literal}", "upstream map output"),
    ("ref_outputs_flattened", "${p_x}", "upstream evaluateVariables output as top-level variable"),
    ("ref_outputs_flattened_int", "${int_literal * 2}", "upstream int output arithmetic"),
    ("ref_outputs_flattened_list", "${list_literal}", "upstream list output"),
    ("ref_summary", "${#stage('Eval core').context.expressionEvaluationSummary}", "upstream expressionEvaluationSummary"),
    ("ref_summary_keys", "${#stage('Eval core').context.expressionEvaluationSummary.keySet()}", "summary keys"),
    ("ref_judgment_on_webhook", "${#judgment('Notify sink')}", "#judgment on a non-manual stage"),
    ("ref_tojson_stage_outputs", "${#toJson(#stage('Eval core').outputs.map_literal)}", "#toJson upstream map"),
    ("ref_failed_kept", "${#stage('Eval core').context.variables.?[key == 'undefined_var'][0].value}",
     "value kept for a failed upstream expression"),
]

PAYLOAD = {
    "wholeInt": "${int_literal}",
    "wholeFloat": "${float_literal}",
    "wholeBool": "${bool_literal}",
    "wholeNull": "${null_literal}",
    "wholeList": "${list_literal}",
    "wholeMap": "${map_literal}",
    "mixedInt": "n=${int_literal}",
    "mixedMap": "m=${map_literal}",
    "mixedList": "l=${list_literal}",
    "param": "${parameters.x}",
    "toIntParam": "${#toInt(parameters.x)}",
    "failed": "${undefinedThing}",
    "nested": {"list": ["${parameters.x}", "${#toInt(parameters.x)}", "lit"], "flag": "${#toBoolean(parameters.flag)}"},
}


def evaluate_stage(ref: str, name: str, items: list[tuple[str, str, str]], requisite: list[str],
                   **extra) -> dict:
    stage = {"refId": ref, "requisiteStageRefIds": requisite, "type": "evaluateVariables", "name": name,
             "variables": [{"key": k, "value": e, "description": d} for k, e, d in items]}
    stage.update(extra)
    return stage


def corpus_pipeline() -> dict:
    return plain_pipeline("expr-corpus", [
        {"refId": "1", "requisiteStageRefIds": [], "type": "webhook", "name": "Notify sink",
         "url": f"{SINK_SVC}/hook/expr/first?release=${{parameters.x}}", "method": "POST",
         "customHeaders": {"X-Expr-Param": "${parameters.x}", "X-Expr-Int": "${#toInt(parameters.x) + 1}",
                           "X-Expr-Mixed": "app=${execution.application}"},
         "payload": {"param": "${parameters.x}", "toInt": "${#toInt(parameters.x)}",
                     "bool": "${#toBoolean(parameters.flag)}", "map": "${trigger.payload}",
                     "mixedMap": "payload=${trigger.payload}", "list": "${parameters.csv.split(',')}",
                     "undefined": "${undefinedThing}"},
         "waitForCompletion": False, "statusUrlResolution": "getMethod"},
        evaluate_stage("2", "Eval core", CORE, ["1"]),
        evaluate_stage("3", "Eval refs", REFS, ["2"]),
        {"refId": "4", "requisiteStageRefIds": ["3"], "type": "webhook", "name": "Send typed values",
         "url": f"{SINK_SVC}/hook/expr/typed", "method": "POST", "payload": PAYLOAD,
         "waitForCompletion": False, "statusUrlResolution": "getMethod"},
        {"refId": "5", "requisiteStageRefIds": ["3"], "type": "wait", "name": "Wait with expression",
         "waitTime": "${#toInt('1') + 1}", "comments": "waited ${#toInt('1') + 1}s for ${parameters.name}"},
    ], parameterConfig=[{"name": k, "default": ""} for k in PARAMS])


def fail_pipeline() -> dict:
    return plain_pipeline("expr-fail-on-failed", [
        evaluate_stage("1", "Eval strict", [
            ("ok_before", "${parameters.x}", "valid expression before a failing one"),
            ("bad", "${undefinedThing.foo}", "failing expression, failOnFailedExpressions=true"),
            ("ok_after", "${#toInt(parameters.x)}", "valid expression after a failing one"),
        ], [], failOnFailedExpressions=True),
    ], parameterConfig=[{"name": "x", "default": "42"}])


def lenient_fields_pipeline() -> dict:
    return plain_pipeline("expr-lenient-fields", [
        {"refId": "1", "requisiteStageRefIds": [], "type": "wait", "name": "Wait with failed expression",
         "waitTime": 1, "comments": "bad ${undefinedThing.foo} and good ${parameters.x}"},
        {"refId": "2", "requisiteStageRefIds": [], "type": "wait", "name": "Wait strict field",
         "waitTime": 1, "comments": "bad ${undefinedThing.foo}", "failOnFailedExpressions": True},
        {"refId": "3", "requisiteStageRefIds": [], "type": "webhook", "name": "Webhook failed url expression",
         "url": f"{SINK_SVC}/hook/expr/${{undefinedThing.foo}}", "method": "GET",
         "waitForCompletion": False, "statusUrlResolution": "getMethod"},
    ], parameterConfig=[{"name": "x", "default": "42"}])


def expr_template() -> dict:
    return {
        "schema": "v2", "id": "golden-expr", "protect": False,
        "metadata": {"name": "Golden expression template", "description": "plan vs runtime",
                     "owner": "golden@example.invalid", "scopes": ["global"]},
        "variables": [
            {"name": "greeting", "type": "string", "defaultValue": "hello"},
            {"name": "count", "type": "int", "defaultValue": 3},
            {"name": "ratio", "type": "float", "defaultValue": 1.5},
            {"name": "enabled", "type": "boolean", "defaultValue": True},
            {"name": "obj", "type": "object", "defaultValue": {"a": 1, "b": "two"}},
            {"name": "lst", "type": "list", "defaultValue": [1, "two"]},
            {"name": "fromTrigger", "type": "string", "defaultValue": "${trigger.user}"},
        ],
        "pipeline": {
            "keepWaitingPipelines": False, "limitConcurrent": False, "triggers": [], "notifications": [],
            "parameterConfig": [{"name": "x", "default": "42"}],
            "stages": [
                evaluate_stage("tv", "Eval template vars", [
                    ("tv_greeting", "${templateVariables.greeting}", "string template variable"),
                    ("tv_count", "${templateVariables.count}", "int template variable"),
                    ("tv_count_plus", "${templateVariables.count + 1}", "int template variable arithmetic"),
                    ("tv_ratio", "${templateVariables.ratio}", "float template variable"),
                    ("tv_enabled", "${templateVariables.enabled}", "boolean template variable"),
                    ("tv_obj", "${templateVariables.obj}", "object template variable"),
                    ("tv_obj_a", "${templateVariables.obj.a}", "object template variable field"),
                    ("tv_lst", "${templateVariables.lst}", "list template variable"),
                    ("tv_from_trigger", "${templateVariables.fromTrigger}", "template variable defaulting to an expression"),
                    ("tv_mixed", "x-${templateVariables.greeting}-${parameters.x}", "template variable + runtime parameter"),
                    ("tv_upper", "${templateVariables.greeting.toUpperCase()}", "method on template variable"),
                    ("tv_missing", "${templateVariables.nope}", "unknown template variable"),
                    ("rt_param", "${parameters.x}", "runtime parameter"),
                    ("rt_exec", "${execution.id}", "runtime execution id"),
                ], []),
                {"refId": "hook", "requisiteStageRefIds": ["tv"], "type": "webhook", "name": "Template webhook",
                 "url": f"{SINK_SVC}/hook/expr/template/${{templateVariables.greeting}}", "method": "POST",
                 "payload": {"count": "${templateVariables.count}", "obj": "${templateVariables.obj}",
                             "mixed": "c=${templateVariables.count}", "param": "${parameters.x}"},
                 "waitForCompletion": False, "statusUrlResolution": "getMethod"},
            ],
        },
    }


def _norm(text: str) -> str:
    import re
    return re.sub(r"[\s{}$]", "", text.replace("#root.execution,", ""))


def json_type(v) -> str:
    return {dict: "object", list: "array", str: "string", bool: "boolean", int: "number", float: "number",
            type(None): "null"}[type(v)]


def build_corpus(stage: dict, items: list[tuple[str, str, str]], execution_id: str, stage_label: str,
                 evaluate_results: dict | None = None) -> list[dict]:
    summary = stage.get("context", {}).get("expressionEvaluationSummary") or {}
    # Orca keys the summary by the expression with its ${ } delimiters removed and helper
    # calls rewritten (e.g. "#stage( #root.execution, 'x')"); match on a normalised form.
    norm_summary = {_norm(k): (k, v) for k, v in summary.items()}
    by_key = {v["key"]: v for v in stage.get("context", {}).get("variables", [])}
    out = []
    for key, expr, desc in items:
        var = by_key.get(key, {})
        value = var.get("value")
        # A summary entry belongs to a variable only if its evaluation failed (value left as-is);
        # otherwise normalisation can collide (e.g. "${parameters.x" vs "${parameters.x}").
        match = norm_summary.get(_norm(expr)) if var.get("value") == expr else None
        errors = match[1] if match else []
        entry = {
            "id": f"{stage_label}.{key}", "expression": expr, "context": desc, "stage": stage.get("name"),
            "executionId": execution_id, "output": value, "outputJsonType": json_type(value),
            "unchanged": value == expr, "sourceValue": var.get("sourceValue"),
            "errors": errors, "summaryKey": match[0] if match else None,
            "outputInStageOutputs": key in (stage.get("outputs") or {}),
        }
        if key in (stage.get("outputs") or {}):
            entry["stageOutput"] = stage["outputs"][key]
        if evaluate_results is not None and key in evaluate_results:
            entry["gateEvaluateExpression"] = evaluate_results[key]
        out.append(entry)
    return out


def main() -> None:
    with session("expressions") as cap:
        common.ensure_app(cap)
        corpus: list[dict] = []
        runs = {}
        # 1. main corpus
        pipe = corpus_pipeline()
        cap.save("pipeline-corpus.json", pipe)
        common.save_and_wait(cap, pipe, record="save-corpus")
        seq = cap.sink_seq()
        trigger = manual_trigger(**PARAMS)
        trigger.update(TRIGGER_EXTRA)
        ex = cap.trigger(APP, "expr-corpus", trigger, record="trigger-corpus")
        final = cap.poll(ex, name="corpus")
        runs["corpus"] = ex
        cap.hook_requests(seq, "corpus", prefix="/hook/")
        # Gate evaluateExpression for each core expression against the finished execution
        evaluated = {}
        for key, expr, _ in CORE + REFS:
            r = cap.gate.get(f"/pipelines/{ex}/evaluateExpression", params={"expression": expr})
            try:
                body = r.json()
            except ValueError:
                body = r.text
            evaluated[key] = {"httpStatus": r.status_code, "body": body}
        cap.save("corpus-gate-evaluateExpression.json", {
            "note": "GET /pipelines/{id}/evaluateExpression?expression=<expr> against the finished corpus execution",
            "executionId": ex, "results": evaluated})
        stages = {s["name"]: s for s in final.get("stages", [])}
        corpus += build_corpus(stages["Eval core"], CORE, ex, "core", evaluated)
        corpus += build_corpus(stages["Eval refs"], REFS, ex, "refs", evaluated)

        # 2. failOnFailedExpressions
        for name, builder in (("expr-fail-on-failed", fail_pipeline), ("expr-lenient-fields", lenient_fields_pipeline)):
            p = builder()
            cap.save(f"pipeline-{name}.json", p)
            common.save_and_wait(cap, p, record=f"save-{name}")
            seq = cap.sink_seq()
            e = cap.trigger(APP, name, manual_trigger(x="42"), record=f"trigger-{name}")
            f = cap.poll(e, name=name)
            runs[name] = e
            cap.hook_requests(seq, name, prefix="/hook/")
            if name == "expr-fail-on-failed":
                st = {s["name"]: s for s in f["stages"]}["Eval strict"]
                corpus += build_corpus(st, [("ok_before", "${parameters.x}", "valid before failing (strict)"),
                                            ("bad", "${undefinedThing.foo}", "failing, failOnFailedExpressions=true"),
                                            ("ok_after", "${#toInt(parameters.x)}", "valid after failing (strict)")],
                                       e, "strict")

        # 3. template: plan vs runtime
        tpl = expr_template()
        cap.save("template-expr.json", tpl)
        common.ensure_template(cap, tpl)
        inst = {
            "schema": "v2", "application": APP, "name": "expr-template",
            "template": {"artifactAccount": "front50ArtifactCredentials", "reference": "spinnaker://golden-expr",
                         "type": "front50/pipelineTemplate"},
            "variables": {"greeting": "hi", "count": 5}, "exclude": [], "triggers": [], "parameterConfig": [],
            "notifications": [], "stages": [], "type": "templatedPipeline",
            "limitConcurrent": False, "keepWaitingPipelines": False,
        }
        cap.save("pipeline-expr-template.json", inst)
        cap.call("plan-expr-template", "POST", "/v2/pipelineTemplates/plan", json_body=inst)
        common.save_and_wait(cap, inst, record="save-expr-template")
        seq = cap.sink_seq()
        e = cap.trigger(APP, "expr-template", manual_trigger(x="42"), record="trigger-expr-template")
        f = cap.poll(e, name="expr-template")
        runs["expr-template"] = e
        cap.hook_requests(seq, "expr-template", prefix="/hook/")
        st = {s["name"]: s for s in f["stages"]}["Eval template vars"]
        tv_items = [(v["key"], v["value"], v["description"]) for v in tpl["pipeline"]["stages"][0]["variables"]]
        corpus += build_corpus(st, tv_items, e, "template")

        cap.save("corpus.json", {
            "generated": "built by f_expressions.py from the execution JSON in this folder; 'output' is the "
                         "variable value exactly as stored by Orca in stage.context.variables[].value",
            "spinnaker": "1.25.4 (orca 2.19.0-20210209140018)",
            "parameters": PARAMS, "triggerExtra": TRIGGER_EXTRA, "executions": runs,
            "count": len(corpus), "entries": corpus,
        })
        cap.finish(extra={"executions": runs, "corpusEntries": len(corpus)})
        print(json.dumps({"entries": len(corpus)}))


def rebuild() -> None:
    """Rebuild corpus.json from the execution JSON already in the fixtures folder."""
    from lib import FIXTURES
    d = FIXTURES / "expressions"
    old = json.loads((d / "corpus.json").read_text())
    runs = old["executions"]
    evaluated = json.loads((d / "corpus-gate-evaluateExpression.json").read_text())["results"]
    def stages(name):
        return {s["name"]: s for s in json.loads((d / f"{name}-final.json").read_text())["stages"]}
    corpus = []
    st = stages("corpus")
    corpus += build_corpus(st["Eval core"], CORE, runs["corpus"], "core", evaluated)
    corpus += build_corpus(st["Eval refs"], REFS, runs["corpus"], "refs", evaluated)
    st = stages("expr-fail-on-failed")
    corpus += build_corpus(st["Eval strict"], [("ok_before", "${parameters.x}", "valid before failing (strict)"),
                                              ("bad", "${undefinedThing.foo}", "failing, failOnFailedExpressions=true"),
                                              ("ok_after", "${#toInt(parameters.x)}", "valid after failing (strict)")],
                           runs["expr-fail-on-failed"], "strict")
    tpl = expr_template()
    st = stages("expr-template")
    corpus += build_corpus(st["Eval template vars"],
                           [(v["key"], v["value"], v["description"]) for v in tpl["pipeline"]["stages"][0]["variables"]],
                           runs["expr-template"], "template")
    old.update({"count": len(corpus), "entries": corpus})
    (d / "corpus.json").write_text(json.dumps(old, indent=2, ensure_ascii=False) + "\n")
    print(len(corpus), sum(1 for e in corpus if e["errors"]), "with errors")


if __name__ == "__main__":
    import sys
    if "--rebuild" in sys.argv:
        rebuild()
        raise SystemExit
    t = time.time()
    main()
    print(f"done in {time.time() - t:.0f}s")
