"""Gate-shaped answers for injected faults (``mockyard_emulators.core.service.NativeErrors``).

A fault with ``status`` and no ``body`` answers like Gate's own error handler: the Spring Boot
error body ``{timestamp, status, error, message}`` (``message`` is the status phrase) with the
CORS, request-id and security headers of every recorded Gate exchange. No load balancer is
modelled in front of Gate: for an ingress-shaped 502/504 give the fault a ``body`` and
``headers``. Gate has no presets: its own 401 and 403 come from ``auth.yaml`` (``auth.py``).
"""

from __future__ import annotations

import uuid

from starlette.types import Scope

from mockyard_emulators.core.service import Answer, phrase, response_answer


class GateErrors:
    presets: dict[str, int] = {}

    def __call__(self, status: int, preset: str | None, scope: Scope) -> Answer:
        from mockyard_emulators.spinnaker.gate import GATE_HEADERS, SECURITY_HEADERS, gate_error

        status_, headers, body = response_answer(gate_error(status, phrase(status)))
        out = [*GATE_HEADERS, ("x-spinnaker-request-id", str(uuid.uuid4())), *SECURITY_HEADERS]
        out += [(k, v) for k, v in headers if k.lower() != "vary"]
        return status_, out, body
