"""The journal: one ordered, append-only timeline of everything observable.

Owned by the ``control`` process. Every event gets a monotonic ``seq`` (from 1), the current
``epoch`` and the current ``test`` id. Payloads are redacted and deep-copied at append time, so the
journal never holds caller-owned objects or secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import math
import os
import re
import threading
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

REDACTED = "<redacted>"

JsonDict = dict[str, Any]
Listener = Callable[["Event"], None]

# --------------------------------------------------------------------------------------- events


@dataclass(frozen=True, slots=True)
class Event:
    """One journal entry. Treat ``data`` and ``state`` as read-only: they are shared."""

    seq: int
    epoch: int
    ts: str
    source: str
    kind: str
    data: JsonDict = field(default_factory=dict)
    entity: str | None = None
    state: JsonDict | None = None
    deleted: bool = False
    test: str | None = None
    correlation: str | None = None

    def to_dict(self) -> JsonDict:
        """Wire/file form. Fixed key order; absent optional fields are omitted."""
        out: JsonDict = {
            "seq": self.seq,
            "epoch": self.epoch,
            "ts": self.ts,
            "source": self.source,
            "kind": self.kind,
        }
        if self.test is not None:
            out["test"] = self.test
        if self.correlation is not None:
            out["correlation"] = self.correlation
        out["data"] = self.data
        if self.entity is not None:
            out["entity"] = self.entity
            if self.deleted:
                out["deleted"] = True
            else:
                out["state"] = self.state
        return out

    def to_json(self) -> str:
        return dumps(self.to_dict())

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Event:
        return cls(
            seq=int(raw["seq"]),
            epoch=int(raw["epoch"]),
            ts=str(raw["ts"]),
            source=str(raw["source"]),
            kind=str(raw["kind"]),
            data=dict(raw.get("data") or {}),
            entity=raw.get("entity"),
            state=raw.get("state"),
            deleted=bool(raw.get("deleted", False)),
            test=raw.get("test"),
            correlation=raw.get("correlation"),
        )


def dumps(obj: Any) -> str:
    """Canonical compact JSON used for the journal file, ``events.jsonl`` and the wire."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def format_ts(moment: datetime) -> str:
    """RFC 3339 UTC with milliseconds, e.g. ``2026-11-12T10:00:00.123Z``."""
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def utc_now() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------------------- validation

_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
_KIND_RE = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")
_SEGMENT_RE = re.compile(r"^(?:[A-Za-z0-9_-]|%[0-9A-F]{2})(?:[A-Za-z0-9_.-]|%[0-9A-F]{2}){0,127}$")
_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
MAX_SEGMENT_LEN = 128
RESERVED_ROOTS = frozenset({"history", "bodies"})
RESERVED_STATE_KEY = "meta"
MAX_ENTITY_LEN = 512


def validate_entity_path(path: str) -> str:
    """Check that ``path`` is safe to become ``<state>/<path>.yaml``; return it unchanged.

    Relative POSIX path of 1+ already-quoted segments (see :func:`quote_segment`): each made of
    ``[A-Za-z0-9_.-]`` and ``%XX`` escapes (uppercase hex), not starting with ``.``, at most
    128 characters (so no ``.``/``..``, no hidden files, no absolute paths, no empty segments).
    The first segment must not be ``history`` or ``bodies`` (projector-owned directories).
    """
    if not isinstance(path, str) or not path:
        raise ValueError("entity path must be a non-empty string")
    if len(path) > MAX_ENTITY_LEN:
        raise ValueError(f"entity path longer than {MAX_ENTITY_LEN} characters: {path[:60]}...")
    segments = path.split("/")
    for seg in segments:
        if len(seg) > MAX_SEGMENT_LEN or not _SEGMENT_RE.match(seg):
            raise ValueError(f"invalid entity path {path!r}: bad segment {seg!r}")
    if segments[0] in RESERVED_ROOTS:
        raise ValueError(f"invalid entity path {path!r}: {segments[0]!r} is reserved")
    return path


def quote_segment(part: str | int) -> str:
    """Percent-quote a raw value into one path segment.

    Bytes outside ``[A-Za-z0-9_.-]`` (UTF-8 for non-ASCII) become ``%XX``; a leading ``.`` becomes
    ``%2E``. ``feature/x`` -> ``feature%2Fx``. Raises ``ValueError`` for an empty value or when
    the quoted segment exceeds 128 characters.
    """
    if isinstance(part, bool) or not isinstance(part, str | int):
        raise TypeError(f"entity path parts must be str or int, not {type(part).__name__}")
    raw = str(part).encode()
    if not raw:
        raise ValueError("entity path parts must not be empty")
    out = []
    for i, byte in enumerate(raw):
        if byte in _SAFE_BYTES and not (i == 0 and byte == ord(".")):
            out.append(chr(byte))
        else:
            out.append(f"%{byte:02X}")
    seg = "".join(out)
    if len(seg) > MAX_SEGMENT_LEN:
        raise ValueError(f"quoted segment longer than {MAX_SEGMENT_LEN} characters: {seg[:40]}...")
    return seg


def unquote_segment(segment: str) -> str:
    """Inverse of :func:`quote_segment` (returns a str; ints come back as their digits)."""
    return urllib.parse.unquote(segment, errors="strict")


def entity_path(*parts: str | int) -> str:
    """Quote each raw part and join: ``entity_path("ghes", "repos", org, repo, "branches", b)``.

    Pass raw values; do not pre-quote (``%`` itself is quoted, so ``a%2Fb`` becomes ``a%252Fb``).
    """
    if not parts:
        raise ValueError("entity path needs at least one part")
    return validate_entity_path("/".join(quote_segment(p) for p in parts))


def _validate_source(source: str) -> None:
    if not isinstance(source, str) or not _SOURCE_RE.match(source):
        raise ValueError(f"invalid event source {source!r}")


def _validate_kind(kind: str) -> None:
    if not isinstance(kind, str) or len(kind) > 200 or not _KIND_RE.match(kind):
        raise ValueError(f"invalid event kind {kind!r} (dotted words, e.g. ghes.push)")


# ------------------------------------------------------------------------------------ redaction

SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api_key",
        "apikey",
        "x-hub-signature",
        "x-hub-signature-256",
        "token",
        "password",
        "secret",
        "private_key",
    }
)
SENSITIVE_SUFFIXES = ("_token", "_password", "_secret", "_private_key", "_api_key")
DEFAULT_EXEMPT_KEYS = frozenset(
    {"next_page_token", "page_token", "next_token", "continuation_token", "sync_token"}
)
MIN_SECRET_LEN = 4


# Authorization schemes kept in front of a redacted credential (RFC 9110 auth-scheme names in
# use): a mock that checks for a bearer token can still tell `Bearer <redacted>` from `Basic`.
AUTH_SCHEMES = frozenset(
    {"bearer", "basic", "digest", "token", "negotiate", "ntlm", "dpop", "hoba", "mutual",
     "apikey", "api-key", "oauth", "aws4-hmac-sha256", "sharedaccesssignature", "sso-key"}
)
_AUTH_HEADERS = frozenset({"authorization", "proxy_authorization"})
_COOKIE_HEADERS = frozenset({"cookie", "set_cookie"})
_COOKIE_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


def is_redacted(value: Any) -> bool:
    """True for a value :func:`redact_value` produced: ``<redacted>``, ``Bearer <redacted>``,
    ``sid=<redacted>; theme=<redacted>``."""
    if not isinstance(value, str):
        return False
    if value == REDACTED:
        return True
    scheme, sep, rest = value.partition(" ")
    if sep and rest == REDACTED and scheme.lower() in AUTH_SCHEMES:
        return True
    pairs = [p.strip() for p in value.split(";")]
    return all(p.partition("=")[2] == REDACTED and _COOKIE_NAME.match(p.partition("=")[0])
               for p in pairs)


def redact_value(key: str, value: Any) -> Any:
    """The redacted form of a sensitive value, keeping what identifies its kind but is not the
    secret: the scheme of an ``Authorization`` value (``Bearer <redacted>``), the names of
    cookies (``sid=<redacted>``); everything else becomes ``<redacted>``. Idempotent."""
    if not isinstance(value, str) or is_redacted(value):
        return value if is_redacted(value) else REDACTED
    norm = normalize_key(key)
    if norm in _AUTH_HEADERS:
        scheme, sep, rest = value.strip().partition(" ")
        if sep and rest.strip() and scheme.lower() in AUTH_SCHEMES:
            return f"{scheme} {REDACTED}"
    elif norm in _COOKIE_HEADERS:
        pairs = value.split(",") if norm == "cookie" else [value]
        names = []
        for chunk in pairs:
            parts = chunk.split(";") if norm == "cookie" else chunk.split(";")[:1]
            for part in parts:
                name, eq, _ = part.strip().partition("=")
                if eq and _COOKIE_NAME.match(name):
                    names.append(f"{name}={REDACTED}")
        if names:
            return "; ".join(names)
    return REDACTED


def normalize_key(key: str) -> str:
    return key.lower().replace("-", "_")


def is_sensitive_key(key: str, exempt: frozenset[str] = DEFAULT_EXEMPT_KEYS) -> bool:
    """Case-insensitive; ``-`` and ``_`` are equivalent for the token-like names, the suffixes and
    the exemptions (``exempt`` holds normalized names: lowercase, ``_``)."""
    lowered = key.lower()
    norm = lowered.replace("-", "_")
    if norm in exempt:
        return False
    if lowered in SENSITIVE_KEYS:
        return True
    return norm in SENSITIVE_KEYS or norm.endswith(SENSITIVE_SUFFIXES)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Credentials replaced by the journal's key rule, their kind kept: ``Authorization: Bearer
    <redacted>`` (also ``Basic``, ...), ``Cookie: sid=<redacted>``, ``X-Api-Key: <redacted>``,
    ``X-Auth-Token: <redacted>``."""
    return {k: (redact_value(k, v) if v and is_sensitive_key(k) else v)
            for k, v in headers.items()}


def redact_query(query: str) -> str:
    """A raw query string with the value of each parameter whose name matches the journal's key
    rule (``access_token``, ``client_secret``, ``password``, ...) replaced by ``<redacted>``;
    everything else is kept byte for byte."""
    if not query:
        return query
    parts = []
    for part in query.split("&"):
        name, eq, value = part.partition("=")
        if eq and value and value != REDACTED and is_sensitive_key(urllib.parse.unquote_plus(name)):
            part = f"{name}={REDACTED}"
        parts.append(part)
    return "&".join(parts)


class Redactor:
    """Copy-and-redact JSON-able values. Never mutates its input.

    * mapping values under a sensitive key become ``"<redacted>"`` (``None`` and ``""`` are kept;
      :func:`redact_value` keeps an ``Authorization`` scheme and cookie names, and a value that
      is already redacted stays as it is);
    * ``[name, value]`` pairs (header lists) with a sensitive ``name`` get the value redacted;
    * registered literal secrets are replaced by ``"<redacted>"`` inside every string value;
    * keys in the exemption set (default: pagination tokens such as ``next_page_token``, plus
      ``exempt_keys``) are never redacted by key.

    The copy also enforces JSON-ability: str keys, finite floats, lists/tuples, no other types.
    """

    def __init__(self, secrets: Iterable[str] = (), *, exempt_keys: Iterable[str] = ()) -> None:
        self.exempt_keys = DEFAULT_EXEMPT_KEYS | {normalize_key(k) for k in exempt_keys}
        self._secrets: tuple[str, ...] = ()
        self._lock = threading.Lock()
        for s in secrets:
            self.register_secret(s)

    def register_secret(self, value: str) -> None:
        if not isinstance(value, str) or len(value) < MIN_SECRET_LEN:
            raise ValueError(f"secrets must be strings of at least {MIN_SECRET_LEN} characters")
        with self._lock:
            if value not in self._secrets:
                self._secrets = tuple(sorted({*self._secrets, value}, key=len, reverse=True))

    def redact(self, value: Any, *, exempt_keys: Iterable[str] = ()) -> Any:
        """Redacted deep copy; ``exempt_keys`` adds exemptions for this call only."""
        extra = {normalize_key(k) for k in exempt_keys}
        exempt = self.exempt_keys | extra if extra else self.exempt_keys
        return self._copy(value, self._secrets, exempt, "$")

    def _copy(
        self, value: Any, secrets: tuple[str, ...], exempt: frozenset[str], where: str
    ) -> Any:
        if value is None or isinstance(value, bool | int):
            return value
        if isinstance(value, str):
            for s in secrets:
                if s in value:
                    value = value.replace(s, REDACTED)
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise TypeError(f"non-finite float at {where}")
            return value
        if isinstance(value, Mapping):
            out: JsonDict = {}
            for k, v in value.items():
                if not isinstance(k, str):
                    raise TypeError(f"non-string key {k!r} at {where}")
                if is_sensitive_key(k, exempt) and v is not None and v != "":
                    out[k] = redact_value(k, v)
                else:
                    out[k] = self._copy(v, secrets, exempt, f"{where}.{k}")
            return out
        if isinstance(value, list | tuple):
            if (
                len(value) == 2
                and isinstance(value[0], str)
                and is_sensitive_key(value[0], exempt)
                and value[1] is not None
            ):
                return [self._copy(value[0], secrets, exempt, where),
                        redact_value(value[0], value[1])]
            return [self._copy(v, secrets, exempt, f"{where}[{i}]") for i, v in enumerate(value)]
        raise TypeError(f"value of type {type(value).__name__} at {where} is not JSON-able")


# --------------------------------------------------------------------------------------- drafts


@dataclass(frozen=True, slots=True)
class EventDraft:
    """An event before the journal assigns ``seq``/``epoch``/``ts``/``test``.

    Constructing one validates source, kind, entity path and the entity fields, so a bad event
    fails in the emitting process, not later in ``control``.
    """

    source: str
    kind: str
    data: Mapping[str, Any] | None = None
    entity: str | None = None
    state: Mapping[str, Any] | None = None
    deleted: bool = False
    correlation: str | None = None

    def __post_init__(self) -> None:
        _validate_source(self.source)
        _validate_kind(self.kind)
        if self.data is not None and not isinstance(self.data, Mapping):
            raise TypeError("event data must be a mapping")
        if self.correlation is not None and not isinstance(self.correlation, str):
            raise TypeError("correlation must be a string")
        if self.entity is None:
            if self.state is not None or self.deleted:
                raise ValueError("state/deleted given without an entity")
            return
        validate_entity_path(self.entity)
        if self.deleted:
            if self.state is not None:
                raise ValueError("an entity change is either a state snapshot or deleted, not both")
        else:
            if not isinstance(self.state, Mapping):
                raise ValueError("an entity change needs a state mapping or deleted=True")
            if RESERVED_STATE_KEY in self.state:
                raise ValueError(f"top-level key {RESERVED_STATE_KEY!r} is reserved in state")

    def to_dict(self) -> JsonDict:
        out: JsonDict = {"source": self.source, "kind": self.kind}
        if self.data:
            out["data"] = self.data
        if self.correlation is not None:
            out["correlation"] = self.correlation
        if self.entity is not None:
            out["entity"] = self.entity
            if self.deleted:
                out["deleted"] = True
            else:
                out["state"] = self.state
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EventDraft:
        if not isinstance(raw, Mapping):
            raise TypeError("event must be a JSON object")
        unknown = set(raw) - {"source", "kind", "data", "entity", "state", "deleted", "correlation"}
        if unknown:
            raise ValueError(f"unknown event fields: {sorted(unknown)}")
        return cls(
            source=raw.get("source"),  # type: ignore[arg-type]
            kind=raw.get("kind"),  # type: ignore[arg-type]
            data=raw.get("data"),
            entity=raw.get("entity"),
            state=raw.get("state"),
            deleted=bool(raw.get("deleted", False)),
            correlation=raw.get("correlation"),
        )


# -------------------------------------------------------------------------------------- journal

EPOCH_KIND = "control.epoch.bumped"
TEST_STARTED_KIND = "control.test.started"
TEST_CLEARED_KIND = "control.test.cleared"


class JournalCorrupt(RuntimeError):
    pass


class _Keep:
    """Sentinel: keep the current test id."""


class Journal:
    """Thread-safe, asyncio-friendly append-only journal.

    ``path=None`` keeps it in memory only. With a path, each event is one JSON line; the file is
    flushed to the OS on every append and fsynced when ``fsync=True``. Reopening recovers
    ``seq``/``epoch``/``test``; a truncated last line (crash mid-write) is cut off.
    Listeners added with :meth:`add_listener` run synchronously, in seq order, under the append
    lock (the store uses this to stay strongly consistent with the journal).
    """

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        fsync: bool = False,
        redactor: Redactor | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.fsync = fsync
        self.redactor = redactor or Redactor()
        self._clock = clock
        self._lock = threading.RLock()
        self._events: list[Event] = []
        self._epoch = 1
        self._test: str | None = None
        self._listeners: list[Listener] = []
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []
        self._file: BinaryIO | None = None
        if self.path is not None:
            self._open_file(self.path)

    # -- persistence

    def _open_file(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")  # noqa: SIM115 - kept open for the journal's lifetime
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            raise RuntimeError(f"journal {path} is already open in another process") from None
        fh.seek(0)
        raw = fh.read()
        good_end = 0
        lines = raw.split(b"\n")
        for i, line in enumerate(lines):
            is_last = i == len(lines) - 1
            if not line:
                if not is_last:
                    good_end += 1
                continue
            try:
                if is_last:
                    raise ValueError("no trailing newline")
                event = Event.from_dict(json.loads(line))
            except (ValueError, KeyError, TypeError) as exc:
                if is_last or all(not rest for rest in lines[i + 1 :]):
                    break  # truncated tail: drop it
                raise JournalCorrupt(f"{path}: bad line {i + 1}: {exc}") from exc
            if event.seq != len(self._events) + 1:
                raise JournalCorrupt(f"{path}: line {i + 1} has seq {event.seq}")
            self._events.append(event)
            good_end += len(line) + 1
        if good_end < len(raw):
            fh.truncate(good_end)
        fh.seek(0, os.SEEK_END)
        if self._events:
            self._epoch = self._events[-1].epoch
            self._test = self._events[-1].test
        self._file = fh

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None

    # -- properties

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def test(self) -> str | None:
        return self._test

    @property
    def last_seq(self) -> int:
        return len(self._events)

    def add_listener(self, listener: Listener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def register_secret(self, value: str) -> None:
        self.redactor.register_secret(value)

    # -- append

    def append(
        self,
        source: str,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        entity: str | None = None,
        state: Mapping[str, Any] | None = None,
        deleted: bool = False,
        correlation: str | None = None,
    ) -> Event:
        draft = EventDraft(source, kind, data, entity, state, deleted, correlation)
        return self.append_many([draft])[0]

    def append_many(
        self, drafts: Sequence[EventDraft], *, exempt_keys: Iterable[str] = ()
    ) -> list[Event]:
        """Append drafts atomically: they get consecutive seqs and are all-or-nothing.

        ``exempt_keys`` adds redaction exemptions for these drafts (sinks pass theirs here)."""
        exempt = tuple(exempt_keys)
        redact = self.redactor.redact
        prepared = [
            (
                d,
                redact(dict(d.data or {}), exempt_keys=exempt),
                None if d.state is None else redact(d.state, exempt_keys=exempt),
            )
            for d in drafts
        ]
        with self._lock:
            return [self._append_locked(d, data, state) for d, data, state in prepared]

    def _append_locked(
        self,
        d: EventDraft,
        data: JsonDict,
        state: JsonDict | None,
        *,
        epoch: int | None = None,
        test: Any = _Keep,
    ) -> Event:
        event = Event(
            seq=len(self._events) + 1,
            epoch=self._epoch if epoch is None else epoch,
            ts=format_ts(self._clock()),
            source=d.source,
            kind=d.kind,
            data=data,
            entity=d.entity,
            state=state,
            deleted=d.deleted,
            test=self._test if test is _Keep else test,
            correlation=d.correlation,
        )
        if self._file is not None:
            self._file.write(event.to_json().encode() + b"\n")
            self._file.flush()
            if self.fsync:
                os.fsync(self._file.fileno())
        self._events.append(event)
        if event.epoch != self._epoch:
            self._epoch = event.epoch
        self._test = event.test
        for listener in self._listeners:
            listener(event)
        self._notify_locked()
        return event

    def _append_control(
        self, kind: str, data: JsonDict, *, epoch: int | None = None, test: Any = _Keep
    ) -> Event:
        d = EventDraft("control", kind, data)
        with self._lock:
            return self._append_locked(d, data, None, epoch=epoch, test=test)

    def bump_epoch(self) -> Event:
        """Start a new epoch; records ``control.epoch.bumped`` (the first event of the epoch)."""
        with self._lock:
            old = self._epoch
            return self._append_control(EPOCH_KIND, {"previous": old}, epoch=old + 1)

    def set_test(self, test_id: str | None) -> Event:
        """Set or clear the current test id; records ``control.test.started``/``.cleared``."""
        if test_id is not None and (not isinstance(test_id, str) or not test_id):
            raise ValueError("test id must be a non-empty string or None")
        with self._lock:
            if test_id is None:
                return self._append_control(TEST_CLEARED_KIND, {"previous": self._test}, test=None)
            return self._append_control(TEST_STARTED_KIND, {"test": test_id}, test=test_id)

    # -- read

    def read(self, after_seq: int = 0, limit: int | None = None) -> list[Event]:
        """Events with ``seq > after_seq``, oldest first, at most ``limit``."""
        start = max(after_seq, 0)
        with self._lock:
            end = len(self._events) if limit is None else min(len(self._events), start + limit)
            return self._events[start:end]

    def __iter__(self) -> Iterator[Event]:
        return iter(self.read())

    async def wait_for(
        self, after_seq: int, timeout: float, limit: int | None = None
    ) -> list[Event]:
        """Like :meth:`read`, but wait up to ``timeout`` seconds for at least one event."""
        events = self.read(after_seq, limit)
        if events or timeout <= 0:
            return events
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        with self._lock:
            if len(self._events) > after_seq:
                return self.read(after_seq, limit)
            self._waiters.append((loop, fut))
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(fut, timeout)
        finally:
            with self._lock:
                self._waiters = [w for w in self._waiters if w[1] is not fut]
        return self.read(after_seq, limit)

    async def follow(self, after_seq: int = 0, *, batch: int = 1000) -> AsyncIterator[Event]:
        """Async iterator over all events after ``after_seq``, forever (cancel to stop)."""
        cursor = after_seq
        while True:
            for event in await self.wait_for(cursor, 30.0, batch):
                cursor = event.seq
                yield event

    def _notify_locked(self) -> None:
        waiters, self._waiters = self._waiters, []
        for loop, fut in waiters:
            with contextlib.suppress(RuntimeError):  # loop closed
                loop.call_soon_threadsafe(_resolve, fut)


def _resolve(fut: asyncio.Future[None]) -> None:
    if not fut.done():
        fut.set_result(None)
