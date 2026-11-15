"""``yard.jenkins``: the real Jenkins in the hub (cluster backend only; docs/jenkins.md).

::

    jk = yard.jenkins
    jk.configure_library("example", "acme/jenkins-library")
    job = jk.create_branch_job("acme/app", "main")          # Pipeline script from SCM
    build = jk.run(job, parameters={"GREETING": "hi"})      # waits; asserts SUCCESS
    assert "EXAMPLE_LIBRARY" in build.console
    build.artifact("build-info.txt")

Repositories given as ``owner/name`` become the GHES emulator's in-cluster clone URL
(``http://ghes.acme.test/acme/app.git``); full URLs are used as given. Jobs, libraries and
credentials created through the facade are removed when the test ends, and every reset brings
Jenkins back to its baseline (no jobs, no libraries, no credentials) without restarting it. After
each build the facade starts or observes, it reports ``jenkins/jobs/<job>/builds/<n>`` and
``jenkins/jobs/<job>`` to the control journal, so builds appear in the state folder and timeline.
"""

from __future__ import annotations

import time
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from mockyard.core import timing
from mockyard.jenkins.client import (
    BuildInfo,
    JenkinsClient,
    JenkinsNotFound,
    JenkinsTimeout,
    JobSummary,
)
from mockyard.jenkins.diagnose import diagnose, error_lines, label_hint, waiting_for_label
from mockyard.jenkins.jobs import BranchJob, JobConfig
from mockyard.jenkins.scripts import Library
from mockyard.runtime.journal import EventDraft, entity_path
from mockyard.testing.backend import BackendError
from mockyard.testing.facades import NotYetAvailable, wait_until

if TYPE_CHECKING:
    from mockyard.runtime.client import AdminClient
    from mockyard.testing.yard import Yard, YardSession

SOURCE = "jenkins"
CONSOLE_TAIL = 40
_CLIENT_ATTR = "_mockyard_jenkins_client"


class JenkinsBuildFailed(AssertionError):
    """A build finished with another result than expected (the console tail is included)."""


class JenkinsBuildStuck(AssertionError):
    """A build (or its queue item) timed out waiting for a node label no node has; the
    message names the label and the topology's `jenkins.labels` setting."""


class JenkinsBuildSuspicious(AssertionError):
    """The build's log shows a missing step or plugin, or no step ran at all
    (`mockyard.jenkins.diagnose`); pass ``check_console=False`` to accept it."""


def tail(text: str, lines: int = CONSOLE_TAIL) -> str:
    return "\n".join(text.rstrip("\n").splitlines()[-lines:])


class JenkinsBuild:
    """One finished build: ``number``, ``result``, ``console``, ``artifacts()``,
    ``artifact(path)``."""

    def __init__(self, jenkins: Jenkins, info: BuildInfo) -> None:
        self._jenkins = jenkins
        self.info = info
        self._console: str | None = None

    @property
    def job(self) -> str:
        return self.info.job

    @property
    def number(self) -> int:
        return self.info.number

    @property
    def result(self) -> str | None:
        return self.info.result

    @property
    def parameters(self) -> dict[str, Any]:
        return dict(self.info.parameters)

    @property
    def duration(self) -> float:
        return self.info.duration_ms / 1000

    @property
    def revisions(self) -> tuple[str, ...]:
        return self.info.revisions

    @property
    def console(self) -> str:
        if self._console is None or not self.info.finished:
            self._console = self._jenkins.client.console(self.job, self.number)
        return self._console

    def console_tail(self, lines: int = CONSOLE_TAIL) -> str:
        return tail(self.console, lines)

    def artifacts(self) -> list[str]:
        return list(self.info.artifacts)

    def artifact(self, path: str) -> bytes:
        return self._jenkins.client.artifact(self.job, self.number, path)

    def test_report(self) -> dict[str, Any] | None:
        """JUnit results the build recorded (`passCount`, `failCount`, suites), or None."""
        return self._jenkins.client.test_report(self.job, self.number)

    def refresh(self) -> JenkinsBuild:
        self.info = self._jenkins.client.build(self.job, self.number)
        return self

    def __repr__(self) -> str:
        return f"JenkinsBuild({self.job!r}, #{self.number}, {self.result})"


class Jenkins:
    """The facade; ``client`` is the underlying :class:`JenkinsClient` for anything else."""

    def __init__(self, client: JenkinsClient, *, admin: AdminClient | None = None,
                 ghes_url: str | None = None) -> None:
        self.client = client
        self.admin = admin
        self.ghes_url = ghes_url.rstrip("/") if ghes_url else None
        self.created_jobs: list[str] = []
        self.created_libraries: list[str] = []
        self.created_credentials: list[str] = []
        self.builds: list[JenkinsBuild] = []
        """Builds this test started or observed, in order (consoles go to failure artifacts)."""
        self._configs: dict[str, JobConfig] = {}

    @property
    def url(self) -> str:
        """Jenkins as reachable from the test process (the port-forward)."""
        return self.client.base_url

    # -- repositories ------------------------------------------------------------------------
    def repository_url(self, repo: str) -> str:
        """``owner/name`` -> the GHES emulator's in-cluster clone URL; URLs unchanged."""
        if "://" in repo:
            return repo
        owner, sep, name = repo.partition("/")
        if not sep or not owner or not name or "/" in name:
            raise ValueError(f"repository must be 'owner/name' or a URL, got {repo!r}")
        if self.ghes_url is None:
            raise BackendError("no GHES emulator in this environment: pass a full clone URL")
        return f"{self.ghes_url}/{owner}/{name}.git"

    # -- jobs --------------------------------------------------------------------------------
    def jobs(self) -> list[JobSummary]:
        return self.client.jobs()

    def list_jobs(self) -> list[str]:
        """Full names of every job (folders included), recursively."""
        return [j.full_name for j in self.client.jobs()]

    @timing.timed_wait
    def wait_for_job(self, name: str, *, timeout: float = 30.0) -> dict[str, Any]:
        result: dict[str, Any] = wait_until(lambda: self.client.job(name),
                                            description=f"Jenkins job {name!r}",
                                            timeout=timeout, interval=0.5)
        return result

    def inspect_job(self, name: str) -> JobConfig:
        cfg = self.client.inspect(name)
        self._configs[name] = cfg
        return cfg

    def assert_job(self, name: str, *, repository_url: str | None = None,
                   branch: str | None = None, script_path: str | None = None) -> JobConfig:
        """The job's stored config has these values (``repository_url`` may be ``owner/name``)."""
        cfg = self.inspect_job(name)
        problems = []
        if repository_url is not None:
            want = self.repository_url(repository_url)
            if want not in cfg.repository_urls:
                problems.append(f"repository {list(cfg.repository_urls)} != {want!r}")
        if branch is not None and branch not in cfg.branches:
            problems.append(f"branch {list(cfg.branches)} != {branch!r}")
        if script_path is not None and cfg.script_path != script_path:
            problems.append(f"script path {cfg.script_path!r} != {script_path!r}")
        if problems:
            raise AssertionError(f"Jenkins job {name!r}: " + "; ".join(problems))
        return cfg

    def create_job(self, name: str, config_xml: str) -> JobConfig:
        self.client.create_job(name, config_xml)
        if name not in self.created_jobs:
            self.created_jobs.append(name)
        cfg = self.inspect_job(name)
        self._report_job(name)
        return cfg

    def create_branch_job(self, repo: str, branch: str, name: str | None = None, *,
                          script_path: str = "Jenkinsfile",
                          parameters: Mapping[str, str] | None = None,
                          credentials_id: str | None = None, lightweight: bool = True) -> str:
        """A Pipeline job building ``branch`` of ``repo`` from its ``script_path``; returns
        the job name (default ``<repo name>-<branch>``)."""
        url = self.repository_url(repo)
        if name is None:
            base = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
            name = f"{base}-{branch}".replace("/", "-")
        job = BranchJob(url, branch, script_path=script_path, credentials_id=credentials_id,
                        parameters=dict(parameters or {}), lightweight=lightweight)
        self.create_job(name, job.to_xml())
        return name

    def delete_job(self, name: str) -> bool:
        if name in self.created_jobs:
            self.created_jobs.remove(name)
        return self.client.delete_job(name)

    # -- builds ------------------------------------------------------------------------------
    def latest_build_number(self, job: str) -> int | None:
        return self.client.latest_build_number(job)

    def run(self, job: str, parameters: Mapping[str, Any] | None = None, *,
            timeout: float = 300.0, expected_result: str | None = "SUCCESS",
            check_console: bool = True) -> JenkinsBuild:
        """Trigger a build, wait for it, report it, check its result (None: no check).

        With ``check_console`` a build whose log shows a missing step (`No such DSL method`)
        or that ran no step at all raises :class:`JenkinsBuildSuspicious`, naming the
        plugin that likely provides it, even when the result is the expected one."""
        deadline = time.monotonic() + timeout
        queue_id = self.client.trigger(job, parameters)
        try:
            number = self.client.wait_queue(queue_id, timeout=timeout)
        except JenkinsTimeout as e:
            label = waiting_for_label(str(e))
            if label is None:
                raise
            raise JenkinsBuildStuck(f"Jenkins job {job}: {label_hint(label)} ({e})") from None
        info = self._wait_build(job, number, max(deadline - time.monotonic(), 1))
        return self._finish(info, expected_result, check_console)

    def _wait_build(self, job: str, number: int, timeout: float) -> BuildInfo:
        """`wait_build`, but a timeout caused by a label no node has says so."""
        try:
            return self.client.wait_build(job, number, timeout=timeout)
        except JenkinsTimeout as e:
            try:
                console = self.client.console(job, number)
                # A `node` step waits in the queue as "part of <job> #<n>"; its reason names
                # the label at once (the console only says so after minutes, if at all).
                leaf = job.rsplit("/", 1)[-1]
                whys = [str(i.get("why") or "") for i in self.client.queue()
                        if (name := str((i.get("task") or {}).get("name") or "")).endswith(
                            f" #{number}") and leaf in name]
            except Exception:  # report the timeout itself
                raise e from None
            label = waiting_for_label("\n".join([console, *whys]))
            if label is None:
                raise
            build = JenkinsBuild(self, self.client.build(job, number))
            if not any(b.job == job and b.number == number for b in self.builds):
                self.builds.append(build)
            raise JenkinsBuildStuck(
                f"Jenkins build {job} #{number} did not finish in {timeout:g}s: "
                f"{label_hint(label)}; console tail:\n{tail(console)}") from None

    @timing.timed_wait
    def wait_for_build(self, job: str, *, after: int | None = None, timeout: float = 300.0,
                       expected_result: str | None = "SUCCESS",
                       check_console: bool = True) -> JenkinsBuild:
        """The first build numbered above ``after`` (any build when None, then the latest),
        once finished; started by anyone (an SCM trigger, the application under test)."""
        deadline = time.monotonic() + timeout

        def candidate() -> int | None:
            numbers = self.client.build_numbers(job)
            newer = [n for n in numbers if after is None or n > after]
            if not newer:
                return None
            return min(newer) if after is not None else max(newer)

        number = wait_until(candidate, description=f"a build of {job!r} after #{after}",
                            timeout=timeout, interval=0.5)
        info = self._wait_build(job, number, max(deadline - time.monotonic(), 1))
        return self._finish(info, expected_result, check_console)

    def build(self, job: str, number: int) -> JenkinsBuild:
        """An existing build (waited for and reported, not checked)."""
        return self._finish(self.client.wait_build(job, number), None, False)

    def _finish(self, info: BuildInfo, expected: str | None,
                check_console: bool = True) -> JenkinsBuild:
        build = JenkinsBuild(self, info)
        if not any(b.job == build.job and b.number == build.number for b in self.builds):
            self.builds.append(build)
        self._report_build(build)
        problem = diagnose(build.console, build.result) if check_console else None
        if expected is not None and build.result != expected:
            raise JenkinsBuildFailed(
                f"Jenkins build {build.job} #{build.number} finished {build.result}, expected "
                f"{expected}" + (f" ({problem.message()})" if problem else "")
                + "".join(f"\n  error: {e}" for e in error_lines(build.console))
                + f"\nconsole tail:\n{build.console_tail()}")
        if problem is not None:
            raise JenkinsBuildSuspicious(
                f"Jenkins build {build.job} #{build.number} finished {build.result} but "
                f"{problem.message()}; console tail:\n{build.console_tail()}")
        return build

    # -- libraries and credentials -----------------------------------------------------------
    def configure_library(self, name: str, repo: str, default_version: str = "main",
                          implicit: bool = False, *, credentials_id: str | None = None,
                          allow_version_override: bool = True) -> Library:
        lib = self.client.configure_library(
            name, self.repository_url(repo), default_version=default_version, implicit=implicit,
            credentials_id=credentials_id, allow_version_override=allow_version_override)
        if name not in self.created_libraries:
            self.created_libraries.append(name)
        return lib

    def list_libraries(self) -> list[Library]:
        return self.client.libraries()

    def remove_library(self, name: str) -> bool:
        if name in self.created_libraries:
            self.created_libraries.remove(name)
        return self.client.remove_library(name)

    def create_credential(self, credential_id: str, username: str, password: str) -> str:
        """A global username/password credential (e.g. a GHES user and token) for private
        repositories: pass its id as ``credentials_id``."""
        self.client.create_username_password(credential_id, username, password)
        if credential_id not in self.created_credentials:
            self.created_credentials.append(credential_id)
        return credential_id

    # -- lifecycle ---------------------------------------------------------------------------
    def cleanup(self) -> None:
        """Remove what this facade created (end of test)."""
        for name in reversed(self.created_jobs):
            try:
                self.client.delete_job(name)
            except JenkinsNotFound:
                pass
        if self.created_libraries:
            self.client.run_script(_remove_libraries(self.created_libraries))
        if self.created_credentials:
            self.client.remove_credentials(list(self.created_credentials))
        self.forget()

    def forget(self) -> None:
        self.created_jobs.clear()
        self.created_libraries.clear()
        self.created_credentials.clear()
        self._configs.clear()

    def write_artifacts(self, dest: Path) -> list[Path]:
        """Console text of every build this test started or observed, under ``dest/jenkins``."""
        out = []
        for b in self.builds:
            path = dest / "jenkins" / b.job.replace("/", "__") / f"{b.number}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.write_text(b.console)
            except Exception as exc:  # artifacts are best effort
                path.write_text(f"(console not available: {type(exc).__name__}: {exc})\n")
            out.append(path)
        return out

    # -- observability -----------------------------------------------------------------------
    def _append(self, drafts: list[EventDraft]) -> None:
        if self.admin is None:
            return
        try:
            self.admin.append(drafts)
        except httpx.HTTPError as exc:
            warnings.warn(f"mockyard: could not report Jenkins activity: {exc}", stacklevel=3)

    def _job_state(self, name: str) -> dict[str, Any]:
        cfg = self._configs.get(name)
        if cfg is None:
            try:
                cfg = self.inspect_job(name)
            except Exception:  # a job we cannot read (deleted meanwhile): report what we know
                cfg = None
        last = next((b for b in reversed(self.builds) if b.job == name), None)
        return {
            "name": name,
            "kind": cfg.kind if cfg else None,
            "repository": cfg.repository_url if cfg else None,
            "branch": cfg.branch if cfg else None,
            "script_path": cfg.script_path if cfg else None,
            "parameters": dict(cfg.parameters) if cfg else {},
            "last_build": {"number": last.number, "result": last.result} if last else None,
        }

    def _report_job(self, name: str) -> None:
        self._append([EventDraft(SOURCE, "jenkins.job.updated", data={"job": name},
                                 entity=entity_path("jenkins", "jobs", name),
                                 state=self._job_state(name))])

    def _report_build(self, build: JenkinsBuild) -> None:
        try:
            console = build.console
        except Exception as exc:
            console = f"(console not available: {exc})"
        state = {
            "job": build.job,
            "number": build.number,
            "result": build.result,
            "duration_ms": build.info.duration_ms,
            "timestamp_ms": build.info.timestamp_ms,
            "parameters": build.parameters,
            "causes": list(build.info.causes),
            "revisions": list(build.revisions),
            "remote_urls": list(build.info.remote_urls),
            "artifacts": build.artifacts(),
            "console_tail": tail(console),
        }
        entity = entity_path("jenkins", "jobs", build.job, "builds", build.number)
        self._append([
            EventDraft(SOURCE, "jenkins.build.completed",
                       data={"job": build.job, "number": build.number, "result": build.result},
                       entity=entity, state=state),
            EventDraft(SOURCE, "jenkins.job.updated", data={"job": build.job},
                       entity=entity_path("jenkins", "jobs", build.job),
                       state=self._job_state(build.job)),
        ])


def _remove_libraries(names: list[str]) -> str:
    from mockyard.jenkins import scripts

    return scripts.remove_libraries(list(names))


# -- wiring into Yard (yard.py calls these) -----------------------------------------------------
def session_client(session: YardSession) -> JenkinsClient:
    """The session's Jenkins client (one per session; Jenkins only on the cluster backend)."""
    client = getattr(session, _CLIENT_ATTR, None)
    if client is None:
        url = session.endpoints.components.get("jenkins")
        if url is None:
            where = ("a cluster environment without Jenkins"
                     if session.endpoints.clusters else "the local or attach backend")
            raise BackendError(
                "yard.jenkins needs the cluster backend with a topology that deploys Jenkins "
                f"(a `jenkins:` section; docs/jenkins.md); this session uses {where}")
        client = JenkinsClient(url, timeout=60.0)
        setattr(session, _CLIENT_ATTR, client)
    return client


def close_session(session: YardSession) -> None:
    client = getattr(session, _CLIENT_ATTR, None)
    if client is not None:
        client.close()
        setattr(session, _CLIENT_ATTR, None)


class JenkinsUnavailable(NotYetAvailable):
    """This session has no Jenkins (local/attach backend, or a topology without `jenkins:`)."""


def facade_for(yard: Yard) -> Jenkins:
    session = getattr(yard, "session", None)
    if session is None or not has_jenkins(session):
        where = ("a cluster environment without Jenkins"
                 if session is not None and session.endpoints.clusters
                 else "the local or attach backend")
        raise JenkinsUnavailable(
            "yard.jenkins needs the cluster backend with a topology that deploys Jenkins "
            f"(a `jenkins:` section; docs/jenkins.md); this session uses {where}")
    variables = session.endpoints.info.get("variables") or {}
    return Jenkins(session_client(session), admin=session.admin,
                   ghes_url=variables.get("ghes.url"))


def has_jenkins(session: YardSession) -> bool:
    return "jenkins" in session.endpoints.components


def reset(yard: Yard) -> dict[str, Any] | None:
    """Back to baseline (no jobs, libraries, credentials) before control's reset."""
    if not has_jenkins(yard.session):
        return None
    result = session_client(yard.session).baseline()
    facade = yard.__dict__.get("jenkins")
    if isinstance(facade, Jenkins):
        facade.forget()
    return result


def end(yard: Yard) -> None:
    facade = yard.__dict__.get("jenkins")
    if isinstance(facade, Jenkins):
        facade.cleanup()


def write_artifacts(yard: Yard, dest: Path) -> list[Path]:
    facade = yard.__dict__.get("jenkins")
    return facade.write_artifacts(dest) if isinstance(facade, Jenkins) else []
