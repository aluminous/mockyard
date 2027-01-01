# Spinnaker pipeline expressions (`mockyard_emulators.spinnaker.spel`)

The emulator evaluates `${...}` in pipeline JSON the way Spinnaker 1.25.4 does: Orca 2.19.0
(`version-2.19.0`) on kork 7.99.1 and Spring 5.2.9 SpEL. The package is a hand-written port of
the relevant upstream pieces, checked against the recorded corpus in
`fixtures/spinnaker/1.25.4/expressions/` (177 entries, plus 160 Gate `evaluateExpression`
results), the second corpus `fixtures/spinnaker/1.25.4/expressions-stages/corpus.json` (124
entries over the session-2 stage types) and the plan recordings in
`fixtures/spinnaker/1.25.4/gate-api/`.

| Module | Upstream counterpart |
|---|---|
| `parser.py`, `ast.py` | Spring `Tokenizer`, `InternalSpelExpressionParser`, `spel.ast.*` |
| `transform.py` | Spring `TemplateAwareExpressionParser`; kork `ExpressionTransform`, `ExpressionEvaluationSummary`; Orca `PipelineExpressionEvaluator.includeExecutionParameter` |
| `evaluator.py`, `methods.py` | Spring operators/accessors; kork `MapPropertyAccessor`, `FilteredPropertyAccessor`, `FilteredMethodResolver`, `ReturnTypeRestrictor`, `AllowListTypeLocator`, `InstantiationTypeRestrictor` |
| `render.py`, `javatypes.py` | `String.valueOf`, `Double/Float.toString`, Spring `DefaultConversionService`, `String.hashCode`, `HashMap` order |
| `functions.py` | kork `ExpressionsSupport` providers; Orca `Stage/Url/DeployedServerGroups/ManifestLabelValue/Artifact/Pipeline...ExpressionFunctionProvider` |
| `beans.py` | Orca `ContextParameterProcessor.buildExecutionContext/precomputeValues`, `StageContext`, `PipelineExecutionImpl`, `StageExecutionImpl`, `StageExecutionInternals.getAncestorsImpl` |
| `support.py` | emulator only: `find_expressions`, `check_supported` |

## Using it

```python
from mockyard_emulators.spinnaker.spel import (EvalContext, build_functions, build_variables,
                                     evaluate_tree, to_json_value)

variables = build_variables(execution, stage)        # Orca's SpEL root for this stage
ctx = EvalContext(variables, functions=build_functions(execution, stage))
result = evaluate_tree(stage["context"], ctx)
stage["context"] = result.value                      # failed expressions left as written
if result.errors:
    stage["context"]["expressionEvaluationSummary"] = result.summary()
stored = to_json_value(stage)                        # beans -> JSON before persisting
```

* `build_variables(execution, stage, *, parameters=None)`: stage context keys, `execution`
  (bean), `trigger` (the trigger as a map), `parameters`, `scmInfo`, `templateVariables` for
  SpEL-v4 executions; unknown root names fall back to the outputs of the stage itself and its
  ancestors (Orca's `StageContext.get`). Pass one live `parameters` dict per execution if an
  assignment should be visible to later stages (see "Assignment").
* `EvalContext(variables, *, functions=None, allow_assignment=True, clock=None)`: plain dicts
  work too (an `execution` dict is wrapped in the execution bean); `functions` adds or replaces
  helpers (`FunctionSpec` from `build_functions`, or plain callables); `clock` gives summary
  timestamps in epoch ms.
* `evaluate_string(text, ctx)`, `evaluate_tree(obj, ctx, *, skip=None)`: `skip(path, value)`
  copies a subtree unevaluated. `EvalResult` has `value`, `errors` (`ExpressionError`:
  `expression`, `message`, `level`, `key`, plus `exception_type`, `path`, `timestamp`,
  `unsupported`), `unsupported` (reasons) and `summary()`.
* `build_functions(execution, current_stage, *, fetcher=None, pipeline_lookup=None)`. The
  fetcher is synchronous: the emulator runs a pass whose source contains a `#fromUrl`-family
  call in a worker thread over copies of the execution (`expressions.off_loop`), so a URL
  served by the same process (`mockyard serve all`) can answer; every other pass runs inline.
* `plan_template_variables(obj, template_variables)` and `missing_template_variables(result)`.
* `find_expressions(obj)`, `check_supported(expression, *, url_functions=False,
  pipeline_lookup=False, extra_functions=())`.

### How Orca runs the passes (what the executor must reproduce)

Orca evaluates a stage's whole stored context several times and stores the result each time:
when the stage starts (`StartStageHandler`), when a task runs (`RunTaskHandler`, the task sees
that result) and when a task completes (`CompleteTaskHandler`). Consequences seen in the corpus:

* values that already resolved stay resolved (they are now plain values); failed ones are retried
  each pass and the final summary is the one from the last pass;
* a whole-string result that is itself a string containing `${...}` is evaluated on the next
  pass (`${ '${parameters.x}' }` ends as `"42"`; an upstream value `"${undefinedThing}"` read by
  `#stage(...)` produces a new INFO entry);
* in an Evaluate Variables stage (default SpEL v3), `${p_x}` referring to an earlier variable of
  the same stage fails before the task and succeeds after it, because the task wrote the
  variables to the stage outputs and the `StageContext` root falls back to them. The stage
  outputs keep the pre-task value (`"${p_x}"`), the context the resolved one (`"42"`).

Every nested map that goes through a pass is rebuilt as a `java.util.HashMap`; `evaluate_tree`
returns maps in HashMap iteration order (simulated from `String.hashCode`), which is what the
stored execution JSON shows.

## Supported grammar

All of Spring 5.2.9 SpEL is parsed (same precedence, messages and positions); evaluation covers:

* literals: int, long (`5L`), hex (`0x1F`), double, float (`2.5f`), exponent forms, strings in
  `'...'` or `"..."` with doubled quotes as escape, `true`/`false`/`null` (any case);
* property access on maps (`a.b`, missing key -> `null`), indexers on maps (`m['k']`, `m[k]` with
  a bare name used literally), lists, arrays, strings (`s[0]`), and beans (`#stage('x')['context']`);
  safe navigation `?.`; `#root`, `#this`, `#index` in selections;
* operators: `+ - * / % ^`, unary `- + !`, `== != < <= > >=` and `eq ne lt le gt ge`, `and or not`,
  `&& || !`, `div mod`, `instanceof T(...)`, `matches`, `between {lo, hi}`, ternary, Elvis,
  assignment `a.b = v` / `a['b'] = v` / `#var = v`;
* inline lists `{1,2}` and maps `{'a':1}` (constant ones are unmodifiable, as in Spring),
  selection `.?[]`, first `.^[]`, last `.$[]`, projection `.![]` on lists, arrays and maps;
* helper functions: `#toJson #toInt #toFloat #toBoolean #toBase64 #fromBase64 #alphanumerical
  #readJson #readYaml #readAllYaml #fromUrl #jsonFromUrl #yamlFromUrl #propertiesFromUrl
  #stage #stageByRefId #stageExists #currentStage #judgment #judgement #deployedServerGroups
  #manifestLabelValue #cfServiceKey #triggerResolvedArtifact #triggerResolvedArtifactByType
  #resolvedArtifacts #pipelineId #pipelineIdOrNull #pipelineIdInApplication`; the legacy bare
  word `deployedServerGroups` is rewritten as Orca does;
* methods (the allow-list in `methods.py`): String `contains startsWith endsWith toUpperCase
  toLowerCase trim strip isEmpty isBlank length split replace replaceAll replaceFirst substring
  indexOf lastIndexOf charAt matches concat equals equalsIgnoreCase compareTo toString hashCode`;
  List `size isEmpty contains indexOf subList equals toString`; Map `size isEmpty containsKey
  containsValue keySet values entrySet equals toString`; numbers `toString equals hashCode
  intValue longValue doubleValue compareTo`; Boolean `toString equals booleanValue`; enums
  `toString name ordinal equals`; bean getters (`getId()`, `isX()`);
* types: `T(...)`/`new` only for kork's allowed types (`String, Integer, Long, Double, Byte,
  Boolean, Math, Date, SimpleDateFormat, Random, UUID, LocalDate, LocalDateTime, DayOfWeek,
  Instant, ChronoUnit, URLEncoder`); implemented statics: `Math.max/min/abs/floor/ceil/sqrt/
  log/log10/exp/signum/rint/round/pow`, `String.valueOf/join`, `Integer/Long.valueOf/parse*/
  toString`, `Double.valueOf/parseDouble`, `Boolean.valueOf/parseBoolean`, `URLEncoder.encode`;
  constructors of `String/Integer/Long/Double/Boolean`.

### Java-faithful semantics worth knowing

* Numbers keep Java types: `int` arithmetic wraps (`2147483647 + 1` = `-2147483648`), `7 / 2` =
  `3`, `-7 % 3` = `-1`, int `/ 0` fails (`/ by zero`), double `/ 0` is `Infinity`, `^` on ints
  becomes a long above `Integer.MAX_VALUE`, `#toFloat` returns a Float (`5.0` after `* 2`).
  `2147483648` alone is not a literal (`EL1035E`); write `2147483648L`.
* `==`: numbers by value across types, strings by content, otherwise Java `equals` (so `'42' ==
  42` is false, and `execution.status == 'RUNNING'` is **false**: the status is an enum).
* Comparison of a String with a number fails (`EL1013E` with the `ClassCastException` text).
* `and`/`or`/`!`/ternary convert operands with Spring's String->Boolean rules (`'yes'`, `'on'`,
  `'1'` are true); `#toBoolean` uses `Boolean.valueOf` (only `true`).
* Elvis treats `null` and `""` as missing.
* kork's return-type allow-list hides any getter or method returning `Object`: `list.get(0)`,
  `map.get('k')`, `getOrDefault` and `entry.key`/`entry.value` (map selections) are reported as
  not found / rejected, exactly as Orca reports them. Property reads on non-map objects need a
  getter: `T(Math).PI` and `T(Integer).MAX_VALUE` fail.
* `execution` is a bean: `execution.type` and `execution.source` fail (rejected return types),
  `execution.trigger.<custom>` fails (no getter on `DefaultTrigger`), while the root `trigger`
  is a map with every field.

## Rendering rules (`render.py`)

* Whole-string expression (`"${...}"` and nothing else): the value keeps its type (number,
  boolean, map, list, string); an `ExecutionStatus` becomes its name.
* Each `${...}` inside a longer string is converted by Spring's conversion service: numbers via
  `toString` (`2.5`, `1.0E10`, `3`), booleans `true`, lists and arrays joined with `,` (`1,2`),
  enums by name; a **map, a bean, or `null` cannot be converted**: a map or bean fails the whole
  string (`ConverterNotFoundException`), a `null` part is kept as `${<trimmed source>}` with an
  INFO entry while the other parts are substituted.
* String concatenation `'x' + v` converts `v` the same way when a converter exists, else uses
  `String.valueOf` (`'m' + {'k':'v'}` = `m{k=v}`); `null` gives `"null"`.
* `toString()`: `{a=1, b=two}`, `[1, 2]`, `null`, doubles as `Double.toString`.
* `#toJson` writes compact JSON with Java number formatting and the map's iteration order.

## Failure rules (`transform.py`)

A failure never changes the text: the original string stays, and an entry is added under the
key Orca uses, i.e. the expression without `${`/`}` after the helper rewrite (`#stage(
#root.execution, 'x').name`), literal text included for mixed strings (`map is {'a':1}`), or,
when parsing failed, the source with `$` removed (`{parameters.x`).

* **INFO** `Failed to evaluate <fields> : <key> not found`: the result was `null` (missing map key,
  undefined root name, `${null}`, `?.` on null) or a mixed string had a `null` part.
* **ERROR** `Failed to evaluate <fields> <cause message> - <SpEL message>` (just the message when
  the deepest cause's text already contains it), all `$` removed, `exceptionType` = class of the
  deepest cause.
* `<fields>` is the Java `HashSet` text of the keys in the enclosing map whose value equals the
  failed string (`[value]`, `[b, same]`), or the whole (rewritten) string when there is none,
  e.g. for top-level strings and list items.

## What is refused (`check_supported`)

`check_supported` returns reasons only for things the emulator cannot reproduce; anything real
Orca rejects (syntax errors, forbidden types such as `T(java.lang.Runtime)` or `new
java.util.ArrayList()`, missing properties, `Object`-returning methods) is *supported*, because
the evaluator reproduces the failure. Reasons:

* bean references `@x`, `++`/`--`, array types and array construction;
* helper functions Orca 2.19 does not define (could come from a plugin), a function name used
  as a variable (`#toInt`);
* `#fromUrl`-family without a fetcher, `#pipelineId*` without a Front50 lookup;
* types outside kork's allow-list that the emulator does not know to exist in the JDK;
* statics/constructors of allowed types that are not implemented (`UUID.randomUUID()`,
  `Math.random()`, `new Date()`: also non-deterministic);
* method names outside the allow-list above (`toCharArray()`, `chars()`, ...);
* Java-only regex constructs in literal `matches` patterns (`\p{...}`, `\Q...\E`, named groups);
* nesting deeper than 64 levels (recursion bound).

At runtime the same situations evaluate to an `ExpressionError` with `unsupported=True` and
`exception_type="mockyard.spel.Unsupported"`, the text is left unchanged, and the reason is in
`EvalResult.unsupported`.

## Template planning

`plan_template_variables` reproduces `V2Util.planPipeline`: the pipeline is evaluated against
`{trigger: null, templateVariables: ..., parameters: <empty immutable map>, scmInfo: null}`.
`${templateVariables.x}` resolves with its type; runtime expressions fail and stay as written
(`execution.id` -> ERROR "cannot be found on null", `parameters.x` -> INFO), and mixed strings
are substituted partially (`x-${templateVariables.greeting}-${parameters.x}` -> `x-hi-${parameters.x}`).
A failure whose key starts with `templateVariables.` is Orca's 400 "Missing template variable
values for the following variables: %s" (literal `%s`), see `missing_template_variables`.
At runtime (SpEL v3) `templateVariables` is not in the root, so a leftover
`${templateVariables.nope}` fails with "Property or field 'nope' cannot be found on null".

## Assignment

`${parameters.x = 'changed'}` writes into the root's `parameters` map and evaluates to the new
value; `allow_assignment=False` evaluates to the value without writing. In the capture the
typed webhook of a later stage received `param: "changed"` but `toIntParam: 42` from
`${#toInt(parameters.x)}`, and the stored execution kept `parameters.x = "42"`: the mutation
hit Orca's in-memory trigger and was visible to some evaluation passes only. Assigning into
Orca's empty default `parameters` or a constant inline map fails with
`UnsupportedOperationException` (description ends in `null`).

## The corpus test

`packages/emulators/tests/spinnaker/spel/test_corpus.py` rebuilds, for each recorded stage (`Eval core`, `Eval
refs`, `Eval strict`, `Eval template vars`), the execution as Orca held it when the stage ran:
upstream stages as recorded, the stage RUNNING with its configured context (for the template,
the planned one), later stages NOT_STARTED, trigger maps in request order. It then runs the
three passes described above (two before the task, task outputs, one after) and compares, per
entry: value with its JSON type, the stage output, and the error entries (text, level,
exception type, key); per stage: the whole summary and the HashMap key order of the stored
maps. A second replay feeds every expression through the Gate `evaluateExpression` context
(finished execution, no stage) and compares result and `detail`. `#fromUrl` responses are
replayed from the recording through an injected fetcher.

Entries not compared one-to-one are listed with reasons in
`packages/emulators/tests/spinnaker/spel/corpus_exceptions.py` (two corrections of capture-script artefacts, one
partial check of a Jackson snapshot); `test_every_entry_accounted_for` counts them.

### The second corpus (`test_corpus2.py`)

`expressions-stages/corpus.json` was built by `pocs/golden/s_expressions2.py` from the
session-2 executions: 69 evaluateVariables variables (bake, find, patch, judgment and child
pipeline outputs, `#manifestLabelValue`/`#deployedServerGroups`/`#triggerResolvedArtifact*`/
`#cfServiceKey` after a real deploy) and 55 expression preconditions.

* Variables: the execution is rebuilt at the stage's start from the recorded final execution
  (upstream stages as recorded, the stage with its configured context from `pipeline.json`,
  `child-pipeline.json` or `template.json`), then the same three passes as the first corpus.
* Preconditions: the configured expression (planned first when it uses `templateVariables`)
  goes through the stage-start pass and must give the recorded `storedExpression` (a boolean
  for `${}` expressions); then `Expressions.evaluate_precondition`, the function the
  `checkPreconditions` stage uses (`${<expression>}` under the key `expression`, result as Java
  text, delimiters stripped after a failure), runs against the synthetic stage at task time
  and must give the recorded `expressionResult`, pass/fail, summary and exception errors.

All 124 entries match exactly; `corpus_exceptions.EXCEPTIONS2` (empty) is where reduced
checks would go. Notable recorded behaviour: `#manifestLabelValue` reads
`spec.template.metadata.labels` of a Deployment/ReplicaSet in the named deployManifest stage
(the labels the capture put on `metadata.labels` only were "not found"; a lower-case kind and an
unknown stage fail with their own texts), `#judgment` needs a manualJudgment stage with
`judgmentInput`, `#cfServiceKey` of a non-CF stage is `{}`, and Kubernetes numbers read back
from live objects are doubles (`generation` `1.0`).

### Adding a case

1. Add the expression to `CORE`/`REFS` (or a new stage) in `pocs/golden/f_expressions.py`,
   re-run the capture against a real 1.25.4 (`uv run python pocs/golden/f_expressions.py`, or
   `--rebuild` to regenerate `corpus.json` from executions already in the fixtures).
2. Run `uv run pytest packages/emulators/tests/spinnaker/spel -q`. A mismatch is either an emulator bug (fix it and
   cite the evidence in `docs/FIDELITY.md`) or a capture artefact / non-reproducible value
   (add it to `corpus_exceptions.py` with the reason).
3. For behaviour without a recording, add a unit test next to the closest existing one and a
   FIDELITY row citing the upstream source file (or `assumed`).

## Known gaps

* Java regex is run by Python's `re` (constructs Python lacks are refused); no protection
  against catastrophic backtracking beyond Spring's own (not emulated) access counter.
* `Double.toString` uses shortest round-trip digits; JDK 11 differs for a few rare values.
* `HashMap` order ignores tree bins (8+ colliding keys) and maps Orca pre-sized or shrank (the
  12-key webhook stage of the plan recording); key *sets* are unaffected.
* Order of several summary entries under one key (a Java `HashSet<Result>`) is insertion order.
* `#readJson`/`#readYaml` error texts come from Python parsers, not Jackson/SnakeYAML.
* Trigger beans other than manual expose every recorded key as a getter (assumed).
