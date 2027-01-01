"""A typed REST client for the real Jenkins Mockyard deploys (docs/jenkins.md).

Covers what tests need: the job tree, jobs from config XML (create, update, delete, read
back), builds (trigger with or without parameters, queue item -> build number including
cancelled items, waiting, console text, artifacts), global shared libraries and credentials
(script console, `scripts.py`) and health. CSRF crumbs are fetched once per client (they are
bound to the web session, whose cookie the client keeps) and refreshed on a crumb rejection;
a Jenkins without a crumb issuer (404) is used without them. Nested job names (`folder/job`)
are quoted per segment: `/job/folder/job/my%20job`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from mockyard.jenkins import scripts
from mockyard.jenkins.jobs import BranchJob, JobConfig, parse_job_config
from mockyard.jenkins.scripts import Library
from mockyard_emulators.core.http import trust_env

FINISHED = ("SUCCESS", "UNSTABLE", "FAILURE", "NOT_BUILT", "ABORTED")


class JenkinsError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class JenkinsNotFound(JenkinsError):
    pass


class QueueItemCancelled(JenkinsError):
    """The queue item was cancelled before it started a build."""


class JenkinsTimeout(JenkinsError, TimeoutError):
    pass


def job_path(full_name: str) -> str:
    """`folder/my job` -> `/job/folder/job/my%20job` (each segment quoted)."""
    segments = [s for s in full_name.strip("/").split("/") if s]
    if not segments:
        raise ValueError("job name must not be empty")
    return "".join(f"/job/{quote(s, safe='')}" for s in segments)


def artifact_path(relative: str) -> str:
    return "/".join(quote(s, safe="") for s in relative.split("/"))


def queue_id_from_location(location: str) -> int:
    """`http://jenkins/queue/item/12/` -> 12."""
    parts = [p for p in httpx.URL(location).path.split("/") if p]
    if len(parts) >= 3 and parts[-3:-1] == ["queue", "item"] and parts[-1].isdigit():
        return int(parts[-1])
    raise JenkinsError(f"unexpected queue item location {location!r}")


@dataclass(frozen=True)
class JobSummary:
    name: str
    full_name: str
    url: str
    cls: str

    @property
    def kind(self) -> str:
        simple = self.cls.rsplit(".", 1)[-1]
        return {"WorkflowJob": "pipeline", "FreeStyleProject": "freestyle",
                "WorkflowMultiBranchProject": "multibranch", "Folder": "folder"}.get(simple, simple)


@dataclass(frozen=True)
class BuildInfo:
    job: str
    number: int
    result: str | None
    building: bool
    duration_ms: int
    timestamp_ms: int
    url: str
    parameters: dict[str, Any] = field(default_factory=dict)
    causes: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    """Artifact paths relative to the build's artifact root."""
    revisions: tuple[str, ...] = ()
    """Git SHAs the build checked out (Git plugin's build data)."""
    remote_urls: tuple[str, ...] = ()

    @property
    def finished(self) -> bool:
        return not self.building and self.result is not None

    @classmethod
    def from_json(cls, job: str, raw: Mapping[str, Any]) -> BuildInfo:
        params: dict[str, Any] = {}
        causes: list[str] = []
        revisions: list[str] = []
        remotes: list[str] = []
        for action in raw.get("actions") or []:
            if not isinstance(action, Mapping):
                continue
            for p in action.get("parameters") or []:
                params[str(p.get("name"))] = p.get("value")
            causes += [str(c.get("shortDescription", "")) for c in action.get("causes") or []]
            rev = action.get("lastBuiltRevision")
            if isinstance(rev, Mapping) and rev.get("SHA1"):
                revisions.append(str(rev["SHA1"]))
            remotes += [str(u) for u in action.get("remoteUrls") or []]
        return cls(
            job=job,
            number=int(raw["number"]),
            result=raw.get("result"),
            building=bool(raw.get("building")),
            duration_ms=int(raw.get("duration") or 0),
            timestamp_ms=int(raw.get("timestamp") or 0),
            url=str(raw.get("url") or ""),
            parameters=params,
            causes=tuple(causes),
            artifacts=tuple(str(a["relativePath"]) for a in raw.get("artifacts") or []),
            revisions=tuple(dict.fromkeys(revisions)),
            remote_urls=tuple(dict.fromkeys(remotes)),
        )


_BUILD_TREE = (
    "number,result,building,duration,timestamp,url,artifacts[relativePath],"
    "actions[parameters[name,value],causes[shortDescription],lastBuiltRevision[SHA1],remoteUrls]"
)


def _param_value(v: Any) -> str:
    """A form value for `buildWithParameters` (booleans as Jenkins writes them)."""
    return ("true" if v else "false") if isinstance(v, bool) else str(v)


@dataclass(frozen=True)
class PendingInput:
    """An `input` step waiting in a build (pipeline-rest-api `wfapi/pendingInputActions`)."""

    id: str
    message: str
    proceed_text: str
    parameters: tuple[str, ...] = ()
    """Names of the input's parameters (`input parameters: [...]`)."""

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> PendingInput:
        return cls(id=str(raw.get("id")), message=str(raw.get("message") or ""),
                   proceed_text=str(raw.get("proceedText") or "Proceed"),
                   parameters=tuple(str(p.get("name")) for p in raw.get("inputs") or []))


@dataclass(frozen=True)
class Stage:
    """One stage of a Pipeline build (pipeline-rest-api `wfapi/describe`)."""

    name: str
    status: str
    """SUCCESS, FAILED, ABORTED, UNSTABLE, IN_PROGRESS, PAUSED_PENDING_INPUT, NOT_EXECUTED."""
    duration_ms: int = 0
    start_ms: int = 0
    tag: str | None = None
    """Declarative's `STAGE_STATUS` (SKIPPED_FOR_CONDITIONAL, SKIPPED_FOR_FAILURE,
    SKIPPED_FOR_RESTART, ...) when the stage carries one."""
    error: str | None = None

    @property
    def skipped(self) -> bool:
        return bool(self.tag and self.tag.startswith("SKIPPED"))


def _jobs_tree(depth: int) -> str:
    tree = "name,fullName,url,_class"
    for _ in range(depth):
        tree = f"name,fullName,url,_class,jobs[{tree}]"
    return f"jobs[{tree}]"


class JenkinsClient:
    """Synchronous client; `base_url` is Jenkins's root (`http://127.0.0.1:8080`)."""

    def __init__(self, base_url: str, *, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None,
                 auth: tuple[str, str] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport,
                                  auth=auth, follow_redirects=False,
                                  trust_env=trust_env(self.base_url))
        self._crumb: tuple[str, str] | None = None
        self._crumb_checked = False

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> JenkinsClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- transport ---------------------------------------------------------------------------
    def _check(self, resp: httpx.Response, what: str, ok: tuple[int, ...] = ()) -> httpx.Response:
        if resp.status_code < 300 or resp.status_code in ok:
            return resp
        text = resp.text.strip()[:500]
        if resp.status_code == 404:
            raise JenkinsNotFound(f"{what}: not found (404)", 404)
        raise JenkinsError(f"{what}: HTTP {resp.status_code}: {text}", resp.status_code)

    def get(self, path: str, **kw: Any) -> httpx.Response:
        return self._http.get(path, **kw)

    def get_json(self, path: str, what: str | None = None, **params: Any) -> dict[str, Any]:
        resp = self._check(self.get(path, params=params or None), what or f"GET {path}")
        return dict(resp.json())

    def crumb(self, *, refresh: bool = False) -> tuple[str, str] | None:
        """(header, value), or None when Jenkins has no crumb issuer (CSRF protection off)."""
        if refresh or not self._crumb_checked:
            resp = self._http.get("/crumbIssuer/api/json")
            self._crumb_checked = True
            if resp.status_code == 404:
                self._crumb = None
            else:
                data = self._check(resp, "crumb issuer").json()
                self._crumb = (str(data["crumbRequestField"]), str(data["crumb"]))
        return self._crumb

    def post(self, path: str, **kw: Any) -> httpx.Response:
        """POST with the crumb header; one retry with a fresh crumb on a crumb rejection."""
        base = dict(kw.pop("headers", None) or {})
        resp: httpx.Response | None = None
        for attempt in (0, 1):
            headers = dict(base)
            crumb = self.crumb(refresh=attempt == 1)
            if crumb is not None:
                headers[crumb[0]] = crumb[1]
            resp = self._http.post(path, headers=headers, **kw)
            if not (resp.status_code == 403 and "crumb" in resp.text.lower()):
                break
        assert resp is not None
        return resp

    # -- health ------------------------------------------------------------------------------
    def info(self) -> dict[str, Any]:
        return self.get_json("/api/json", "Jenkins info", tree="mode,numExecutors,quietingDown")

    def version(self) -> str | None:
        return self.get("/api/json", params={"tree": "mode"}).headers.get("x-jenkins")

    def plugins(self) -> list[dict[str, Any]]:
        raw = self.get_json("/pluginManager/api/json", "plugins", depth=1,
                            tree="plugins[shortName,version,active,enabled]")
        return list(raw.get("plugins") or [])

    def failed_plugins(self) -> list[dict[str, str]]:
        return list(self.run_script(scripts.failed_plugins()))

    # -- scripts -----------------------------------------------------------------------------
    def script(self, text: str, *, check: bool = True) -> str:
        """Run a Groovy script in the script console and return its output. The console
        answers 200 even when the script throws: with `check` (the default) an output that
        is a Groovy/Java stack trace raises `ScriptError` instead of being returned."""
        resp = self.post("/scriptText", data={"script": text})
        out = self._check(resp, f"script {scripts.op_of(text) or ''}".strip()).text
        if check and scripts.RESULT_MARKER not in out and (err := scripts.groovy_error(out)):
            raise scripts.ScriptError(f"Groovy script failed: {err}\n{out.strip()[-3000:]}")
        return out

    def run_script(self, text: str) -> Any:
        """Run a `scripts.py` script and return its parsed result line."""
        return scripts.parse_result(self.script(text), scripts.op_of(text) or "script")

    # -- jobs --------------------------------------------------------------------------------
    def jobs(self, *, recursive: bool = True, depth: int = 4) -> list[JobSummary]:
        raw = self.get_json("/api/json", "job list", tree=_jobs_tree(depth if recursive else 0))
        out: list[JobSummary] = []

        def visit(items: list[dict[str, Any]]) -> None:
            for j in items:
                out.append(JobSummary(str(j.get("name")), str(j.get("fullName") or j.get("name")),
                                      str(j.get("url") or ""), str(j.get("_class") or "")))
                if recursive and j.get("jobs"):
                    visit(j["jobs"])

        visit(raw.get("jobs") or [])
        return out

    def job(self, full_name: str) -> dict[str, Any] | None:
        resp = self.get(f"{job_path(full_name)}/api/json", params={
            "tree": "name,fullName,_class,buildable,nextBuildNumber,lastBuild[number],"
                    "property[parameterDefinitions[name]],inQueue"})
        if resp.status_code == 404:
            return None
        return dict(self._check(resp, f"job {full_name}").json())

    def exists(self, full_name: str) -> bool:
        return self.job(full_name) is not None

    def config_xml(self, full_name: str) -> str:
        return self._check(self.get(f"{job_path(full_name)}/config.xml"),
                           f"config of job {full_name}").text

    def inspect(self, full_name: str) -> JobConfig:
        return parse_job_config(self.config_xml(full_name))

    def create_job(self, full_name: str, config_xml: str, *, update: bool = True) -> None:
        """Create a job (in its folder, for `folder/name`); update it if it exists."""
        parent, _, leaf = full_name.strip("/").rpartition("/")
        base = job_path(parent) if parent else ""
        headers = {"Content-Type": "application/xml"}
        resp = self.post(f"{base}/createItem", params={"name": leaf},
                         content=config_xml.encode(), headers=headers)
        if resp.status_code == 400 and "already exists" in resp.text and update:
            self.update_job(full_name, config_xml)
            return
        self._check(resp, f"create job {full_name}")

    def update_job(self, full_name: str, config_xml: str) -> None:
        resp = self.post(f"{job_path(full_name)}/config.xml", content=config_xml.encode(),
                         headers={"Content-Type": "application/xml"})
        self._check(resp, f"update job {full_name}")

    def create_branch_job(self, full_name: str, job: BranchJob) -> JobConfig:
        self.create_job(full_name, job.to_xml())
        return self.inspect(full_name)

    def delete_job(self, full_name: str) -> bool:
        """Delete a job (and its builds); False if it did not exist."""
        resp = self.post(f"{job_path(full_name)}/doDelete")
        if resp.status_code == 404:
            return False
        self._check(resp, f"delete job {full_name}", ok=(302,))
        return True

    # -- builds ------------------------------------------------------------------------------
    def trigger(self, job: str, parameters: Mapping[str, Any] | None = None) -> int:
        """Queue a build; returns the queue item id. A parameterized job without `parameters`
        is built with its defaults (`buildWithParameters` with no values)."""
        info = self.job(job)
        if info is None:
            raise JenkinsNotFound(f"job {job!r} not found", 404)
        defined = [p.get("name") for prop in info.get("property") or []
                   for p in (prop.get("parameterDefinitions") or [])]
        if parameters and not defined:
            raise JenkinsError(f"job {job!r} declares no parameters; give them when creating "
                               "the job (`parameters=` on the job builder)")
        unknown = sorted(set(parameters or {}) - set(defined))
        if unknown:
            raise JenkinsError(f"job {job!r} has no parameter(s) {', '.join(unknown)} "
                               f"(declared: {', '.join(map(str, defined))})")
        if defined:
            resp = self.post(f"{job_path(job)}/buildWithParameters",
                             data={k: _param_value(v) for k, v in (parameters or {}).items()})
        else:
            resp = self.post(f"{job_path(job)}/build")
        self._check(resp, f"trigger {job}")
        location = resp.headers.get("location")
        if not location:
            raise JenkinsError(f"trigger {job}: Jenkins returned no queue item location")
        return queue_id_from_location(location)

    def queue_item(self, queue_id: int) -> dict[str, Any]:
        return self.get_json(f"/queue/item/{queue_id}/api/json", f"queue item {queue_id}")

    def queue(self) -> list[dict[str, Any]]:
        """Queue items: `id`, `why`, `task.name` (`part of <job> #<n>` for a pipeline's
        `node` step)."""
        raw = self.get_json("/queue/api/json", "queue", tree="items[id,why,task[name]]")
        return list(raw.get("items") or [])

    def wait_queue(self, queue_id: int, *, timeout: float = 120.0, interval: float = 0.5) -> int:
        """The build number a queue item became; raises QueueItemCancelled or JenkinsTimeout."""
        deadline = time.monotonic() + timeout
        delay = min(0.1, interval)
        last: dict[str, Any] = {}
        while True:
            last = self.queue_item(queue_id)
            if last.get("cancelled"):
                raise QueueItemCancelled(f"queue item {queue_id} was cancelled "
                                         f"({last.get('why') or 'no reason given'})")
            executable = last.get("executable")
            if isinstance(executable, Mapping) and executable.get("number") is not None:
                return int(executable["number"])
            if time.monotonic() > deadline:
                raise JenkinsTimeout(f"queue item {queue_id} did not start a build in "
                                     f"{timeout:g}s (why: {last.get('why')})")
            time.sleep(delay)
            delay = min(delay * 2, interval)

    def build(self, job: str, number: int) -> BuildInfo:
        raw = self.get_json(f"{job_path(job)}/{number}/api/json", f"build {job} #{number}",
                            tree=_BUILD_TREE)
        return BuildInfo.from_json(job, raw)

    def wait_build(self, job: str, number: int, *, timeout: float = 300.0,
                   interval: float = 1.0) -> BuildInfo:
        deadline = time.monotonic() + timeout
        delay = min(0.1, interval)
        while True:
            info = self.build(job, number)
            if info.finished:
                return info
            if time.monotonic() > deadline:
                raise JenkinsTimeout(f"build {job} #{number} still running after {timeout:g}s")
            time.sleep(delay)
            delay = min(delay * 2, interval)  # quick builds return quickly

    def build_numbers(self, job: str) -> list[int]:
        raw = self.get_json(f"{job_path(job)}/api/json", f"builds of {job}",
                            tree="builds[number]{0,100}")
        return sorted(int(b["number"]) for b in raw.get("builds") or [])

    def latest_build_number(self, job: str) -> int | None:
        raw = self.get_json(f"{job_path(job)}/api/json", f"job {job}", tree="lastBuild[number]")
        last = raw.get("lastBuild")
        return int(last["number"]) if isinstance(last, Mapping) else None

    def console(self, job: str, number: int) -> str:
        return self._check(self.get(f"{job_path(job)}/{number}/consoleText"),
                           f"console of {job} #{number}").text

    def artifact(self, job: str, number: int, relative_path: str) -> bytes:
        url = f"{job_path(job)}/{number}/artifact/{artifact_path(relative_path)}"
        return self._check(self.get(url), f"artifact {relative_path} of {job} #{number}").content

    def test_report(self, job: str, number: int) -> dict[str, Any] | None:
        """JUnit results (`passCount`/`failCount`/`skipCount`, suites), None without any."""
        resp = self.get(f"{job_path(job)}/{number}/testReport/api/json",
                        params={"tree": "passCount,failCount,skipCount,"
                                        "suites[name,cases[className,name,status]]"})
        if resp.status_code == 404:
            return None
        return dict(self._check(resp, f"test report of {job} #{number}").json())

    def stop_build(self, job: str, number: int) -> None:
        self._check(self.post(f"{job_path(job)}/{number}/stop"), f"stop {job} #{number}",
                    ok=(302,))

    def cancel_queue_item(self, queue_id: int) -> None:
        self._check(self.post("/queue/cancelItem", params={"id": queue_id}),
                    f"cancel queue item {queue_id}", ok=(302,))

    def builds_since(self, job: str, since_ms: int) -> list[int]:
        """Numbers of the builds of `job` that started at or after `since_ms`."""
        raw = self.get_json(f"{job_path(job)}/api/json", f"builds of {job}",
                            tree="builds[number,timestamp]{0,100}")
        return sorted(int(b["number"]) for b in raw.get("builds") or []
                      if int(b.get("timestamp") or 0) >= since_ms)

    # -- input steps -------------------------------------------------------------------------
    def pending_inputs(self, job: str, number: int) -> list[PendingInput]:
        resp = self.get(f"{job_path(job)}/{number}/wfapi/pendingInputActions")
        if resp.status_code == 404 and self.build(job, number):
            return []  # no input action yet (or not a Pipeline build)
        raw = self._check(resp, f"pending inputs of {job} #{number}").json()
        return [PendingInput.from_json(r) for r in raw or []]

    def _input_id(self, job: str, number: int, input_id: str | None) -> str:
        pending = self.pending_inputs(job, number)
        if input_id is None:
            if not pending:
                raise JenkinsError(f"build {job} #{number} waits for no input")
            return pending[0].id
        for p in pending:
            if p.id.lower() == input_id.lower():
                return p.id
        raise JenkinsError(f"build {job} #{number} has no pending input {input_id!r} "
                           f"(pending: {', '.join(p.id for p in pending) or 'none'})")

    def proceed_input(self, job: str, number: int, input_id: str | None = None,
                      parameters: Mapping[str, Any] | None = None) -> str:
        """Answer an `input` with Proceed (the first pending one when `input_id` is None),
        with values for its parameters; returns the input id."""
        iid = self._input_id(job, number, input_id)
        base = f"{job_path(job)}/{number}/input/{quote(iid, safe='')}"
        if parameters:
            form = {"json": json.dumps({"parameter": [
                {"name": k, "value": v} for k, v in parameters.items()]}), "proceed": "Proceed"}
            resp = self.post(f"{base}/submit", data=form)
        else:
            resp = self.post(f"{base}/proceedEmpty")
        self._check(resp, f"proceed input {iid} of {job} #{number}", ok=(302,))
        return iid

    def abort_input(self, job: str, number: int, input_id: str | None = None) -> str:
        """Answer an `input` with Abort (the build ends ABORTED, "Rejected by ...")."""
        iid = self._input_id(job, number, input_id)
        resp = self.post(f"{job_path(job)}/{number}/input/{quote(iid, safe='')}/abort")
        self._check(resp, f"abort input {iid} of {job} #{number}", ok=(302,))
        return iid

    # -- stages ------------------------------------------------------------------------------
    def stages(self, job: str, number: int, *, tags: bool = True) -> list[Stage]:
        """The build's stages in order with status and duration (`wfapi/describe`), plus
        declarative's skip tags (a script-console read) when `tags`."""
        raw = self.get_json(f"{job_path(job)}/{number}/wfapi/describe",
                            f"stages of {job} #{number}")
        found = self.run_script(scripts.stage_tags(job, number)) if tags else {}
        return [Stage(name=str(s.get("name")), status=str(s.get("status")),
                      duration_ms=int(s.get("durationMillis") or 0),
                      start_ms=int(s.get("startTimeMillis") or 0),
                      tag=found.get(str(s.get("name"))),
                      error=(s.get("error") or {}).get("message"))
                for s in raw.get("stages") or []]

    def restart_from_stage(self, job: str, number: int, stage: str) -> int:
        """Declarative "Restart from Stage" of a finished build; returns the queue item id."""
        return int(self.run_script(scripts.restart_from_stage(job, number, stage))["queue_id"])

    # -- settings ----------------------------------------------------------------------------
    def set_executors(self, count: int) -> int:
        """Executors of the built-in node (0: Pipeline builds start, their `node` waits)."""
        return int(self.run_script(scripts.set_executors(count))["executors"])

    def set_global_env(self, values: Mapping[str, str | None]) -> dict[str, str]:
        """Global environment variables (None removes one); returns all of them."""
        return dict(self.run_script(scripts.set_global_env(values)))

    def reapply(self) -> dict[str, Any]:
        """Configuration as Code, then Mockyard's settings and Job DSL seeds, again."""
        return dict(self.run_script(scripts.reapply()))

    def whoami(self) -> dict[str, Any]:
        return self.get_json("/whoAmI/api/json", "whoAmI")

    # -- libraries ---------------------------------------------------------------------------
    def configure_library(self, name: str, repository_url: str, *, default_version: str = "main",
                          implicit: bool = False, allow_version_override: bool = True,
                          include_in_changesets: bool = False,
                          credentials_id: str | None = None) -> Library:
        raw = self.run_script(scripts.configure_library(
            name, repository_url, default_version=default_version, implicit=implicit,
            allow_version_override=allow_version_override,
            include_in_changesets=include_in_changesets, credentials_id=credentials_id))
        return Library.from_result(raw)

    def libraries(self) -> list[Library]:
        return [Library.from_result(r) for r in self.run_script(scripts.list_libraries())]

    def remove_library(self, name: str) -> bool:
        return name in self.run_script(scripts.remove_libraries([name]))

    def remove_all_libraries(self) -> list[str]:
        return list(self.run_script(scripts.remove_libraries(None)))

    # -- credentials -------------------------------------------------------------------------
    def create_username_password(self, credential_id: str, username: str, password: str, *,
                                 description: str = "Created by Mockyard") -> None:
        self.run_script(scripts.create_username_password(
            credential_id, username, password, description=description))

    def create_secret_text(self, credential_id: str, secret: str, *,
                           description: str = "Created by Mockyard") -> None:
        self.run_script(scripts.create_secret_text(credential_id, secret,
                                                   description=description))

    def create_secret_file(self, credential_id: str, file_name: str, content: bytes | str, *,
                           description: str = "Created by Mockyard") -> None:
        data = content.encode() if isinstance(content, str) else content
        self.run_script(scripts.create_secret_file(credential_id, file_name, data,
                                                   description=description))

    def create_ssh_key(self, credential_id: str, username: str, private_key: str, *,
                       passphrase: str | None = None,
                       description: str = "Created by Mockyard") -> None:
        self.run_script(scripts.create_ssh_key(credential_id, username, private_key,
                                               passphrase=passphrase, description=description))

    def credentials(self) -> list[dict[str, Any]]:
        return list(self.run_script(scripts.list_credentials()))

    def remove_credentials(self, ids: list[str] | None) -> list[str]:
        return list(self.run_script(scripts.remove_credentials(ids)))

    # -- baseline ----------------------------------------------------------------------------
    def baseline(self, *, wait_seconds: float = 30.0) -> dict[str, Any]:
        """No jobs, no libraries, no credentials, empty queue; returns what was removed."""
        return dict(self.run_script(scripts.baseline(wait_seconds=wait_seconds)))
