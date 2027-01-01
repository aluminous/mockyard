"""``GhesAdmin``: a typed client for tests and the future ``yard.github`` facade.

Repository content is written through the public REST API (git database endpoints: blobs,
trees, commits, refs) or, for the first commit of an empty repository (which that API cannot
create), with ``git push``; everything it does is also possible for the application under
test. Only ``reset``/``baseline``/``healthz``/``repos``/``reconcile`` use ``/__ghes``.
"""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mockyard_emulators.core.http import loopback, trust_env
from mockyard_emulators.core.service import FaultsClient, InjectedFault
from mockyard_emulators.ghes.gitexec import isolated_env


class GhesError(RuntimeError):
    def __init__(self, response: httpx.Response) -> None:
        self.status = response.status_code
        try:
            self.body: Any = response.json()
        except ValueError:
            self.body = response.text
        message = (self.body.get("message") or self.body.get("error")
                   if isinstance(self.body, dict) else self.body)
        super().__init__(
            f"{response.request.method} {response.request.url.path}: {self.status} {message}"
        )


@dataclass(frozen=True)
class CommitResult:
    sha: str
    tree: str
    branch: str


@dataclass(frozen=True)
class GitFile:
    """File content with a git mode: ``GitFile("#!/bin/sh\\n...", mode="100755")`` for an
    executable (``ci/build.sh`` keeps ``+x``); plain ``str``/``bytes`` are ``100644``."""

    content: str | bytes
    mode: str = "100755"

    def __post_init__(self) -> None:
        if self.mode not in ("100644", "100755"):
            raise ValueError(f"file mode {self.mode!r}: use 100644 or 100755")

    @property
    def data(self) -> bytes:
        return self.content.encode() if isinstance(self.content, str) else self.content


FileContent = str | bytes | GitFile | None
"""Text, bytes, a ``GitFile`` (content and mode), or ``None`` to delete the path."""


def read_tree(directory: str | Path) -> dict[str, FileContent]:
    """Every file under ``directory`` (relative POSIX path -> bytes; an executable file as a
    ``GitFile`` with mode 100755, so the bit survives), skipping ``.git``."""
    root = Path(directory)
    out: dict[str, FileContent] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts or not p.is_file():
            continue
        data = p.read_bytes()
        out[rel.as_posix()] = GitFile(data) if p.stat().st_mode & 0o111 else data
    return out


def _data_mode(value: str | bytes | GitFile) -> tuple[bytes, str]:
    if isinstance(value, GitFile):
        return value.data, value.mode
    return (value.encode() if isinstance(value, str) else value), "100644"


class GhesAdmin:
    """``GhesAdmin("http://127.0.0.1:8088", token="...")``. ``base_url`` is the emulator root."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = "mockyard-admin",
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._token = token
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"token {token}"
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self.base_url, headers=headers, timeout=timeout, transport=transport,
            trust_env=trust_env(self.base_url),
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GhesAdmin:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _call(self, method: str, url: str, **kw: Any) -> Any:
        resp = self._http.request(method, url, **kw)
        if resp.status_code >= 400:
            raise GhesError(resp)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def api(self, method: str, path: str, **kw: Any) -> Any:
        """Call ``/api/v3<path>`` and return the decoded JSON (raises :class:`GhesError`)."""
        return self._call(method, "/api/v3" + path, **kw)

    # --------------------------------------------------------------------------- admin

    def healthz(self) -> dict[str, Any]:
        return self._call("GET", "/__ghes/healthz")

    def reset(self, *, baseline: bool = True) -> dict[str, Any]:
        """Restore the seeded state; with ``baseline`` also re-emit the baseline entities."""
        return self._call("POST", "/__ghes/reset", params={"baseline": "1" if baseline else "0"})

    def publish_baseline(self) -> None:
        self._call("POST", "/__ghes/baseline")

    def repos(self) -> list[dict[str, Any]]:
        return self._call("GET", "/__ghes/repos")["repositories"]

    def reconcile(self) -> dict[str, Any]:
        return self._call("POST", "/__ghes/reconcile")

    # ------------------------------------------------------- faults, calls (docs/runtime.md)

    @property
    def faults(self) -> FaultsClient:
        return FaultsClient(self._http, "/__ghes")

    def fault(self, **kw: Any) -> InjectedFault:
        """Inject a fault (``preset="bad_credentials"``, ``"rate_limited"``, ``status=503``,
        ``delay_after_ms=...``, ``drop=True``, ...; matched by ``method``, ``path``, ``header``,
        ``times``). The answer is GHES-shaped; a reset clears it."""
        return self.faults.fault(**kw)

    def clear_faults(self) -> None:
        self.faults.clear_faults()

    def calls(self, *, method: str | None = None, path: str | None = None,
              status: int | None = None, after: int = 0) -> list[dict[str, Any]]:
        """What was called since the last reset (the newest 500; ``path`` takes patterns)."""
        return self.faults.calls(method=method, path=path, status=status, after=after)

    # ------------------------------------------------------------------- repositories

    def create_repo(
        self,
        owner: str,
        name: str,
        *,
        private: bool = False,
        description: str | None = None,
        files: Mapping[str, FileContent] | str | Path | None = None,
        branch: str | None = None,
        message: str = "Initial commit",
    ) -> dict[str, Any]:
        """Create ``owner/name`` (an organization, or the token's own user) and optionally an
        initial commit from ``files`` (a mapping or a directory tree)."""
        body: dict[str, Any] = {"name": name, "private": private}
        if description is not None:
            body["description"] = description
        org = self._call("GET", f"/api/v3/users/{owner}")
        if org.get("type") == "Organization":
            repo = self.api("POST", f"/orgs/{owner}/repos", json=body)
        else:
            repo = self.api("POST", "/user/repos", json=body)
        if files is not None:
            content = read_tree(files) if isinstance(files, str | Path) else files
            self.commit_files(owner, name, content, message=message,
                              branch=branch or repo["default_branch"])
        return repo

    def delete_repo(self, owner: str, name: str) -> None:
        self.api("DELETE", f"/repos/{owner}/{name}")

    def commit_files(
        self,
        owner: str,
        name: str,
        files: Mapping[str, FileContent],
        *,
        message: str = "Update files",
        branch: str | None = None,
    ) -> CommitResult:
        """One commit on ``branch`` (default branch if omitted; created from the default branch
        if missing) that writes or deletes (``None``) each path."""
        R = f"/repos/{owner}/{name}"
        default = self.api("GET", R)["default_branch"]
        branch = branch or default
        if not self.api("GET", f"{R}/branches"):
            # The git database API cannot create the first ref of an empty repository (as on
            # GitHub): push the first commit with git instead.
            return self._push_first_commit(owner, name, files, message, branch)
        tip = self._ref_sha(owner, name, f"heads/{branch}")
        parent = tip or self._ref_sha(owner, name, f"heads/{default}")
        tree_items: list[dict[str, Any]] = []
        for path, value in sorted(files.items()):
            if value is None:
                tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            data, mode = _data_mode(value)
            blob = self.api(
                "POST",
                f"{R}/git/blobs",
                json={"content": base64.b64encode(data).decode(), "encoding": "base64"},
            )
            tree_items.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
        tree_body: dict[str, Any] = {"tree": tree_items}
        if parent is not None:
            tree_body["base_tree"] = self.api("GET", f"{R}/git/commits/{parent}")["tree"]["sha"]
        tree = self.api("POST", f"{R}/git/trees", json=tree_body)
        commit = self.api(
            "POST",
            f"{R}/git/commits",
            json={"message": message, "tree": tree["sha"], "parents": [parent] if parent else []},
        )
        if tip is None:
            self.api("POST", f"{R}/git/refs",
                     json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
        else:
            self.api("PATCH", f"{R}/git/refs/heads/{branch}", json={"sha": commit["sha"]})
        return CommitResult(commit["sha"], tree["sha"], branch)

    def _push_first_commit(
        self, owner: str, name: str, files: Mapping[str, FileContent], message: str, branch: str
    ) -> CommitResult:
        with tempfile.TemporaryDirectory(prefix="ghes-client-") as tmp:
            work = Path(tmp)
            for path, value in files.items():
                if value is None:
                    continue
                target = work / path
                target.parent.mkdir(parents=True, exist_ok=True)
                data, mode = _data_mode(value)
                target.write_bytes(data)
                if mode == "100755":
                    target.chmod(0o755)
            token = self._token or "anonymous"
            host = self.base_url.split("://", 1)[-1]
            scheme = self.base_url.split("://", 1)[0]
            remote = f"{scheme}://x-access-token:{token}@{host}/{owner}/{name}.git"
            env = isolated_env({"GIT_AUTHOR_NAME": "Mockyard", "GIT_AUTHOR_EMAIL":
                                "mockyard@mockyard.invalid", "GIT_COMMITTER_NAME": "Mockyard",
                                "GIT_COMMITTER_EMAIL": "mockyard@mockyard.invalid"})
            if loopback(self.base_url):  # git honours the proxy variables too (core/http.py)
                env = {k: v for k, v in env.items()
                       if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}

            def run(*args: str) -> str:
                proc = subprocess.run(["git", *args], cwd=work, env=env, capture_output=True,
                                      text=True, timeout=120)
                if proc.returncode != 0:
                    raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()}")
                return proc.stdout.strip()

            run("init", "-q", f"--initial-branch={branch}")
            run("add", "-A")
            run("commit", "-q", "--allow-empty", "-m", message)
            run("push", "-q", remote, f"HEAD:refs/heads/{branch}")
            return CommitResult(run("rev-parse", "HEAD"), run("rev-parse", "HEAD^{tree}"), branch)

    def create_branch(
        self, owner: str, name: str, branch: str, *, from_ref: str | None = None
    ) -> str:
        """Create ``branch`` at ``from_ref`` (branch, tag or SHA; default branch if omitted)."""
        R = f"/repos/{owner}/{name}"
        start = from_ref or self.api("GET", R)["default_branch"]
        sha = self._resolve(owner, name, start)
        self.api("POST", f"{R}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})
        return sha

    def branch_sha(self, owner: str, name: str, branch: str) -> str | None:
        return self._ref_sha(owner, name, f"heads/{branch}")

    def _ref_sha(self, owner: str, name: str, ref: str) -> str | None:
        resp = self._http.get(f"/api/v3/repos/{owner}/{name}/git/ref/{ref}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GhesError(resp)
        return resp.json()["object"]["sha"]

    def _resolve(self, owner: str, name: str, ref: str) -> str:
        return self.api("GET", f"/repos/{owner}/{name}/commits/{ref}")["sha"]

    # ------------------------------------------------------------------ pull requests

    def open_pr(self, owner: str, name: str, *, head: str, base: str | None = None,
                title: str = "Change", body: str | None = None) -> dict[str, Any]:
        R = f"/repos/{owner}/{name}"
        if base is None:
            base = self.api("GET", R)["default_branch"]
        return self.api("POST", f"{R}/pulls",
                        json={"head": head, "base": base, "title": title, "body": body})

    def merge_pr(self, owner: str, name: str, number: int, *, method: str = "merge",
                 sha: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"merge_method": method}
        if sha is not None:
            body["sha"] = sha
        return self.api("PUT", f"/repos/{owner}/{name}/pulls/{number}/merge", json=body)

    def close_pr(self, owner: str, name: str, number: int) -> dict[str, Any]:
        return self.api("PATCH", f"/repos/{owner}/{name}/pulls/{number}",
                        json={"state": "closed"})

    def comment(self, owner: str, name: str, number: int, body: str) -> dict[str, Any]:
        return self.api("POST", f"/repos/{owner}/{name}/issues/{number}/comments",
                        json={"body": body})

    def update_branch(self, owner: str, name: str, number: int, *,
                      expected_head_sha: str | None = None) -> dict[str, Any]:
        body = {} if expected_head_sha is None else {"expected_head_sha": expected_head_sha}
        return self.api("PUT", f"/repos/{owner}/{name}/pulls/{number}/update-branch", json=body)

    def commit_pulls(self, owner: str, name: str, sha: str) -> list[dict[str, Any]]:
        return self.api("GET", f"/repos/{owner}/{name}/commits/{sha}/pulls",
                        params={"per_page": "100"})

    # ------------------------------------------------------------------------ labels

    def create_label(self, owner: str, name: str, label: str, *, color: str | None = None,
                     description: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"name": label}
        if color is not None:
            body["color"] = color
        if description is not None:
            body["description"] = description
        return self.api("POST", f"/repos/{owner}/{name}/labels", json=body)

    def add_labels(self, owner: str, name: str, number: int,
                   labels: list[str]) -> list[dict[str, Any]]:
        """Missing labels are created (as on GitHub); raises ``labeled`` per new label."""
        return self.api("POST", f"/repos/{owner}/{name}/issues/{number}/labels",
                        json={"labels": labels})

    def remove_label(self, owner: str, name: str, number: int,
                     label: str) -> list[dict[str, Any]]:
        from urllib.parse import quote

        return self.api("DELETE", f"/repos/{owner}/{name}/issues/{number}/labels/"
                        f"{quote(label, safe='')}")

    # ---------------------------------------------------------------------- releases

    def create_release(self, owner: str, repo: str, tag: str, /,
                       **fields: Any) -> dict[str, Any]:
        """``fields``: ``target_commitish``, ``name``, ``body``, ``draft``, ``prerelease``,
        ``make_latest``, ``generate_release_notes``."""
        return self.api("POST", f"/repos/{owner}/{repo}/releases",
                        json={"tag_name": tag, **fields})

    def release_by_tag(self, owner: str, name: str, tag: str) -> dict[str, Any] | None:
        resp = self._http.get(f"/api/v3/repos/{owner}/{name}/releases/tags/{tag}")
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GhesError(resp)
        return resp.json()

    # --------------------------------------------------------------------------- apps

    @staticmethod
    def app_jwt(app_id: int | str, *, lifetime: int = 540) -> str:
        """An unsigned App JWT (accepted unless ``auth.strict``)."""
        def b64(obj: dict[str, Any]) -> str:
            raw = json.dumps(obj, separators=(",", ":")).encode()
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        now = int(time.time())
        claims = {"iat": now - 30, "exp": now + lifetime, "iss": str(app_id)}
        return f"{b64({'alg': 'RS256', 'typ': 'JWT'})}.{b64(claims)}.c2ln"

    def as_app(self, app_id: int | str, method: str, path: str, **kw: Any) -> Any:
        headers = {**kw.pop("headers", {}), "Authorization": f"Bearer {self.app_jwt(app_id)}"}
        return self._call(method, "/api/v3" + path, headers=headers, **kw)

    def installation_token(
        self,
        app_id: int,
        installation_id: int,
        *,
        repositories: list[str] | None = None,
        permissions: dict[str, str] | None = None,
    ) -> str:
        """Mint a ``ghs_`` token through the public endpoint (with an unsigned JWT); in strict
        mode use :meth:`admin_installation_token` instead."""
        body: dict[str, Any] = {}
        if repositories is not None:
            body["repositories"] = repositories
        if permissions is not None:
            body["permissions"] = permissions
        return self.as_app(app_id, "POST", f"/app/installations/{installation_id}/access_tokens",
                           json=body)["token"]

    def admin_installation_token(self, app_id: int, installation_id: int,
                                 **body: Any) -> str:
        return self._call("POST", f"/__ghes/apps/{app_id}/installations/{installation_id}/token",
                          json=body)["token"]

    def set_app_webhook(self, app_id: int, url: str | None, *, secret: str | None = None,
                        content_type: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"url": url}
        if secret is not None:
            body["secret"] = secret
        if content_type is not None:
            body["content_type"] = content_type
        return self.as_app(app_id, "PATCH", "/app/hook/config", json=body)

    # ----------------------------------------------------------------------- webhooks

    def deliveries(self, *, event: str | None = None, action: str | None = None,
                   app_id: int | None = None, status: str | None = None,
                   after: int | None = None) -> list[dict[str, Any]]:
        params = {k: str(v) for k, v in {"event": event, "action": action, "app_id": app_id,
                                         "status": status, "after": after}.items()
                  if v is not None}
        return self._call("GET", "/__ghes/deliveries", params=params)["deliveries"]

    def wait_for_delivery(self, *, event: str, action: str | None = None,
                          app_id: int | None = None, timeout: float = 10.0,
                          after: int | None = None) -> dict[str, Any]:
        """Poll until a matching delivery attempt is recorded; return the newest one."""
        deadline = time.monotonic() + timeout
        while True:
            found = self.deliveries(event=event, action=action, app_id=app_id, after=after)
            if found:
                return found[-1]
            if time.monotonic() > deadline:
                raise TimeoutError(f"no {event}/{action} delivery within {timeout}s")
            time.sleep(0.02)

    def drain_webhooks(self, timeout: float = 30.0) -> bool:
        return self._call("POST", "/__ghes/webhooks/drain",
                          params={"timeout": str(timeout)})["drained"]

    def redeliver(self, delivery_id: int) -> str:
        return self._call("POST", f"/__ghes/deliveries/{delivery_id}/redeliver")["guid"]

    def ping(self, app_id: int) -> str:
        return self._call("POST", f"/__ghes/apps/{app_id}/ping")["guid"]

    def installation_event(self, app_id: int, installation_id: int,
                           action: str = "created") -> str:
        return self._call("POST", f"/__ghes/apps/{app_id}/installations/{installation_id}/event",
                          json={"action": action})["guid"]

    def create_hook(self, owner: str, name: str | None = None, *, url: str,
                    events: list[str] | tuple[str, ...] = ("push",), secret: str | None = None,
                    content_type: str = "json", active: bool = True) -> dict[str, Any]:
        """An organization webhook (``name`` None) or a repository webhook, created through
        the admin API (no permission check); its ``ping`` is sent. Returns the hook entity
        (``id``, ``scope``, ``target``, ``events``, ``config``)."""
        body: dict[str, Any] = {"url": url, "events": list(events), "secret": secret,
                                "content_type": content_type, "active": active}
        body["repo" if name is not None else "org"] = (f"{owner}/{name}" if name is not None
                                                       else owner)
        return self._call("POST", "/__ghes/hooks", json=body)

    # ------------------------------------------------------------------- protection

    def protect_branch(self, owner: str, name: str, branch: str = "main", *,
                       required_checks: list[str] | None = None, strict: bool = False,
                       required_reviews: int | None = None, enforce_admins: bool = False,
                       **settings: Any) -> dict[str, Any]:
        """Classic branch protection in one line, through the admin API (no admin identity
        needed): ``required_checks`` (contexts, any source), ``strict``, ``required_reviews``
        (approving reviews; 0 still requires a pull request), ``enforce_admins``; any other
        key of the ``PUT .../protection`` body as a keyword (``required_linear_history=True``,
        ``restrictions={"users": [...], "teams": []}``, ``required_status_checks={...}``)."""
        body: dict[str, Any] = {"enforce_admins": enforce_admins, **settings}
        if required_checks is not None:
            body["required_status_checks"] = {"strict": strict, "contexts": required_checks}
        if required_reviews is not None:
            body["required_pull_request_reviews"] = {
                "required_approving_review_count": required_reviews}
        return self._call("PUT", f"/__ghes/repos/{owner}/{name}/branches/{branch}/protection",
                          json=body)

    def unprotect_branch(self, owner: str, name: str, branch: str = "main") -> None:
        self._call("DELETE", f"/__ghes/repos/{owner}/{name}/branches/{branch}/protection")

    def review_pr(self, owner: str, name: str, number: int, event: str = "APPROVE", *,
                  body: str | None = None) -> dict[str, Any]:
        """Submit a review as this client's identity (``APPROVE``, ``REQUEST_CHANGES``,
        ``COMMENT``)."""
        return self.api("POST", f"/repos/{owner}/{name}/pulls/{number}/reviews",
                        json={"event": event, "body": body})

    # ------------------------------------------------------------------ checks, statuses

    def check_runs(self, owner: str, name: str, ref: str, *, check_name: str | None = None,
                   status: str | None = None, app_id: int | None = None,
                   filter: str = "latest") -> list[dict[str, Any]]:  # noqa: A002
        """Check runs for a ref (``GET .../commits/{ref}/check-runs``), newest first."""
        params: dict[str, str] = {"filter": filter, "per_page": "100"}
        for key, value in (("check_name", check_name), ("status", status), ("app_id", app_id)):
            if value is not None:
                params[key] = str(value)
        return self.api("GET", f"/repos/{owner}/{name}/commits/{ref}/check-runs",
                        params=params)["check_runs"]

    def check_run(self, owner: str, name: str, run_id: int) -> dict[str, Any]:
        return self.api("GET", f"/repos/{owner}/{name}/check-runs/{run_id}")

    def wait_for_check(self, owner: str, name: str, ref: str, *, check_name: str,
                       status: str | None = None, conclusion: str | None = None,
                       timeout: float = 10.0) -> dict[str, Any]:
        """Poll until the latest run named ``check_name`` on ``ref`` has ``status`` and/or
        ``conclusion`` (default: completed)."""
        if status is None and conclusion is None:
            status = "completed"
        deadline = time.monotonic() + timeout
        last: list[dict[str, Any]] = []
        while True:
            last = self.check_runs(owner, name, ref, check_name=check_name)
            for run in last:
                if (status is None or run["status"] == status) and (
                    conclusion is None or run["conclusion"] == conclusion
                ):
                    return run
            if time.monotonic() > deadline:
                seen = [(r["name"], r["status"], r["conclusion"]) for r in last]
                raise TimeoutError(f"no {check_name} check with status={status} "
                                   f"conclusion={conclusion} on {ref} in {timeout}s: {seen}")
            time.sleep(0.05)

    def request_check_action(self, owner: str, name: str, run_id: int, identifier: str, *,
                             sender: str | None = None) -> None:
        """Simulate a user clicking a check run action button (``requested_action``)."""
        body: dict[str, Any] = {"identifier": identifier}
        if sender is not None:
            body["sender"] = sender
        self._call("POST", f"/__ghes/repos/{owner}/{name}/check-runs/{run_id}/requested-action",
                   json=body)

    def statuses(self, owner: str, name: str, ref: str) -> list[dict[str, Any]]:
        return self.api("GET", f"/repos/{owner}/{name}/commits/{ref}/statuses",
                        params={"per_page": "100"})

    def combined_status(self, owner: str, name: str, ref: str) -> dict[str, Any]:
        return self.api("GET", f"/repos/{owner}/{name}/commits/{ref}/status")

    def create_status(self, owner: str, name: str, sha: str, state: str, *,
                      context: str = "default", description: str | None = None,
                      target_url: str | None = None) -> dict[str, Any]:
        return self.api("POST", f"/repos/{owner}/{name}/statuses/{sha}",
                        json={"state": state, "context": context, "description": description,
                              "target_url": target_url})
