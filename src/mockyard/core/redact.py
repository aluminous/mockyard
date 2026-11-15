"""Redaction of credentials in logged command lines and captured output."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable

REDACTED = "***"

# (pattern, replacement). Group 1, when present, is kept (the key name).
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JSON Web Tokens (service-account tokens, App JWTs).
    (re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*"), REDACTED),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1" + REDACTED),
    (re.compile(r"(?i)(--(?:token|password)[= ])\S+"), r"\1" + REDACTED),
    # YAML `token: value`, `client-key-data: value`, `password: value`.
    (
        re.compile(r"(?im)^(\s*-?\s*(?:token|client-key-data|password)\s*:\s*)\S+"),
        r"\1" + REDACTED,
    ),
    # JSON `"token": "value"` (also base64 data keys of Secrets).
    (
        re.compile(r'(?i)("(?:token|client-key-data|password)"\s*:\s*")[^"]*'),
        r"\1" + REDACTED,
    ),
)


class Redactor:
    """Masks well-known credential shapes plus any secret value registered with `add`.

    One instance per `CommandRunner`; thread-safe so parallel cluster work can register tokens.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        for s in secrets:
            self.add(s)

    def add(self, secret: str) -> None:
        # Very short values would mask unrelated text; they are not credentials anyway.
        if len(secret) >= 8:
            with self._lock:
                self._secrets.add(secret)

    def redact(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for s in secrets:
            text = text.replace(s, REDACTED)
        for pattern, repl in _PATTERNS:
            text = pattern.sub(repl, text)
        return text
