"""Corpus entries the test cannot compare one-to-one with the recording, and why.

Every entry of ``fixtures/spinnaker/1.25.4/expressions/corpus.json`` is evaluated. An id listed
here is still evaluated and checked, but in the reduced way its kind says:

* ``"correction"``: the recording itself is wrong for this field (a capture-script artefact);
  the test asserts the corrected expectation given here instead.
* ``"partial"``: the value depends on Orca internals the emulator cannot know (wall clock,
  random ids, the moment Jackson serialised a live object); the test checks the listed fields
  and the JSON type only.

The corpus test prints and asserts the counts, so nothing is skipped silently.
"""

from __future__ import annotations

from typing import Any

EXCEPTIONS: dict[str, dict[str, Any]] = {
    # f_expressions.build_corpus matches summary entries to variables by a normalised key
    # (``$``, ``{``, ``}`` and whitespace removed). ``$parameters.x`` (no ``${``, so not an
    # expression at all and never evaluated) normalises like ``${parameters.x`` (the
    # unterminated one), so the unterminated entry's error was attached to it as well. Real
    # Orca filed no summary entry for ``$parameters.x``: the recorded stage summary has the
    # key ``{parameters.x`` exactly once, belonging to ``core.unclosed``.
    "core.dollar_no_brace": {
        "kind": "correction",
        "errors": [],
        "summaryKey": None,
        "reason": "capture-script key collision with core.unclosed; Orca recorded no error",
    },
    # The value is the *string* "${undefinedThing}" read from the upstream stage. Orca
    # evaluates the stage context again after the task (CompleteTaskHandler), so that string is
    # itself evaluated and fails: the recorded "Eval refs" summary does contain
    # "undefinedThing" (INFO). build_corpus only attaches summary entries to variables whose
    # value equals their own expression, so the corpus entry shows no error.
    "refs.ref_failed_kept": {
        "kind": "correction",
        "errors": [
            {
                "description": "Failed to evaluate [value] : undefinedThing not found",
                "level": "INFO",
            }
        ],
        "summaryKey": "undefinedThing",
        "reason": "capture script only attributes errors to unchanged values; summary has it",
    },
    # ``#currentStage()`` returns the live StageExecution. Orca keeps the object in the stage
    # context and Jackson serialises it whenever the stage is saved; the recorded snapshot was
    # taken before the task finished (tasks NOT_STARTED, outputs empty, no summary yet). The
    # emulator keeps the bean too (so later passes do not evaluate inside it) and serialises it
    # on demand, which reproduces the evaluated variables and the self-reference written as the
    # stage id, but not the save point: tasks, outputs and the summary are compared no further.
    "core.current_stage": {
        "kind": "partial",
        "fields": [
            "name",
            "refId",
            "type",
            "id",
            "requisiteStageRefIds",
            "status",
            "startTime",
            "context.variables",
        ],
        "reason": "Jackson snapshot of a live object taken at an Orca-internal save point",
    },
}


EXCEPTIONS2: dict[str, dict[str, Any]] = {}
"""The same mechanism for ``fixtures/spinnaker/1.25.4/expressions-stages/corpus.json``."""
