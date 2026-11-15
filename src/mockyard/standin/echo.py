"""Parsing of Echo REST events: the one place that knows their structure.

Shapes from the golden capture (``fixtures/spinnaker/1.25.4/reference/run1-echo-events.json``,
``failures/deploy-namespace-missing/run-echo-events.json``; Echo 2.15, Spinnaker 1.25.4):

    {"eventId": "9f89bd9b-...",
     "details": {"source": "orca", "type": "orca:stage:complete", "created": "1794503442456",
                 "application": "refapp", "requestHeaders": {}},
     "content": {"execution": {"id": ..., "status": "RUNNING", "stages": [...],
                               "trigger": {"parameters": {...}}, ...},
                 "executionId": ..., "stageId": ..., "name": "Deploy to account A",
                 "context": {<the stage context>}, "taskName": ..., "isSynthetic": false}}

* Types: ``orca:{pipeline|stage|task}:{starting|complete|failed}``.
* Pipeline events carry only ``execution`` and ``executionId``.
* Stage and task events name the stage in ``content.name`` and ``content.stageId``; its
  ``refId``/``type``/``status`` come from the embedded ``execution.stages``.
* ``wrap: true`` endpoints receive ``{"eventName": "spinnaker_events", "payload": {...}}``;
  ``flatten: true`` endpoints receive ``details``/``content`` as JSON strings.
* Arrival is not in causal order: a stage's ``starting`` can arrive before the pipeline's
  ``starting``, and a task event can embed ``execution.status: TERMINAL`` before
  ``orca:pipeline:failed`` arrives.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EchoEvent:
    type: str
    """``orca:pipeline:complete`` etc.; ``""`` when absent."""
    level: str | None
    """``pipeline``, ``stage`` or ``task``."""
    phase: str | None
    """``starting``, ``complete`` or ``failed``."""
    execution_id: str | None
    application: str | None
    execution_status: str | None
    release_id: str | None
    """``trigger.parameters.releaseId`` of the execution, when present."""
    stage_ref: str | None
    stage_name: str | None
    stage_type: str | None
    stage_status: str | None
    task_name: str | None
    created: str | None
    key: str
    """Duplicate detection key: ``eventId`` when present, else a hash of the identity."""
    execution: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


def _obj(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _stage_from_execution(execution: dict[str, Any], name: str | None,
                          stage_id: str | None) -> dict[str, Any]:
    for stage in execution.get("stages") or []:
        if not isinstance(stage, dict):
            continue
        if stage_id and stage.get("id") == stage_id:
            return stage
        if name and stage.get("name") == name and not stage_id:
            return stage
    return {}


def parse_echo_event(body: Any) -> EchoEvent:
    event = _obj(body)
    if "payload" in event and "details" not in event:
        event = _obj(event["payload"])
    details = _obj(event.get("details"))
    content = _obj(event.get("content"))
    execution = _obj(content.get("execution"))
    etype = str(details.get("type") or "")
    parts = etype.split(":")
    level = parts[1] if len(parts) == 3 else None
    phase = parts[2] if len(parts) == 3 else None
    execution_id = execution.get("id") or content.get("executionId")
    trigger = _obj(execution.get("trigger"))
    params = _obj(trigger.get("parameters"))
    context = _obj(content.get("context"))
    stage_details = _obj(context.get("stageDetails"))
    stage_name = content.get("name") or stage_details.get("name")
    stage_id = content.get("stageId") or stage_details.get("id")
    stage = _stage_from_execution(execution, stage_name, stage_id) if level != "pipeline" else {}
    stage_ref = stage.get("refId") or context.get("refId") or stage_details.get("refId")
    stage_type = stage_details.get("type") or stage.get("type")
    stage_status = stage.get("status")
    task_name = content.get("taskName")
    created = details.get("created")
    if created is not None:
        created = str(created)
    key = event.get("eventId") or details.get("eventId")
    if not key:
        ident = json.dumps([etype, execution_id, stage_id, stage_name, task_name, created,
                            execution.get("status")], default=str)
        key = "h:" + hashlib.sha256(ident.encode()).hexdigest()[:24]
    return EchoEvent(
        type=etype,
        level=level,
        phase=phase,
        execution_id=str(execution_id) if execution_id else None,
        application=details.get("application") or execution.get("application"),
        execution_status=execution.get("status"),
        release_id=str(params["releaseId"]) if params.get("releaseId") else None,
        stage_ref=stage_ref,
        stage_name=stage_name,
        stage_type=stage_type,
        stage_status=stage_status,
        task_name=task_name,
        created=created,
        key=str(key),
        execution=execution,
    )
