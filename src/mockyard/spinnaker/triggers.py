"""Declared pipeline ``triggers``: which ones the emulator fires, and webhook matching.

Only ``webhook`` triggers fire inside the emulator (``POST /webhooks/webhook/{source}``,
Gate -> Echo). Echo 2.15.0 sources:

* ``WebhooksController.forwardEvent``: the JSON body is the event ``payload``; its
  ``artifacts`` key is the event's artifacts (no artifact extractors are configured), its
  ``parameters`` key the trigger's parameters; the answer is ``{eventProcessed, eventId}``
  and pipelines start asynchronously afterwards;
* ``WebhookEventHandler.matchTriggerFor``: an enabled trigger of type ``webhook`` whose
  ``source`` equals the path's, and every ``payloadConstraints`` key present (non-null) in
  the payload with a non-null constraint value found in it as a Java regex
  (``ArtifactMatcher.isConstraintInPayload``: ``Pattern.asPredicate``, i.e. a search);
* ``ArtifactMatcher.anyArtifactsMatchExpected``: with ``expectedArtifactIds``, at least one
  event artifact must match one of those expected artifacts, else the trigger is skipped;
* ``WebhookEventHandler.buildTrigger``: the configured trigger ``atParameters``,
  ``atPayload``, ``atEventId``; Orca then adds ``user`` (``[anonymous]``: no user is
  propagated; the execution's ``authentication`` has no user either),
  parameter defaults and the expected-artifact resolution (``gate.create_execution``).

Every other trigger type (docker, git, jenkins, cron, pubsub, pipeline, ...) is accepted and
never fired: a test fires one by hand by triggering through Gate with that ``type`` and the
fields an Echo event would carry (Gate passes the trigger body to Orca as it is).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from mockyard.spinnaker.artifacts import ArtifactResolutionError, artifact_matches
from mockyard.spinnaker.model import java_hash_order

FIRED = frozenset({"webhook"})
"""Trigger types the emulator fires itself."""


def java_text(value: Any) -> str:
    """``Object.toString()`` of a Jackson-parsed JSON value (constraints are matched
    against it): ``true``, ``1``, ``2.5``, ``{a=1}``, ``[1, 2]``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{k}={java_text(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(java_text(v) for v in value) + "]"
    if value is None:
        return "null"
    return str(value)


def constraints_match(constraints: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """``ArtifactMatcher.isConstraintInPayload``."""
    for key, pattern in constraints.items():
        if payload.get(key) is None:
            return False
        if pattern is not None:
            try:
                if re.search(str(pattern), java_text(payload[key])) is None:
                    return False
            except re.error:
                return False
    return True


def artifacts_match(trigger: Mapping[str, Any], artifacts: list[Mapping[str, Any]],
                    expected: list[Mapping[str, Any]]) -> bool:
    """``ArtifactMatcher.anyArtifactsMatchExpected``."""
    ids = [str(i) for i in trigger.get("expectedArtifactIds") or []]
    if not ids:
        return True
    wanted = [e for e in expected if isinstance(e, Mapping) and str(e.get("id")) in ids]
    try:
        return any(artifact_matches(e.get("matchArtifact"), a) for a in artifacts for e in wanted)
    except ArtifactResolutionError:  # not a Java regex: BaseTriggerEventHandler skips it
        return False


def parse_payload(raw: bytes) -> dict[str, Any]:
    """The posted body as Echo reads it (``mapper.readValue(rawPayload, Map) ?: [:]``).
    Raises ``ValueError`` for anything but a JSON object (assumed: an empty body is ``{}``)."""
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("the webhook payload must be a JSON object")
    return data


def webhook_matches(pipeline: Mapping[str, Any], source: str, payload: Mapping[str, Any]
                    ) -> list[dict[str, Any]]:
    """The enabled webhook triggers of ``pipeline`` (a config, or a templated config's plan)
    this event fires."""
    if pipeline.get("disabled"):
        return []
    artifacts = [a for a in payload.get("artifacts") or [] if isinstance(a, Mapping)]
    out = []
    for trig in pipeline.get("triggers") or []:
        if not isinstance(trig, Mapping) or not trig.get("enabled"):
            continue
        if str(trig.get("type") or "").lower() != "webhook" or trig.get("source") != source:
            continue
        constraints = trig.get("payloadConstraints")
        if isinstance(constraints, Mapping) and not constraints_match(constraints, payload):
            continue
        if not artifacts_match(trig, artifacts, list(pipeline.get("expectedArtifacts") or [])):
            continue
        out.append(dict(trig))
    return out


def webhook_trigger(trig: Mapping[str, Any], payload: Mapping[str, Any], event_id: str
                    ) -> dict[str, Any]:
    """The trigger body Echo sends to Orca for a fired webhook trigger (assumed shape: the
    configured trigger, ``parameters`` from the payload, ``payload``, ``eventId``; the event
    artifacts as ``artifacts``)."""
    body: dict[str, Any] = {"type": "webhook", "user": "[anonymous]"}
    params = payload.get("parameters")
    if isinstance(params, Mapping):
        body["parameters"] = copy.deepcopy(dict(params))
    body["artifacts"] = [copy.deepcopy(dict(a)) for a in payload.get("artifacts") or []
                         if isinstance(a, Mapping)]
    extra = {k: copy.deepcopy(v) for k, v in trig.items() if k not in body}
    extra["payload"] = copy.deepcopy(dict(payload))
    extra["eventId"] = event_id
    # Echo's Trigger.generateFallbackId: UUID.nameUUIDFromBytes(toString()) (a v3 UUID)
    digest = hashlib.md5(json.dumps(dict(trig), sort_keys=True).encode()).digest()
    extra.setdefault("id", str(uuid.UUID(bytes=digest, version=3)))
    extra["preferred"] = False
    # Orca's DefaultTrigger keeps unknown keys in a HashMap filled from the whole trigger
    # (recorded order: eventId, payloadConstraints, source, enabled, payload, id, ...).
    base = ["type", "user", "parameters", "artifacts", "notifications", "rebake", "dryRun",
            "strategy", "resolvedExpectedArtifacts", "expectedArtifacts"]
    # insertion order within a bucket: Echo's Trigger field order (id first)
    echo_order = ["id", "type", "enabled", "source", "payloadConstraints",
                  "expectedArtifactIds", "payload", "eventId", "preferred"]
    ordered = [k for k in echo_order if k in extra] + [k for k in extra if k not in echo_order]
    for key in [k for k in java_hash_order(base + ordered) if k in extra]:
        body[key] = extra[key]
    return body


def declared(pipeline: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The compatibility report's view of ``triggers``: one note per declared trigger."""
    notes = []
    for i, trig in enumerate(pipeline.get("triggers") or []):
        if not isinstance(trig, Mapping):
            continue
        ttype = str(trig.get("type") or "?")
        enabled = bool(trig.get("enabled"))
        if ttype == "webhook":
            how = (f"fired by POST /webhooks/webhook/{trig.get('source')}" if enabled
                   else "disabled: never fired")
        else:
            how = ("declared, never fired by the emulator (fire it by hand: trigger through "
                   f"Gate with type {ttype!r})")
        notes.append({"trigger": i, "type": ttype, "enabled": enabled, "note": how})
    return notes
