"""Git smart HTTP: an async CGI bridge to the real ``git http-backend``.

Request bodies are pumped into the backend's stdin while its stdout is streamed to the client,
so packs are never held in memory whole. Chunked request bodies (no ``Content-Length``) are
passed through until EOF; ``Content-Encoding: gzip`` is passed to the backend, which inflates.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
import time
import uuid
from typing import Any

from starlette.types import Receive, Scope, Send

from mockyard_emulators.ghes.gitexec import isolated_env, kill_group
from mockyard_emulators.ghes.hooks import (
    PUSH_FILE_ENV,
    PUSHER_ENV,
    PYTHON_ENV,
    REQUEST_ID_ENV,
    take_push_file,
)
from mockyard_emulators.ghes.identity import Identity
from mockyard_emulators.ghes.protection_hook import GIT_ENV, PROTECTION_FILE_ENV
from mockyard_emulators.ghes.service import GhesService

log = logging.getLogger(__name__)

GIT_PATH_RE = re.compile(
    r"^/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?"
    r"/(?P<rest>info/refs|git-upload-pack|git-receive-pack|HEAD|objects/.+)$"
)
PROTOCOL_RE = re.compile(r"^[A-Za-z0-9=:._-]{1,256}$")
CHALLENGE = [(b"www-authenticate", b'Basic realm="GitHub"')]
STDERR_LIMIT = 64 * 1024
CHUNK = 64 * 1024
PULL_REFS = "refs/pull"
"""Pull-request refs: advertised by upload-pack, hidden from (so rejected by) receive-pack."""


def match_git_path(path: str) -> re.Match[str] | None:
    return GIT_PATH_RE.match(path)


def _headers(scope: Scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}


async def _plain(
    send: Send, status: int, text: str, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    body = text.encode()
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class GitHttpBridge:
    def __init__(self, service: GhesService) -> None:
        self.service = service

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send, match: re.Match[str], identity: Identity
    ) -> None:
        """Serve one request, counted as in flight for the reset (:meth:`GhesService.admit`):
        a reset waits for it, or kills its backend, and it reports nothing after a reset."""
        async with self.service.admit() as generation:
            await self._serve(scope, receive, send, match, identity, generation)

    async def _serve(
        self, scope: Scope, receive: Receive, send: Send, match: re.Match[str], identity: Identity,
        generation: int,
    ) -> None:
        svc = self.service
        started = time.monotonic()
        request_id = svc.next_request_id()
        headers = _headers(scope)
        method = scope["method"]
        query = scope.get("query_string", b"").decode("latin-1")
        rest = match["rest"]
        receive_pack = rest == "git-receive-pack" or (
            rest == "info/refs" and "service=git-receive-pack" in query
        )
        git_service = (
            "receive-pack"
            if receive_pack
            else "upload-pack"
            if rest == "git-upload-pack" or "service=git-upload-pack" in query
            else "dumb"
        )
        protocol = headers.get("git-protocol", "")
        status_box = {"status": 0}

        def report(extra: dict[str, Any] | None = None) -> None:
            svc.sink.emit(
                "ghes.git.request",
                {
                    "method": method,
                    "path": scope["path"],
                    "service": git_service,
                    "repo": f"{match['owner']}/{match['repo']}",
                    "status": status_box["status"],
                    "protocol": "v2" if "version=2" in protocol else "v0",
                    "identity": identity.to_event(),
                    "request_id": request_id,
                    "duration_ms": round((time.monotonic() - started) * 1000, 1),
                    **(extra or {}),
                },
                correlation=request_id,
            )

        async def deny(status: int, text: str, challenge: bool = False) -> None:
            status_box["status"] = status
            report()
            await _plain(send, status, text, CHALLENGE if challenge else None)

        if identity.kind == "invalid":
            await deny(401, f"{identity.error or 'Bad credentials'}\n", challenge=True)
            return
        if receive_pack and not identity.authenticated:
            await deny(401, "Authentication required for pushing.\n", challenge=True)
            return
        repo = svc.store.get(match["owner"], match["repo"])
        if repo is None or not svc.can_read(repo, identity):
            if not identity.authenticated:
                await deny(401, "Authentication required.\n", challenge=True)
            else:
                await deny(404, "Repository not found.\n")
            return
        if receive_pack and not svc.can_write(repo, identity):
            await deny(403, "Permission denied.\n")
            return
        if git_service == "upload-pack":
            try:
                await svc.pulls.sync_refs(repo, generation)
            except Exception:  # serve the refs as they are rather than fail the fetch
                log.exception("pull refs of %s not brought up to date", repo.full_name)

        push_file = svc.store.tmp_dir / f"push-{uuid.uuid4().hex}"
        env = isolated_env(
            {
                "GATEWAY_INTERFACE": "CGI/1.1",
                "SERVER_PROTOCOL": "HTTP/1.1",
                "SERVER_SOFTWARE": "mockyard-ghes",
                "REQUEST_METHOD": method,
                "PATH_INFO": f"/{repo.owner}/{repo.name}.git/{rest}",
                "QUERY_STRING": query,
                "GIT_PROJECT_ROOT": str(svc.store.root.resolve()),
                "GIT_HTTP_EXPORT_ALL": "1",
                "REMOTE_ADDR": (scope.get("client") or ("127.0.0.1", 0))[0],
                PUSH_FILE_ENV: str(push_file.resolve()),
                REQUEST_ID_ENV: request_id,
                PUSHER_ENV: identity.login or "",
            }
        )
        if identity.login:
            env["REMOTE_USER"] = identity.login
        if receive_pack:  # "deny updating a hidden ref" for a push to refs/pull/*
            env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "receive.hideRefs",
                        "GIT_CONFIG_VALUE_0": PULL_REFS})
        rules = svc.protection.push_rules(repo, identity) if rest == "git-receive-pack" else None
        protect_file = svc.store.tmp_dir / f"protect-{uuid.uuid4().hex}.json"
        if rules is not None:  # branch protection: the update hook (protection.py)
            await asyncio.to_thread(protect_file.write_text, svc.protection.dump_rules(rules))
            env.update({PROTECTION_FILE_ENV: str(protect_file.resolve()),
                        PYTHON_ENV: sys.executable, GIT_ENV: svc.binary.git})
        if "content-type" in headers:
            env["CONTENT_TYPE"] = headers["content-type"]
        if "content-length" in headers:
            env["CONTENT_LENGTH"] = headers["content-length"]
        if "content-encoding" in headers:
            env["HTTP_CONTENT_ENCODING"] = headers["content-encoding"]
        if protocol and PROTOCOL_RE.match(protocol):
            env["GIT_PROTOCOL"] = protocol
            env["HTTP_GIT_PROTOCOL"] = protocol

        proc = await asyncio.create_subprocess_exec(
            svc.binary.http_backend,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,  # a kill (reset, cancellation) reaches receive-pack too
        )
        svc.backends.add(proc)
        assert proc.stdin and proc.stdout and proc.stderr
        counters = {"in": 0, "out": 0}

        async def pump_in() -> None:
            assert proc.stdin
            try:
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        break
                    chunk = message.get("body", b"")
                    if chunk:
                        counters["in"] += len(chunk)
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                    if not message.get("more_body", False):
                        break
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    proc.stdin.close()

        async def read_err() -> bytes:
            assert proc.stderr
            buf = bytearray()
            while chunk := await proc.stderr.read(CHUNK):
                if len(buf) < STDERR_LIMIT:
                    buf += chunk[: STDERR_LIMIT - len(buf)]
            return bytes(buf)

        pump = asyncio.create_task(pump_in())
        err_task = asyncio.create_task(read_err())
        try:
            status, out_headers, first = await self._read_cgi_headers(proc.stdout)
            status_box["status"] = status
            await send({"type": "http.response.start", "status": status, "headers": out_headers})
            if first:
                counters["out"] += len(first)
                await send({"type": "http.response.body", "body": first, "more_body": True})
            while chunk := await proc.stdout.read(CHUNK):
                counters["out"] += len(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await proc.wait()
            await pump
            stderr = await err_task
            if proc.returncode != 0 or stderr.strip():
                log.info(
                    "http-backend %s exit %s: %s",
                    rest,
                    proc.returncode,
                    stderr.decode("utf-8", "replace").strip(),
                )
            updates = await asyncio.to_thread(take_push_file, push_file)
            extra: dict[str, Any] = {"bytes_in": counters["in"], "bytes_out": counters["out"]}
            if updates:
                extra["ref_updates"] = len(updates)
            if svc.generation != generation:
                log.info("git %s %s cut off by a reset: not reported", rest, request_id)
            else:
                report(extra)
                if updates:
                    await svc.process_push(repo, updates, identity, request_id, generation)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            svc.backends.discard(proc)
            for task in (pump, err_task):
                if not task.done():
                    task.cancel()
            if proc.returncode is None:
                kill_group(proc)
                await proc.wait()
            if push_file.exists():
                await asyncio.to_thread(take_push_file, push_file)
            if rules is not None:
                await asyncio.to_thread(protect_file.unlink, missing_ok=True)

    @staticmethod
    async def _read_cgi_headers(
        stdout: asyncio.StreamReader,
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        buf = b""
        while True:
            for sep in (b"\r\n\r\n", b"\n\n"):
                idx = buf.find(sep)
                if idx >= 0:
                    head, rest = buf[:idx], buf[idx + len(sep) :]
                    return (*_parse_cgi_head(head), rest)
            chunk = await stdout.read(CHUNK)
            if not chunk:
                if not buf:
                    return 500, [(b"content-type", b"text/plain")], b"git http-backend failed\n"
                return (*_parse_cgi_head(buf), b"")
            buf += chunk
            if len(buf) > 1024 * 1024:
                return 502, [(b"content-type", b"text/plain")], b"bad CGI response\n"


def _parse_cgi_head(head: bytes) -> tuple[int, list[tuple[bytes, bytes]]]:
    status = 200
    headers: list[tuple[bytes, bytes]] = []
    for line in head.replace(b"\r\n", b"\n").split(b"\n"):
        if not line.strip() or b":" not in line:
            continue
        name, _, value = line.partition(b":")
        key = name.strip().lower()
        value = value.strip()
        if key == b"status":
            with contextlib.suppress(ValueError):
                status = int(value.split()[0])
            continue
        if key in (b"content-length", b"transfer-encoding", b"connection"):
            continue  # we stream (and may hold the final chunk); let the server frame it
        headers.append((key, value))
    return status, headers
