"""The facades behind ``yard.github``, ``yard.mocks``, ``yard.events`` and ``yard.state``."""

from __future__ import annotations

import fnmatch
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import yaml

from mockyard.core import timing
from mockyard.mocks.client import MocksClient
from mockyard_emulators.core.client import AdminClient
from mockyard_emulators.core.http import trust_env
from mockyard_emulators.core.journal import Event, entity_path, validate_entity_path
from mockyard_emulators.core.service import FaultsClient, InjectedFault
from mockyard_emulators.ghes.client import CommitResult, FileContent, GhesAdmin, GhesError

if TYPE_CHECKING:
    from mockyard.testing.yard import Yard


class WaitTimeout(AssertionError):
    """A wait ran out of time; the message includes the last value (or error) seen."""


@timing.timed_wait
def wait_until(
    probe: Callable[[], Any],
    predicate: Callable[[Any], Any] | None = None,
    *,
    description: str | None = None,
    timeout: float = 10.0,
    interval: float = 0.1,
) -> Any:
    """Call ``probe`` until ``predicate(value)`` (default: the value itself) is truthy and return
    the value. Exceptions from ``probe`` count as "not yet". On timeout raise
    :class:`WaitTimeout` naming ``description`` and the last value or exception."""
    deadline = time.monotonic() + timeout
    last: Any = None
    error: BaseException | None = None
    attempts = 0
    while True:
        attempts += 1
        try:
            last = probe()
            error = None
            if (predicate(last) if predicate is not None else last):
                return last
        except Exception as exc:  # noqa: BLE001 - reported below
            error = exc
        if time.monotonic() >= deadline:
            what = description or getattr(probe, "__name__", "condition")
            seen = (f"last error: {type(error).__name__}: {error}" if error is not None
                    else f"last value: {_short(last)}")
            raise WaitTimeout(
                f"timed out after {timeout:g}s ({attempts} attempts) waiting for {what}; {seen}"
            ) from error
        time.sleep(interval)


def _short(value: Any, limit: int = 2000) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + f"... ({len(text)} chars)"


def _repo(repo: str) -> tuple[str, str]:
    owner, sep, name = repo.partition("/")
    if not sep or not owner or not name or "/" in name:
        raise ValueError(f"repository must be 'owner/name', got {repo!r}")
    return owner, name


# ------------------------------------------------------------------------------------- GitHub


def _rsa_private_numbers(pem: str) -> tuple[int, int]:
    """``(n, d)`` of a PEM RSA private key (PKCS#1 ``RSA PRIVATE KEY`` or PKCS#8
    ``PRIVATE KEY``, as ``openssl genrsa`` writes them)."""
    import base64

    from mockyard_emulators.ghes.jwt import _der

    body = "".join(line for line in pem.strip().splitlines() if not line.startswith("-----"))
    der = base64.b64decode(body)
    _, seq, _ = _der(der, 0)
    _, _version, pos = _der(seq, 0)
    tag, value, nxt = _der(seq, pos)
    if tag == 0x30:  # PKCS#8: AlgorithmIdentifier, then the PKCS#1 key in an OCTET STRING
        _, inner, _ = _der(seq, nxt)
        _, seq, _ = _der(inner, 0)
        _, _version, pos = _der(seq, 0)
        tag, value, nxt = _der(seq, pos)
    n = int.from_bytes(value, "big")
    _, _e, pos = _der(seq, nxt)
    _, d, _ = _der(seq, pos)
    return n, int.from_bytes(d, "big")


def signed_app_jwt(app_id: int | str, private_key: str | Path, *, lifetime: int = 540) -> str:
    """An App JWT signed RS256 with the App's private key (PEM text or a file), as GHES's
    ``auth.strict`` verifies it."""
    import base64
    import hashlib
    import json

    text = str(private_key)
    if "-----BEGIN" not in text:
        text = Path(text).expanduser().read_text()
    n, d = _rsa_private_numbers(text)

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    now = int(time.time())
    claims = {"iat": now - 30, "exp": now + lifetime, "iss": str(app_id)}
    signing = (b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "."
               + b64(json.dumps(claims, separators=(",", ":")).encode()))
    size = (n.bit_length() + 7) // 8
    digest = (bytes.fromhex("3031300d060960864801650304020105000420")
              + hashlib.sha256(signing.encode()).digest())
    block = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    signature = pow(int.from_bytes(block, "big"), d, n).to_bytes(size, "big")
    return f"{signing}.{b64(signature)}"


_STRICT_HINT = ("GHES auth.strict rejects the facade's unsigned App JWT: give it the App's "
                "private key, yard.github.app_key({app_id}, 'path/to/key.pem')")


class AppAuthError(GhesError):
    """An App call GHES refused (401), with the way out."""

    def __init__(self, error: GhesError, hint: str) -> None:  # noqa: D107
        RuntimeError.__init__(self, f"{error}; {hint}")
        self.status, self.body = error.status, error.body


class GitHub:
    """``yard.github``: the GHES emulator. Repositories are ``"owner/name"`` strings.
    ``app_keys`` (or :meth:`app_key`): App private keys; App calls are then signed (GHES
    ``auth.strict``), otherwise they carry an unsigned JWT."""

    def __init__(self, base_url: str, admin: GhesAdmin | None = None, *,
                 app_keys: Mapping[int, str | Path] | None = None) -> None:
        self.url = base_url.rstrip("/")
        self.admin = admin or GhesAdmin(self.url)
        self.app_keys: dict[int, str | Path] = {int(k): v for k, v in (app_keys or {}).items()}

    def app_key(self, app_id: int, private_key: str | Path) -> None:
        """Sign this App's JWTs with ``private_key`` (PEM text or a file)."""
        self.app_keys[int(app_id)] = private_key

    def app_jwt(self, app_id: int) -> str:
        key = self.app_keys.get(int(app_id))
        return self.admin.app_jwt(app_id) if key is None else signed_app_jwt(app_id, key)

    def _as_app(self, app_id: int, method: str, path: str, **kw: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.app_jwt(app_id)}"}
        try:
            return self.admin.api(method, path, headers=headers, **kw)
        except GhesError as exc:
            if exc.status == 401 and int(app_id) not in self.app_keys:
                raise AppAuthError(exc, _STRICT_HINT.format(app_id=app_id)) from exc
            raise

    @property
    def api_url(self) -> str:
        """REST base, e.g. for ``GITHUB_API_URL`` or Octokit's ``baseUrl``."""
        return self.url + "/api/v3"

    def clone_url(self, repo: str, *, token: str | None = None) -> str:
        owner, name = _repo(repo)
        scheme, _, rest = self.url.partition("://")
        auth = f"x-access-token:{token}@" if token else ""
        return f"{scheme}://{auth}{rest}/{owner}/{name}.git"

    def api(self, method: str, path: str, **kw: Any) -> Any:
        return self.admin.api(method, path, **kw)

    # -- repositories

    def repo(self, repo: str) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.api("GET", f"/repos/{owner}/{name}"))

    def create_repo(self, repo: str, files: Mapping[str, FileContent] | str | Path | None = None,
                    *, private: bool = False, description: str | None = None,
                    branch: str | None = None, message: str = "Initial commit"
                    ) -> dict[str, Any]:
        """Create ``owner/name``; ``files`` (mapping or directory) becomes the first commit."""
        owner, name = _repo(repo)
        return dict(self.admin.create_repo(owner, name, private=private,
                                           description=description, files=files,
                                           branch=branch, message=message))

    def commit(self, repo: str, files: Mapping[str, FileContent] | str | Path, *,
               message: str = "Update files", branch: str | None = None) -> CommitResult:
        """One commit writing (or with ``None`` deleting) each path; a directory adds all its
        files. A missing branch is created from the default branch."""
        owner, name = _repo(repo)
        if isinstance(files, str | Path):
            from mockyard_emulators.ghes.client import read_tree

            content: Mapping[str, FileContent] = read_tree(files)
        else:
            content = files
        return self.admin.commit_files(owner, name, content, message=message, branch=branch)

    def create_branch(self, repo: str, branch: str, *, from_ref: str | None = None) -> str:
        owner, name = _repo(repo)
        return self.admin.create_branch(owner, name, branch, from_ref=from_ref)

    def branch_sha(self, repo: str, branch: str) -> str | None:
        owner, name = _repo(repo)
        return self.admin.branch_sha(owner, name, branch)

    # -- pull requests

    def open_pr(self, repo: str, *, head: str, base: str | None = None, title: str = "Change",
                body: str | None = None) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.admin.open_pr(owner, name, head=head, base=base, title=title,
                                       body=body))

    def pull(self, repo: str, number: int) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.api("GET", f"/repos/{owner}/{name}/pulls/{number}"))

    def merge_pr(self, repo: str, number: int, *, method: str = "merge",
                 sha: str | None = None) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.admin.merge_pr(owner, name, number, method=method, sha=sha))

    def close_pr(self, repo: str, number: int) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.admin.close_pr(owner, name, number))

    def comment(self, repo: str, number: int, body: str) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.admin.comment(owner, name, number, body))

    def update_branch(self, repo: str, number: int, *,
                      expected_head_sha: str | None = None) -> dict[str, Any]:
        """Merge the base into the PR's head branch (``pulls/{n}/update-branch``)."""
        owner, name = _repo(repo)
        return dict(self.admin.update_branch(owner, name, number,
                                             expected_head_sha=expected_head_sha))

    def commit_pulls(self, repo: str, sha: str) -> list[dict[str, Any]]:
        """The pull requests associated with a commit (``commits/{sha}/pulls``)."""
        owner, name = _repo(repo)
        return list(self.admin.commit_pulls(owner, name, sha))

    # -- labels and releases

    def create_label(self, repo: str, label: str, *, color: str | None = None,
                     description: str | None = None) -> dict[str, Any]:
        owner, name = _repo(repo)
        return dict(self.admin.create_label(owner, name, label, color=color,
                                            description=description))

    def add_labels(self, repo: str, number: int, *labels: str) -> list[dict[str, Any]]:
        """Label a PR (missing labels are created); raises ``pull_request`` ``labeled``."""
        owner, name = _repo(repo)
        return list(self.admin.add_labels(owner, name, number, list(labels)))

    def remove_label(self, repo: str, number: int, label: str) -> list[dict[str, Any]]:
        owner, name = _repo(repo)
        return list(self.admin.remove_label(owner, name, number, label))

    def create_release(self, repo: str, tag: str, /, **fields: Any) -> dict[str, Any]:
        """A release of ``tag`` (created at ``target_commitish`` when missing and not a
        draft); ``fields`` as the REST body (``name``, ``body``, ``draft``, ...)."""
        owner, name = _repo(repo)
        return dict(self.admin.create_release(owner, name, tag, **fields))

    def release(self, repo: str, tag: str) -> dict[str, Any] | None:
        """The published release of ``tag``, or ``None``."""
        owner, name = _repo(repo)
        return self.admin.release_by_tag(owner, name, tag)

    # -- apps and webhooks

    def installation_token(self, app_id: int, installation_id: int, *,
                           repositories: list[str] | None = None,
                           permissions: dict[str, str] | None = None) -> str:
        """A ``ghs_`` token through the public endpoint (signed with the App's key when the
        facade has it); under ``auth.strict`` without the key, through the admin API."""
        body: dict[str, Any] = {}
        if repositories is not None:
            body["repositories"] = repositories
        if permissions is not None:
            body["permissions"] = permissions
        path = f"/app/installations/{installation_id}/access_tokens"
        try:
            return str(self._as_app(app_id, "POST", path, json=body)["token"])
        except GhesError as exc:
            if exc.status != 401 or int(app_id) in self.app_keys:
                raise
            return self.admin.admin_installation_token(app_id, installation_id, **body)

    def set_app_webhook(self, app_id: int, url: str | None, *, secret: str | None = None,
                        content_type: str | None = None) -> dict[str, Any]:
        """Point an App's webhook somewhere (reset restores the configured one); under
        ``auth.strict`` this needs the App's key (:meth:`app_key`)."""
        body: dict[str, Any] = {"url": url}
        if secret is not None:
            body["secret"] = secret
        if content_type is not None:
            body["content_type"] = content_type
        return dict(self._as_app(app_id, "PATCH", "/app/hook/config", json=body))

    def deliveries(self, *, event: str | None = None, action: str | None = None,
                   app_id: int | None = None, status: str | None = None,
                   after: int | None = None) -> list[dict[str, Any]]:
        return self.admin.deliveries(event=event, action=action, app_id=app_id, status=status,
                                     after=after)

    @timing.timed_wait
    def wait_for_delivery(self, *, event: str, action: str | None = None,
                          app_id: int | None = None, timeout: float = 10.0,
                          after: int | None = None) -> dict[str, Any]:
        return self.admin.wait_for_delivery(event=event, action=action, app_id=app_id,
                                            timeout=timeout, after=after)

    def drain_webhooks(self, timeout: float = 30.0) -> bool:
        return self.admin.drain_webhooks(timeout)

    def redeliver(self, delivery_id: int) -> str:
        return self.admin.redeliver(delivery_id)

    def ping(self, app_id: int) -> str:
        return self.admin.ping(app_id)

    def create_hook(self, target: str, *, url: str,
                    events: list[str] | tuple[str, ...] = ("push",), secret: str | None = None,
                    content_type: str = "json", active: bool = True) -> dict[str, Any]:
        """An organization (``"acme"``) or repository (``"acme/app"``) webhook; it is pinged."""
        owner, _, name = target.partition("/")
        return dict(self.admin.create_hook(owner, name or None, url=url, events=events,
                                           secret=secret, content_type=content_type,
                                           active=active))

    # -- branch protection and reviews

    def protect_branch(self, repo: str, branch: str = "main", *,
                       required_checks: list[str] | None = None, strict: bool = False,
                       required_reviews: int | None = None, enforce_admins: bool = False,
                       **settings: Any) -> dict[str, Any]:
        """``yard.github.protect_branch("acme/app", required_checks=["ci"])``; see
        :meth:`GhesAdmin.protect_branch`."""
        owner, name = _repo(repo)
        return dict(self.admin.protect_branch(
            owner, name, branch, required_checks=required_checks, strict=strict,
            required_reviews=required_reviews, enforce_admins=enforce_admins, **settings))

    def unprotect_branch(self, repo: str, branch: str = "main") -> None:
        owner, name = _repo(repo)
        self.admin.unprotect_branch(owner, name, branch)

    def review_pr(self, repo: str, number: int, event: str = "APPROVE", *,
                  body: str | None = None, token: str | None = None) -> dict[str, Any]:
        """Review a PR as the facade's identity, or as the user of ``token``."""
        owner, name = _repo(repo)
        if token is None:
            return dict(self.admin.review_pr(owner, name, number, event, body=body))
        return dict(self.api("POST", f"/repos/{owner}/{name}/pulls/{number}/reviews",
                             json={"event": event, "body": body},
                             headers={"Authorization": f"token {token}"}))

    # -- checks and commit statuses

    def check_runs(self, repo: str, ref: str, *, name: str | None = None,
                   status: str | None = None, app_id: int | None = None,
                   filter: str = "latest") -> list[dict[str, Any]]:  # noqa: A002
        owner, rname = _repo(repo)
        return self.admin.check_runs(owner, rname, ref, check_name=name, status=status,
                                     app_id=app_id, filter=filter)

    def check_run(self, repo: str, run_id: int) -> dict[str, Any]:
        owner, rname = _repo(repo)
        return dict(self.admin.check_run(owner, rname, run_id))

    @timing.timed_wait
    def wait_for_check(self, repo: str, ref: str, *, name: str, status: str | None = None,
                       conclusion: str | None = None, timeout: float = 10.0) -> dict[str, Any]:
        """Wait until the latest check run ``name`` on ``ref`` has ``status``/``conclusion``
        (default: completed)."""
        owner, rname = _repo(repo)
        return self.admin.wait_for_check(owner, rname, ref, check_name=name, status=status,
                                         conclusion=conclusion, timeout=timeout)

    def request_check_action(self, repo: str, run_id: int, identifier: str, *,
                             sender: str | None = None) -> None:
        """Simulate a user clicking a check run's action button (``requested_action``)."""
        owner, rname = _repo(repo)
        self.admin.request_check_action(owner, rname, run_id, identifier, sender=sender)

    def statuses(self, repo: str, ref: str) -> list[dict[str, Any]]:
        owner, rname = _repo(repo)
        return list(self.admin.statuses(owner, rname, ref))

    def combined_status(self, repo: str, ref: str) -> dict[str, Any]:
        owner, rname = _repo(repo)
        return dict(self.admin.combined_status(owner, rname, ref))

    def close(self) -> None:
        self.admin.close()


# -------------------------------------------------------------------------------------- mocks


class Mocks(MocksClient):
    """``yard.mocks``: :class:`~mockyard.mocks.MocksClient` plus URL helpers."""

    def __init__(self, base_url: str, *, served: Callable[[], Any] | None = None,
                 ca_file: Path | None = None, **kw: Any) -> None:
        super().__init__(base_url, **kw)
        self.base_url = base_url.rstrip("/")
        self._served = served
        self._ca_file = ca_file

    @property
    def ca_file(self) -> Path:
        """The environment CA (``ca.pem``) an application trusts for HTTPS to mocks (cluster
        backend: the CA on this machine, as in ConfigMap ``mockyard-ca``)."""
        if self._ca_file is not None:
            return self._ca_file
        return Path(self._need_served().ca)

    @property
    def proxy_url(self) -> str:
        """The serve proxy port (what ``HTTPS_PROXY``/``HTTP_PROXY`` point at; ``yard.env()``
        sets them all)."""
        return str(self._need_served().proxy)

    def _need_served(self) -> Any:
        if self._served is None:
            raise RuntimeError("this Mocks client was not made by the yard fixture")
        return self._served()

    def url(self, name: str, path: str = "/") -> str:
        """A URL reaching mock ``name`` from this machine, by path prefix (``/_/<name>``);
        in a cluster the application uses the mock's hostname instead."""
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}/_/{name}{path}"


# ------------------------------------------------------------------------------------- events


def _lookup(data: Mapping[str, Any], dotted: str) -> Any:
    value: Any = data
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return _MISSING
        value = value[part]
    return value


_MISSING = object()


def event_matches(event: Event, *, kind: str | None = None, source: str | None = None,
                  where: Callable[[Event], Any] | Mapping[str, Any] | None = None) -> bool:
    """``kind``/``source`` are exact or glob (``ghes.pull_request.*``); ``where`` is a predicate
    on the event or a mapping of (dotted) ``data`` keys to values; the keys ``entity``,
    ``correlation`` and ``test`` match those event fields."""
    if kind is not None and not fnmatch.fnmatchcase(event.kind, kind):
        return False
    if source is not None and not fnmatch.fnmatchcase(event.source, source):
        return False
    if where is None:
        return True
    if callable(where):
        return bool(where(event))
    for key, expected in where.items():
        if key in ("entity", "correlation", "test"):
            actual = getattr(event, key)
        else:
            actual = _lookup(event.data, key)
        if actual != expected:
            return False
    return True


class Events:
    """``yard.events``: the journal of the current test (strongly consistent, admin API)."""

    def __init__(self, admin: AdminClient, yard: Yard) -> None:
        self._admin = admin
        self._yard = yard

    def since(self) -> int:
        """A marker: the journal position now. Pass it as ``since=`` to see only later events."""
        return self._admin.watermark().journal

    def _start(self, since: int | None) -> int:
        if since is not None:
            return since
        return max(self._yard.epoch_start - 1, 0)

    def list(self, *, kind: str | None = None, source: str | None = None,
             where: Callable[[Event], Any] | Mapping[str, Any] | None = None,
             since: int | None = None) -> list[Event]:
        """Matching events after ``since`` (default: since this test's reset)."""
        out: list[Event] = []
        cursor = self._start(since)
        while True:
            page = self._admin.events(cursor, limit=5000)
            out += [e for e in page.events if event_matches(e, kind=kind, source=source,
                                                              where=where)]
            if not page.events or page.events[-1].seq >= page.last_seq:
                return out
            cursor = page.events[-1].seq

    def __iter__(self) -> Iterator[Event]:
        return iter(self.list())

    @timing.timed_wait
    def wait_for(self, *, kind: str | None = None, source: str | None = None,
                 where: Callable[[Event], Any] | Mapping[str, Any] | None = None,
                 since: int | None = None, timeout: float = 10.0) -> Event:
        """The first matching event after ``since`` (default: this test's reset), waiting up
        to ``timeout`` seconds (long-poll; no busy loop)."""
        cursor = self._start(since)
        deadline = time.monotonic() + timeout
        seen: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            page = self._admin.events(cursor, limit=1000, wait=max(min(remaining, 5.0), 0.0))
            for event in page.events:
                if event_matches(event, kind=kind, source=source, where=where):
                    return event
                seen.append(f"{event.seq}:{event.kind}")
            if page.events:
                cursor = page.events[-1].seq
            if time.monotonic() >= deadline:
                wanted = ", ".join(f"{k}={v!r}" for k, v in
                                   (("kind", kind), ("source", source), ("where", where))
                                   if v is not None) or "any event"
                raise WaitTimeout(
                    f"no event matching {wanted} after seq {self._start(since)} within "
                    f"{timeout:g}s; {len(seen)} other event(s) seen, last: {seen[-10:]}"
                )


# -------------------------------------------------------------------------------------- state


def to_entity(*parts: str | int) -> str:
    """``("ghes", "repos", "acme", "app")`` -> quoted entity path; a single ``"a/b/c"`` (or
    ``"a/b/c.yaml"``) is taken as an already-built path."""
    if len(parts) == 1 and isinstance(parts[0], str) and "/" in parts[0]:
        path = parts[0].removesuffix(".yaml").strip("/")
        return validate_entity_path(path)
    return entity_path(*parts)


class State:
    """``yard.state``: the projected ``state/`` tree (files) and entities (admin API)."""

    def __init__(self, admin: AdminClient, control: httpx.Client, state_dir: Path | None
                 ) -> None:
        self._admin = admin
        self._control = control
        self._dir = state_dir

    @property
    def path(self) -> Path:
        if self._dir is None:
            raise FileNotFoundError(
                "this backend has no state directory on this machine; use "
                "yard.state.entity(...) (admin API) instead of file reads"
            )
        return self._dir

    def file(self, *entity: str | int) -> Path:
        return self.path / f"{to_entity(*entity)}.yaml"

    def sync(self, timeout: float = 10.0) -> int:
        """Flush every component's sink, then wait until the projector wrote everything up to
        the journal position. Returns that seq."""
        resp = self._control.post("/__admin/flush", timeout=timeout)
        resp.raise_for_status()
        seq = int(resp.json()["seq"])
        wait_until(lambda: self._admin.watermark(),
                   lambda w: w.projected is None or w.projected >= seq,
                   description=f"state/ projected up to seq {seq}", timeout=timeout,
                   interval=0.02)
        return seq

    def read(self, *entity: str | int, sync: bool = True) -> dict[str, Any]:
        """The entity's YAML file, parsed (consistent with the journal as of this call)."""
        target = self.file(*entity)
        if sync:
            self.sync()
        try:
            data = yaml.safe_load(target.read_text())
        except FileNotFoundError:
            parent = target.parent
            near = sorted(p.name for p in parent.iterdir()) if parent.is_dir() else []
            raise FileNotFoundError(
                f"no state file {target.relative_to(self.path)}"
                + (f"; {parent.relative_to(self.path)}/ has {near[:20]}" if near else "")
            ) from None
        return dict(data or {})

    @timing.timed_wait
    def wait(self, *entity: str | int, predicate: Callable[[dict[str, Any]], Any] | None = None,
             timeout: float = 10.0) -> dict[str, Any]:
        """Wait until the entity's file exists (and satisfies ``predicate``); return it."""
        name = to_entity(*entity)
        return dict(wait_until(lambda: self.read(name), predicate,
                               description=f"state file {name}.yaml", timeout=timeout,
                               interval=0.05))

    def entity(self, *entity: str | int) -> dict[str, Any] | None:
        """The entity's current snapshot from the admin API (strongly consistent), or None."""
        record = self._admin.entity(to_entity(*entity))
        return None if record is None else dict(record.state)

    def entities(self, prefix: str = "") -> dict[str, dict[str, Any]]:
        return {r.path: dict(r.state) for r in self._admin.entities(prefix)}


# ---------------------------------------------------------------------------------- spinnaker

_SPIN_FINISHED = frozenset({"SUCCEEDED", "TERMINAL", "CANCELED", "STOPPED"})


class SpinnakerError(AssertionError):
    """A Gate call failed or an execution did not end as expected."""


class SpinnakerExecution:
    """One execution (Orca JSON as ``GET /pipelines/{id}`` returns it), refreshed on demand."""

    def __init__(self, spinnaker: Spinnaker, data: Mapping[str, Any]) -> None:
        self._spin = spinnaker
        self.data: dict[str, Any] = dict(data)

    @property
    def id(self) -> str:
        return str(self.data["id"])

    @property
    def status(self) -> str:
        return str(self.data.get("status"))

    def refresh(self) -> SpinnakerExecution:
        self.data = self._spin.execution(self.id).data
        return self

    def stages(self, *, name: str | None = None, type: str | None = None  # noqa: A002
               ) -> list[dict[str, Any]]:
        return [s for s in self.data.get("stages") or []
                if (name is None or s.get("name") == name)
                and (type is None or s.get("type") == type)]

    def stage(self, name: str) -> dict[str, Any]:
        found = self.stages(name=name) or [s for s in self.data.get("stages") or []
                                           if s.get("refId") == name]
        if not found:
            names = [s.get("name") for s in self.data.get("stages") or []]
            raise SpinnakerError(f"execution {self.id} has no stage {name!r} (stages: {names})")
        return found[0]

    def assert_stage(self, name: str, status: str | None = None) -> dict[str, Any]:
        stage = self.stage(name)
        if status is not None and stage.get("status") != status:
            ctx = stage.get("context") or {}
            detail = ctx.get("exception") or (ctx.get("webhook") or {}).get("error")
            raise SpinnakerError(f"stage {name!r} of {self.id} is {stage.get('status')}, "
                                 f"expected {status}; {_short(detail, 600)}")
        return stage

    @timing.timed_wait
    def wait(self, *, timeout: float = 30.0, expected_status: str | None = None
             ) -> SpinnakerExecution:
        wait_until(lambda: self.refresh().status, lambda s: s in _SPIN_FINISHED,
                   description=f"execution {self.id} to finish", timeout=timeout,
                   interval=0.05)
        if expected_status is not None and self.status != expected_status:
            summary = [(s.get("name"), s.get("status")) for s in self.stages()]
            raise SpinnakerError(f"execution {self.id} ended {self.status}, expected "
                                 f"{expected_status}; stages: {summary}")
        return self

    def events(self, type: str | None = None) -> list[dict[str, Any]]:  # noqa: A002
        """Echo deliveries (one per attempt and endpoint) for this execution."""
        return self._spin.echo(execution=self.id, type=type)

    def applied(self, account: str | None = None) -> list[dict[str, Any]]:
        """Objects this execution applied (the emulator's ledger)."""
        return [r for r in self._spin.applied(account) if r.get("execution") == self.id]


def client_cert(cert: Any, key: str | Path | None = None,
                ca: str | Path | None = None) -> Any:
    """A Gate x509 client certificate: an ``x509.ClientCert``, the files of ``mockyard
    spinnaker x509 issue`` (``cert``, ``key``, ``ca``), or a folder holding them (the
    environment's ``.mockyard/<env>/kubeconfig/spinnaker-x509/<namespace>.<secret>/``:
    ``client.pem``, ``client-key.pem``, ``ca.pem``)."""
    from mockyard_emulators.spinnaker.x509 import CA_CERT, ClientCert

    if isinstance(cert, ClientCert):
        return cert
    path = Path(cert).expanduser()
    if path.is_dir():
        return ClientCert(path / "client.pem", path / "client-key.pem", path / CA_CERT)
    if key is None:
        raise ValueError("client_cert: give the key file too (or a folder)")
    key_path = Path(key).expanduser()
    return ClientCert(path, key_path, Path(ca).expanduser() if ca else path.parent / CA_CERT)


class _AdminSplit(httpx.BaseTransport):
    """Gate calls over the x509 port, the emulator's admin paths (``/__...``) over its plain
    port (they are not Gate's)."""

    def __init__(self, tls: httpx.BaseTransport, plain: httpx.BaseTransport,
                 admin_url: httpx.URL) -> None:
        self.tls, self.plain, self.admin_url = tls, plain, admin_url

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/__"):
            request.url = request.url.copy_with(scheme=self.admin_url.scheme,
                                                host=self.admin_url.host,
                                                port=self.admin_url.port)
            request.headers["host"] = self.admin_url.netloc.decode()
            return self.plain.handle_request(request)
        return self.tls.handle_request(request)

    def close(self) -> None:
        self.tls.close()
        self.plain.close()


class Spinnaker:
    """``yard.spinnaker``: the Spinnaker emulator's Gate API plus its admin API. With
    ``cert`` (:func:`client_cert`) Gate calls go to the x509 API port (``x509_url``, default
    the one ``GET /__spinnaker/auth`` reports) with that client certificate."""

    def __init__(self, base_url: str, *, timeout: float = 30.0,
                 auth: tuple[str, str] | None = None, cert: Any = None,
                 x509_url: str | None = None) -> None:
        self.url = base_url.rstrip("/")
        self.timeout = timeout
        self.cert = cert
        if cert is None:
            self.gate = httpx.Client(base_url=self.url, timeout=timeout,
                                     trust_env=trust_env(self.url), auth=auth)
            return
        if x509_url is None:
            with httpx.Client(base_url=self.url, timeout=timeout,
                              trust_env=trust_env(self.url)) as plain:
                x509_url = ((plain.get("/__spinnaker/auth").json() or {}).get("x509")
                            or {}).get("url")
            if not x509_url:
                raise SpinnakerError("the emulator has no x509 port listening "
                                     "(GET /__spinnaker/auth); enable x509 in auth.yaml")
        self.x509_url = x509_url.rstrip("/")
        # httpx 0.28 drops cert= when verify is a path: one SSLContext with both
        tls = httpx.HTTPTransport(verify=client_cert(cert).ssl_context(),
                                  trust_env=trust_env(self.x509_url))
        plain = httpx.HTTPTransport(trust_env=trust_env(self.url))
        self.gate = httpx.Client(base_url=self.x509_url, timeout=timeout, auth=auth,
                                 transport=_AdminSplit(tls, plain, httpx.URL(self.url)))

    def as_user(self, username: str, password: str) -> Spinnaker:
        """The same emulator called with HTTP Basic credentials (``auth.yaml`` ``basic``)."""
        return Spinnaker(self.url, timeout=self.timeout, auth=(username, password))

    def as_cert(self, cert: Any, key: str | Path | None = None, ca: str | Path | None = None,
                *, url: str | None = None) -> Spinnaker:
        """The same emulator called on its x509 port with a client certificate
        (:func:`client_cert`; ``auth.yaml`` ``x509``). ``url``: the x509 port as this machine
        reaches it (default: what the emulator reports, right for ``serve`` and the local
        backend; the cluster backend forwards no x509 port: forward one yourself, e.g.
        ``kubectl -n mockyard-system port-forward svc/spinnaker 18085:8085``, and pass
        ``url="https://127.0.0.1:18085"``)."""
        return Spinnaker(self.url, timeout=self.timeout, cert=client_cert(cert, key, ca),
                         x509_url=url)

    def map_hosts(self, hosts: Mapping[str, str | None]) -> dict[str, Any]:
        """Artifact URL hosts -> where the emulator fetches them (a base URL, ``ghes`` = this
        environment's GHES emulator; ``{"ghes": url}`` says where GHES is; None removes);
        added to ``artifacts.yaml`` ``hosts``, kept across resets."""
        return dict(self._ok(self.gate.put("/__spinnaker/hosts", json=dict(hosts)),
                             "map hosts").json())

    def whoami(self, user: str) -> dict[str, Any]:
        """What the emulator's Fiat says about ``user``: roles, admin, allowed accounts,
        READ/WRITE/EXECUTE per application, account permissions, usable service accounts."""
        return dict(self._ok(self.gate.get(f"/__spinnaker/auth/users/{user}"),
                             "whoami").json())

    def auth_denials(self) -> list[dict[str, Any]]:
        """Recent authentication failures and permission denials, oldest first: who, what was
        required, why, the answer given and the upstream check it follows."""
        return list(self._ok(self.gate.get("/__spinnaker/auth/denials"),
                             "denials").json()["denials"])

    def close(self) -> None:
        self.gate.close()

    def _ok(self, resp: httpx.Response, what: str) -> httpx.Response:
        if resp.status_code >= 300:
            raise SpinnakerError(f"{what}: Gate answered {resp.status_code}: {resp.text[:800]}")
        return resp

    # -- faults and calls (the shared model: docs/runtime.md "Service capabilities")

    @property
    def faults(self) -> FaultsClient:
        return FaultsClient(self.gate, "/__spinnaker")

    def fault(self, **kw: Any) -> InjectedFault:
        """Inject a fault in front of Gate (``status=503``, ``delay_after_ms=3000``,
        ``drop=True``, ``reset=True``, ...; matched by ``method``, ``path``, ``header``,
        ``times``). Answers are Gate-shaped; a reset clears it."""
        return self.faults.fault(**kw)

    def clear_faults(self) -> None:
        self.faults.clear_faults()

    def calls(self, *, method: str | None = None, path: str | None = None,
              status: int | None = None, after: int = 0) -> list[dict[str, Any]]:
        """What was called on Gate since the last reset (the newest 500)."""
        return self.faults.calls(method=method, path=path, status=status, after=after)

    # -- applications, templates, pipelines

    def ensure_application(self, name: str, *, email: str = "mockyard@example.invalid",
                           timeout: float = 30.0) -> dict[str, Any]:
        resp = self.gate.get(f"/applications/{name}")
        if resp.status_code == 200:
            return dict(resp.json())
        job = {"job": [{"type": "createApplication", "user": "mockyard", "application": {
            "name": name, "email": email, "cloudProviders": "kubernetes"}}],
            "application": name, "description": f"Create Application: {name}"}
        self._ok(self.gate.post(f"/applications/{name}/tasks", json=job), "create application")
        return dict(wait_until(lambda: self.gate.get(f"/applications/{name}"),
                               lambda r: r.status_code == 200,
                               description=f"application {name}", timeout=timeout).json())

    def save_template(self, template: Mapping[str, Any]) -> dict[str, Any]:
        """Create or update a v2 template; raises when the task ends TERMINAL."""
        tid = template["id"]
        exists = self.gate.get(f"/v2/pipelineTemplates/{tid}").status_code == 200
        path = f"/v2/pipelineTemplates/update/{tid}" if exists else "/v2/pipelineTemplates/create"
        task = self._ok(self.gate.post(path, json=dict(template)), "save template").json()
        if task.get("status") != "SUCCEEDED":
            errors = [v.get("value") for v in task.get("variables") or []
                      if v.get("key") == "exception"]
            raise SpinnakerError(f"template {tid}: task ended {task.get('status')}: "
                                 f"{_short(errors, 800)}")
        return dict(task)

    def save_pipeline(self, pipeline: Mapping[str, Any], *, timeout: float = 30.0
                      ) -> dict[str, Any]:
        """``POST /pipelines`` (updating by id when the name exists), then wait until the
        config is readable; returns it."""
        body = dict(pipeline)
        app, name = body["application"], body["name"]
        current = self.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
        if current.status_code == 200 and current.content and "id" not in body:
            body["id"] = current.json().get("id")
        self._ok(self.gate.post("/pipelines", json=body), f"save pipeline {app}/{name}")

        def probe() -> dict[str, Any] | None:
            r = self.gate.get(f"/applications/{app}/pipelineConfigs/{name}")
            if r.status_code == 200 and r.content:
                cfg = r.json()
                if cfg.get("updateTs") and (not body.get("id") or cfg.get("id") == body["id"]):
                    return dict(cfg)
            return None

        return dict(wait_until(probe, description=f"pipeline {app}/{name} visible",
                               timeout=timeout, interval=0.02))

    # -- executions

    def trigger(self, application: str, pipeline: str,
                parameters: Mapping[str, Any] | None = None, *, user: str = "mockyard",
                v2: bool = False, **extra: Any) -> SpinnakerExecution:
        body = {"type": "manual", "user": user, "parameters": dict(parameters or {}), **extra}
        path = f"/pipelines/v2/{application}/{pipeline}" if v2 else \
            f"/pipelines/{application}/{pipeline}"
        ref = self._ok(self.gate.post(path, json=body), f"trigger {application}/{pipeline}"
                       ).json()["ref"]
        return self.execution(ref.rsplit("/", 1)[-1])

    def execution(self, execution_id: str) -> SpinnakerExecution:
        resp = self._ok(self.gate.get(f"/pipelines/{execution_id}"), "get execution")
        return SpinnakerExecution(self, resp.json())

    def executions(self, application: str, *, pipeline: str | None = None,
                   statuses: str | None = None, limit: int = 100) -> list[SpinnakerExecution]:
        params: dict[str, Any] = {"limit": limit}
        if statuses:
            params["statuses"] = statuses
        resp = self._ok(self.gate.get(f"/applications/{application}/pipelines", params=params),
                        "list executions")
        return [SpinnakerExecution(self, e) for e in resp.json()
                if pipeline is None or e.get("name") == pipeline]

    @timing.timed_wait
    def wait_for_execution(self, application: str, *, pipeline: str | None = None,
                           excluding: Iterable[str] = (), timeout: float = 30.0,
                           expected_status: str | None = None) -> SpinnakerExecution:
        """The newest execution of ``pipeline`` not in ``excluding``, once finished."""
        skip = set(excluding)

        def probe() -> SpinnakerExecution | None:
            found = [e for e in self.executions(application, pipeline=pipeline)
                     if e.id not in skip]
            return found[-1] if found else None

        ex = wait_until(probe, description=f"an execution of {application}/{pipeline}",
                        timeout=timeout, interval=0.05)
        return ex.wait(timeout=timeout, expected_status=expected_status)

    def cancel(self, execution_id: str, reason: str | None = None) -> None:
        params = {"reason": reason} if reason else None
        self._ok(self.gate.put(f"/pipelines/{execution_id}/cancel", params=params), "cancel")

    def update_stage(self, execution_id: str, stage_id: str,
                     values: Mapping[str, Any]) -> SpinnakerExecution:
        """``PATCH /pipelines/{id}/stages/{stageId}`` (what Deck sends: ``{"skipRemainingWait":
        true}`` for a wait); returns the execution as Gate answered."""
        resp = self._ok(self.gate.patch(f"/pipelines/{execution_id}/stages/{stage_id}",
                                        json=dict(values)), "update stage")
        return SpinnakerExecution(self, resp.json())

    def skip_wait(self, execution_id: str, stage_name: str) -> SpinnakerExecution:
        """Deck's "Skip remaining wait" for the wait stage named ``stage_name``."""
        stage = self.execution(execution_id).stage(stage_name)
        return self.update_stage(execution_id, str(stage["id"]), {"skipRemainingWait": True})

    def wait_for_judgment(self, execution_id: str, stage: str | None = None, *,
                          timeout: float = 30.0) -> dict[str, Any]:
        """The ``manualJudgment`` stage (by name or refId; any if None) once it waits for an
        answer (stage and its ``waitForJudgment`` task RUNNING)."""
        def probe() -> dict[str, Any] | None:
            for s in self.execution(execution_id).stages(type="manualJudgment"):
                if stage is not None and stage not in (s.get("name"), s.get("refId")):
                    continue
                tasks = s.get("tasks") or []
                if s.get("status") == "RUNNING" and tasks and tasks[0].get("status") == \
                        "RUNNING":
                    return s
            return None

        return dict(wait_until(probe, description=f"a judgment in {execution_id}",
                               timeout=timeout, interval=0.05))

    def judge(self, execution_id: str, stage: str, status: str = "continue",
              input: str | None = None) -> SpinnakerExecution:  # noqa: A002
        """Answer a waiting ``manualJudgment`` (by name or refId) like Deck's buttons:
        ``status`` ``continue`` or ``stop``, ``input`` one of its ``judgmentInputs``."""
        if status not in ("continue", "stop"):
            raise ValueError("status must be 'continue' or 'stop'")
        found = self.execution(execution_id).stage(stage)
        body: dict[str, Any] = {"judgmentStatus": status}
        if input is not None:
            body["judgmentInput"] = input
        return self.update_stage(execution_id, str(found["id"]), body)

    # -- emulator admin

    def check(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """The compatibility report for a template or pipeline."""
        return dict(self._ok(self.gate.post("/__spinnaker/check", json=dict(document)),
                             "check").json())

    def applied(self, account: str | None = None) -> list[dict[str, Any]]:
        params = {"account": account} if account else None
        return list(self._ok(self.gate.get("/__spinnaker/applied", params=params),
                             "applied").json()["applied"])

    def echo(self, *, execution: str | None = None, type: str | None = None  # noqa: A002
             ) -> list[dict[str, Any]]:
        params = {k: v for k, v in (("execution", execution), ("type", type)) if v}
        return list(self._ok(self.gate.get("/__spinnaker/echo", params=params),
                             "echo").json()["deliveries"])


# ------------------------------------------------------------------------------------ the app


class AppError(AssertionError):
    """The application under test did not answer as expected (reset, health)."""


class App:
    """``yard.app``: the application under test (topology ``app:``), reached from this machine
    through a supervised ``kubectl port-forward`` to its Service in the hub.

    ``url`` is the forwarded base URL; ``get``/``post``/``put``/``patch``/``delete``/
    ``request`` are httpx calls relative to it; ``json(method, path)`` returns the parsed body
    of a 2xx answer; ``wait_healthy()`` polls the health path; ``reset()`` POSTs the reset path
    (``yard.reset()`` calls it, see docs/testing.md "Reset order")."""

    def __init__(self, url: str, *, name: str = "app", health: str | None = "/healthz",
                 reset_path: str | None = None, reset_quiet: float = 2.0,
                 in_cluster_url: str | None = None, timeout: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.name = name
        self.health_path = health
        self.reset_path = reset_path
        self.reset_quiet = reset_quiet
        self.in_cluster_url = in_cluster_url
        """How workloads in the hub reach it (``http://<service>.<namespace>:<port>``)."""
        self.http = httpx.Client(base_url=self.url, timeout=timeout,
                                 trust_env=trust_env(self.url))

    def close(self) -> None:
        self.http.close()

    def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return self.http.request(method, path, **kw)

    def get(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("POST", path, **kw)

    def put(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("PUT", path, **kw)

    def patch(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("PATCH", path, **kw)

    def delete(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("DELETE", path, **kw)

    def json(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.request(method, path, **kw)
        if resp.status_code >= 300:
            raise AppError(f"{self.name}: {method} {path} answered {resp.status_code}: "
                           f"{resp.text[:600]}")
        return resp.json()

    @timing.timed_wait
    def wait_healthy(self, timeout: float = 60.0) -> httpx.Response:
        """Until the health path answers below 500 (any answer without a health path)."""
        path = self.health_path or "/"

        def probe() -> httpx.Response:
            return self.get(path, timeout=5.0)

        return wait_until(probe, lambda r: self.health_path is None or r.status_code < 500,
                          description=f"{self.name} healthy ({path})", timeout=timeout,
                          interval=0.5)

    def reset(self) -> dict[str, Any] | None:
        """POST the reset path; None when the topology declares none."""
        if self.reset_path is None:
            return None
        resp = wait_until(lambda: self.post(self.reset_path or "/", timeout=30.0),
                          lambda r: r.status_code < 500,
                          description=f"{self.name} reset", timeout=30.0, interval=0.5)
        if resp.status_code >= 300:
            raise AppError(f"{self.name}: reset {self.reset_path} answered "
                           f"{resp.status_code}: {resp.text[:600]}")
        try:
            return dict(resp.json())
        except ValueError:
            return {"status": resp.status_code}


# ------------------------------------------------------------------------- unavailable facades


class NotYetAvailable(NotImplementedError):
    """A facade the current backend does not provide (the message says what it needs)."""


def placeholder(name: str, needs: str) -> NotYetAvailable:
    return NotYetAvailable(f"yard.{name} needs {needs}")
