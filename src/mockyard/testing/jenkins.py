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
    PendingInput,
    Stage,
)
from mockyard.jenkins.diagnose import (
    diagnose,
    disk_offline_hint,
    error_lines,
    label_hint,
    node_disks,
    waiting_for_label,
    waiting_for_offline,
)
from mockyard.jenkins.jobs import BranchJob, JobConfig
from mockyard.jenkins.scripts import Library
from mockyard.testing.backend import BackendError
from mockyard.testing.facades import NotYetAvailable, wait_until
from mockyard_emulators.core.journal import EventDraft, entity_path

if TYPE_CHECKING:
    from mockyard.testing.yard import Yard, YardSession
    from mockyard_emulators.core.client import AdminClient

SOURCE = "jenkins"
CONSOLE_TAIL = 40
_CLIENT_ATTR = "_mockyard_jenkins_client"
_AGENTS_ATTR = "_mockyard_jenkins_agents"


class JenkinsBuildFailed(AssertionError):
    """A build finished with another result than expected (the console tail is included);
    `stage` is the first stage that failed (None without one), `build` the JenkinsBuild."""

    build: JenkinsBuild | None = None
    stage: str | None = None


class JenkinsBuildStuck(AssertionError):
    """A build (or its queue item) timed out waiting for a node label no node has; the
    message names the label and the topology's `jenkins.labels` setting."""


def _stuck_hint(text: str, client: Any = None) -> str | None:
    """Why a build waits forever: a label no node has, or one whose nodes are all offline
    (with `client`: because Jenkins took them offline for lack of disk space, if so)."""
    if (label := waiting_for_label(text)) is not None:
        return label_hint(label)
    if (label := waiting_for_offline(text)) is not None:
        disk = None
        if client is not None:
            try:
                disk = disk_offline_hint(node_disks(client.get_json("/computer/api/json",
                                                                    "nodes")))
            except Exception:  # noqa: BLE001 - the hint is an extra; keep the label's
                disk = None
        if disk:
            return f"the build waits for label '{label}', and every node that has it is " \
                   f"offline: {disk}"
        return label_hint(label, offline=True)
    return None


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

    # -- a running build: inputs, stop, wait ---------------------------------------------------
    def pending_inputs(self) -> list[PendingInput]:
        return self._jenkins.client.pending_inputs(self.job, self.number)

    @timing.timed_wait
    def wait_for_input(self, input_id: str | None = None, *, timeout: float = 120.0
                       ) -> PendingInput:
        """Until the build waits in an `input` step (that one, with `input_id`); raises if
        the build finishes first."""

        def pending() -> PendingInput | bool | None:
            found = self.pending_inputs()
            hit = next((p for p in found if input_id is None or p.id.lower() ==
                        input_id.lower()), None)
            if hit is None and self.refresh().info.finished:
                return True  # finished without it
            return hit

        result = wait_until(pending, description=f"an input in {self!r}", timeout=timeout,
                            interval=0.5)
        if not isinstance(result, PendingInput):
            raise JenkinsBuildFailed(
                f"Jenkins build {self.job} #{self.number} finished {self.result} without "
                f"waiting for input{f' {input_id!r}' if input_id else ''}; console tail:\n"
                f"{self.console_tail()}")
        return result

    def proceed(self, parameters: Mapping[str, Any] | None = None, *,
                input_id: str | None = None) -> str:
        """Proceed the pending `input` (with values for its parameters); returns its id."""
        return self._jenkins.client.proceed_input(self.job, self.number, input_id, parameters)

    def abort_input(self, input_id: str | None = None) -> str:
        """Abort the pending `input` ("Rejected by ..."): the build ends ABORTED."""
        return self._jenkins.client.abort_input(self.job, self.number, input_id)

    def stop(self) -> None:
        """Abort the running build (the Stop button)."""
        self._jenkins.client.stop_build(self.job, self.number)

    def wait(self, *, timeout: float = 300.0, expected_result: str | None = "SUCCESS",
             check_console: bool = True) -> JenkinsBuild:
        """Until the build finishes; then the same checks as `yard.jenkins.run`."""
        info = self._jenkins._wait_build(self.job, self.number, timeout)
        self.info = info
        self._console = None
        return self._jenkins._finish(info, expected_result, check_console, build=self)

    # -- stages ---------------------------------------------------------------------------------
    def stages(self) -> list[Stage]:
        """Stages in order: `name`, `status`, `duration_ms`, `tag` (declarative's skip
        reason), `skipped`, `error` (pipeline-rest-api, in the default plugin set)."""
        return self._jenkins.client.stages(self.job, self.number)

    def stage(self, name: str) -> Stage:
        found = [s for s in self.stages() if s.name == name]
        if not found:
            raise KeyError(f"{self!r} has no stage {name!r}")
        return found[-1]

    @property
    def failed_stage(self) -> str | None:
        """The first stage that failed (or was aborted / unstable), None if none did."""
        try:
            return next((s.name for s in self.stages()
                         if s.status in ("FAILED", "ABORTED", "UNSTABLE")), None)
        except Exception:  # not a Pipeline build, no stage view
            return None

    def restart_from(self, stage: str, *, timeout: float = 300.0,
                     expected_result: str | None = "SUCCESS") -> JenkinsBuild:
        """Declarative "Restart from Stage": a new build that skips the stages before
        `stage` (SKIPPED_FOR_RESTART) and reuses this build's stashes and environment."""
        queue_id = self._jenkins.client.restart_from_stage(self.job, self.number, stage)
        number = self._jenkins.client.wait_queue(queue_id, timeout=timeout)
        return self._jenkins.build_for(self.job, number).wait(
            timeout=timeout, expected_result=expected_result)

    def __repr__(self) -> str:
        return f"JenkinsBuild({self.job!r}, #{self.number}, {self.result})"


class Jenkins:
    """The facade; ``client`` is the underlying :class:`JenkinsClient` for anything else."""

    def __init__(self, client: JenkinsClient, *, admin: AdminClient | None = None,
                 ghes_url: str | None = None, users: Mapping[str, Mapping[str, str]] | None = None,
                 agents: AgentControl | None = None) -> None:
        self.client = client
        self._agents = agents
        self.admin = admin
        self.ghes_url = ghes_url.rstrip("/") if ghes_url else None
        self.users: dict[str, dict[str, str]] = {k: dict(v) for k, v in (users or {}).items()}
        """`jenkins.security` users: name -> {password, token} (`as_user`)."""
        self.created_jobs: list[str] = []
        self.created_libraries: list[str] = []
        self.created_credentials: list[str] = []
        self.created_env: list[str] = []
        self.builds: list[JenkinsBuild] = []
        """Builds this test started or observed, in order (consoles go to failure artifacts)."""
        self.since_ms = int(time.time() * 1000) - 2000
        """Builds that started after this (the facade's creation) are observed at the end of
        the test even when nothing waited for them (`observe`)."""
        self._configs: dict[str, JobConfig] = {}
        self._user_clients: dict[str, JenkinsClient] = {}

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
                          parameters: Mapping[str, Any] | None = None,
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
        build = self.start(job, parameters, timeout=timeout)
        info = self._wait_build(job, build.number, max(deadline - time.monotonic(), 1))
        return self._finish(info, expected_result, check_console, build=build)

    def start(self, job: str, parameters: Mapping[str, Any] | None = None, *,
              timeout: float = 120.0) -> JenkinsBuild:
        """Trigger a build and return it once it has a number, without waiting for it to
        finish (to answer its `input`, stop it, watch its stages); `build.wait()` later."""
        queue_id = self.client.trigger(job, parameters)
        try:
            number = self.client.wait_queue(queue_id, timeout=timeout)
        except JenkinsTimeout as e:
            hint = _stuck_hint(str(e), self.client)
            if hint is None:
                raise
            raise JenkinsBuildStuck(f"Jenkins job {job}: {hint} ({e})") from None
        return self.build_for(job, number)

    def build_for(self, job: str, number: int) -> JenkinsBuild:
        """A handle on a build (running or not), remembered for the failure artifacts."""
        for b in self.builds:
            if b.job == job and b.number == number:
                return b.refresh()
        build = JenkinsBuild(self, self.client.build(job, number))
        self.builds.append(build)
        return build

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
            hint = _stuck_hint("\n".join([console, *whys]), self.client)
            if hint is None:
                raise
            build = JenkinsBuild(self, self.client.build(job, number))
            if not any(b.job == job and b.number == number for b in self.builds):
                self.builds.append(build)
            raise JenkinsBuildStuck(
                f"Jenkins build {job} #{number} did not finish in {timeout:g}s: "
                f"{hint}; console tail:\n{tail(console)}") from None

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
                check_console: bool = True, build: JenkinsBuild | None = None) -> JenkinsBuild:
        if build is None:
            build = next((b for b in self.builds
                          if b.job == info.job and b.number == info.number), None)
        if build is None:
            build = JenkinsBuild(self, info)
            self.builds.append(build)
        build.info = info
        self._report_build(build)
        problem = diagnose(build.console, build.result) if check_console else None
        if expected is not None and build.result != expected:
            stage = build.failed_stage
            err = JenkinsBuildFailed(
                f"Jenkins build {build.job} #{build.number} finished {build.result}, expected "
                f"{expected}" + (f" (failed in stage {stage!r})" if stage else "")
                + (f" ({problem.message()})" if problem else "")
                + "".join(f"\n  error: {e}" for e in error_lines(build.console))
                + f"\nconsole tail:\n{build.console_tail()}")
            err.build, err.stage = build, stage
            raise err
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

    def _created(self, credential_id: str) -> str:
        if credential_id not in self.created_credentials:
            self.created_credentials.append(credential_id)
        return credential_id

    def create_credential(self, credential_id: str, username: str, password: str) -> str:
        """A global username/password credential (e.g. a GHES user and token) for private
        repositories: pass its id as ``credentials_id``."""
        self.client.create_username_password(credential_id, username, password)
        return self._created(credential_id)

    def create_secret_text(self, credential_id: str, secret: str) -> str:
        """A global secret text credential (`string(credentialsId: ..., variable: ...)`)."""
        self.client.create_secret_text(credential_id, secret)
        return self._created(credential_id)

    def create_secret_file(self, credential_id: str, file_name: str,
                           content: bytes | str) -> str:
        """A global secret file credential (`file(credentialsId: ..., variable: ...)`)."""
        self.client.create_secret_file(credential_id, file_name, content)
        return self._created(credential_id)

    def create_ssh_key(self, credential_id: str, username: str, private_key: str, *,
                       passphrase: str | None = None) -> str:
        """A global SSH username with private key (`sshUserPrivateKey(...)`)."""
        self.client.create_ssh_key(credential_id, username, private_key, passphrase=passphrase)
        return self._created(credential_id)

    def delete_credential(self, credential_id: str) -> bool:
        if credential_id in self.created_credentials:
            self.created_credentials.remove(credential_id)
        return credential_id in self.client.remove_credentials([credential_id])

    def credentials(self) -> list[dict[str, Any]]:
        """Global credentials: `id`, `type`, `username`."""
        return self.client.credentials()

    # -- global settings (back to the topology's on every reset) ------------------------------
    def set_env(self, **values: str | None) -> dict[str, str]:
        """Global environment variables (``None`` removes one); every reset clears the
        ones a test set (Configuration as Code's are re-applied)."""
        self.created_env += [k for k in values if k not in self.created_env]
        return self.client.set_global_env(values)

    def set_executors(self, count: int) -> int:
        """Executors of the built-in node; with 0, a Pipeline build starts but its `node`
        waits in the queue. The
        topology's `jenkins.executors` comes back on reset."""
        return self.client.set_executors(count)

    def reapply(self) -> dict[str, Any]:
        """Configuration as Code, Mockyard's settings and the Job DSL seeds again (what a
        reset does after wiping jobs); returns what the settings script reported."""
        return self.client.reapply()

    # -- agents (topology jenkins.agents) ----------------------------------------------------
    def agents(self) -> list[JenkinsAgent]:
        """Every `jenkins.agents` entry of the topology."""
        if self._agents is None:
            return []
        return [JenkinsAgent(self._agents, a.name) for a in self._agents.plan.agents]

    def agent(self, name: str) -> JenkinsAgent:
        """An agent by its topology name (all its nodes) or by a node name (that node)."""
        for a in self._agents.agents() if self._agents is not None else []:
            if a.name == name:
                return JenkinsAgent(self._agents, a.name)
            if name in a.nodes:
                return JenkinsAgent(self._agents, a.name, node=name)
        names = [a.name for a in self._agents.plan.agents] if self._agents else []
        raise KeyError(f"no Jenkins agent {name!r} (topology jenkins.agents: "
                       f"{', '.join(names) or 'none'})")

    # -- users (topology jenkins.security) ---------------------------------------------------
    def user(self, name: str) -> dict[str, str]:
        """A `jenkins.security` user's ``password`` and API ``token``."""
        if name not in self.users:
            raise KeyError(f"no Jenkins user {name!r} (topology jenkins.security.users: "
                           f"{', '.join(self.users) or 'none'})")
        return dict(self.users[name])

    def as_user(self, name: str, *, token: bool = True) -> JenkinsClient:
        """A client authenticated as that user (API token, or password with ``token=False``:
        a password session needs a crumb, a token does not)."""
        key = f"{name}:{'token' if token else 'password'}"
        if key not in self._user_clients:
            u = self.user(name)
            self._user_clients[key] = JenkinsClient(
                self.client.base_url, timeout=60.0,
                auth=(name, u["token"] if token else u["password"]))
        return self._user_clients[key]

    def anonymous(self) -> JenkinsClient:
        """A client without credentials (what an unauthenticated caller gets)."""
        if "" not in self._user_clients:
            self._user_clients[""] = JenkinsClient(self.client.base_url, timeout=60.0)
        return self._user_clients[""]

    # -- lifecycle ---------------------------------------------------------------------------
    def observe(self) -> list[JenkinsBuild]:
        """Every build that started since this facade was created and that nothing waited
        for (an SCM or webhook trigger, the application under test, `client.trigger`): added
        to `builds` (failure artifacts) and reported to the state folder. Called at the end
        of every test and before failure artifacts are written."""
        found = []
        for j in self.client.jobs():
            if j.kind in ("folder", "multibranch") or not j.full_name:
                continue
            try:
                numbers = self.client.builds_since(j.full_name, self.since_ms)
            except Exception:  # a job deleted meanwhile, an item without builds
                continue
            for n in numbers:
                if any(b.job == j.full_name and b.number == n for b in self.builds):
                    continue
                build = self.build_for(j.full_name, n)
                self._report_build(build)
                found.append(build)
        return found

    def cleanup(self) -> None:
        """Remove what this facade created (end of test)."""
        try:
            self.observe()
        except Exception as exc:  # observing is best effort
            warnings.warn(f"mockyard: could not list Jenkins builds: {exc}", stacklevel=2)
        for name in reversed(self.created_jobs):
            try:
                self.client.delete_job(name)
            except JenkinsNotFound:
                pass
        if self.created_libraries:
            self.client.run_script(_remove_libraries(self.created_libraries))
        if self.created_credentials:
            self.client.remove_credentials(list(self.created_credentials))
        if self.created_env:
            self.client.set_global_env({k: None for k in self.created_env})
        self.forget()

    def forget(self) -> None:
        self.created_jobs.clear()
        self.created_libraries.clear()
        self.created_credentials.clear()
        self.created_env.clear()
        self._configs.clear()
        for c in self._user_clients.values():
            c.close()
        self._user_clients.clear()

    def write_artifacts(self, dest: Path) -> list[Path]:
        """Console text of every build this test started or observed (and of every build
        that started during the test, `observe`), under ``dest/jenkins``."""
        try:
            self.observe()
        except Exception:  # artifacts are best effort
            pass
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


# -- agents (topology jenkins.agents; docs/jenkins.md, "Agents") --------------------------------
class AgentChange:
    """What a lever changed. ``restore()`` undoes it; so does leaving a ``with`` block, the
    next ``yard.reset()`` and the end of the session."""

    def __init__(self, what: str, undo: Any) -> None:
        self.what = what
        self._undo = undo
        self.restored = False

    def restore(self) -> None:
        if not self.restored:
            self.restored = True
            self._undo()

    def __enter__(self) -> AgentChange:
        return self

    def __exit__(self, *exc: object) -> None:
        self.restore()

    def __repr__(self) -> str:
        return f"AgentChange({self.what!r}{', restored' if self.restored else ''})"


class AgentControl:
    """The session's agents: the plan, the hub's kubectl, and what levers changed (restored
    by `restore`: on reset and at the end of the session)."""

    def __init__(self, client: JenkinsClient, plan: Any, kubectl: Any) -> None:
        self.client = client
        self.plan = plan
        self.kubectl = kubectl
        self.replicas: dict[str, int] = {}
        """Agent name -> replicas set by `scale` (the topology's otherwise)."""
        self.dirty = False

    def agents(self) -> list[Any]:
        """The AgentPlans as scaled now."""
        return [a.scaled(self.replicas[a.name]) if a.name in self.replicas else a
                for a in self.plan.agents]

    def need_kubectl(self, lever: str) -> Any:
        if self.kubectl is None:
            raise BackendError(f"agent.{lever}() needs the hub's kubectl (the in-process cluster "
                               "backend)")
        return self.kubectl

    def restore(self, *, wait: bool = True) -> bool:
        """Back to the topology's agents (nodes online, every pod running); False if nothing
        had changed."""
        from mockyard.cluster.components import jenkins as comp

        if not self.dirty:
            return False
        self.replicas.clear()
        if self.kubectl is None:  # only Jenkins-side levers were used
            self.client.run_script(_offline_script(
                [n for a in self.plan.agents for n in a.nodes], False))
        else:
            comp.sync_agents(self.kubectl, self.plan)
            if wait:
                comp.wait_agents(self.kubectl, self.plan)
        self.dirty = False
        return True


class JenkinsAgent:
    """One `jenkins.agents` entry (all its nodes, or the one ``node``): ``nodes``,
    ``labels``, ``states()``, and the levers ``offline``, ``online``, ``disconnect``,
    ``kill``, ``scale``, ``wait_online``, ``wait_offline``."""

    def __init__(self, control: AgentControl, name: str, node: str | None = None) -> None:
        self._control = control
        self.name = name
        self.node = node

    @property
    def plan(self) -> Any:
        return next(a for a in self._control.agents() if a.name == self.name)

    @property
    def nodes(self) -> list[str]:
        """Jenkins node names (as scaled now)."""
        return [self.node] if self.node else list(self.plan.nodes)

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(self.plan.labels)

    @property
    def image(self) -> str:
        return str(self.plan.image)

    def _nodes(self, node: str | None) -> list[str]:
        if node is not None and node not in self.plan.nodes:
            raise KeyError(f"agent {self.name!r} has no node {node!r} (nodes: "
                           f"{', '.join(self.plan.nodes) or 'none'})")
        return [node] if node else self.nodes

    def states(self) -> dict[str, Any]:
        """Node name -> `NodeState` (online, temporarily_offline, offline_reason, idle...)."""
        from mockyard.jenkins.agents import COMPUTER_TREE, node_states

        raw = self._control.client.get_json("/computer/api/json", "nodes", tree=COMPUTER_TREE)
        states = node_states(raw)
        return {n: states[n] for n in self.nodes if n in states}

    @property
    def is_online(self) -> bool:
        """Every node connected and not marked offline."""
        states = self.states()
        return bool(self.nodes) and all(n in states and states[n].online for n in self.nodes)

    def offline(self, reason: str = "marked offline by a Mockyard test", *,
                node: str | None = None) -> AgentChange:
        """Jenkins-side "Mark temporarily offline": the agent stays connected, running builds
        go on, new work for its labels waits in the queue."""
        nodes = self._nodes(node)
        self._control.dirty = True
        self._control.client.run_script(_offline_script(nodes, True, reason))
        return AgentChange(f"{', '.join(nodes)} offline", lambda: self.online(node=node))

    def online(self, *, node: str | None = None) -> None:
        self._control.client.run_script(_offline_script(self._nodes(node), False))

    def disconnect(self, reason: str = "disconnected by a Mockyard test", *,
                   node: str | None = None) -> None:
        """The controller closes the channel; the agent process lives on and reconnects."""
        from mockyard.jenkins.agents import disconnect_script

        self._control.client.run_script(disconnect_script(self._nodes(node), reason))

    def kill(self, *, node: str | None = None, hold: bool = False) -> AgentChange:
        """Delete the pod (its processes die at once, the workspace is gone): "the agent
        died". Its Deployment starts a new pod that reconnects under the same node name,
        unless ``hold`` (the node then stays offline until restored)."""
        from mockyard.jenkins.agents import NODE_LABEL, deployment_name

        k = self._control.need_kubectl("kill")
        ns = self._control.plan.namespace
        nodes = self._nodes(node)
        self._control.dirty = True
        for n in nodes:
            if hold:
                k.run("scale", f"deployment/{deployment_name(n)}", "--replicas=0", "-n", ns)
            k.run("delete", "pod", "-l", f"{NODE_LABEL}={n}", "-n", ns, "--grace-period=1",
                  "--wait=false")
        return AgentChange(f"{', '.join(nodes)} killed{' (held)' if hold else ''}",
                           lambda: self._unhold(nodes) if hold else None)

    def _unhold(self, nodes: list[str]) -> None:
        from mockyard.cluster.components import jenkins as comp
        from mockyard.jenkins.agents import deployment_name

        k = self._control.need_kubectl("kill")
        for n in nodes:
            k.run("scale", f"deployment/{deployment_name(n)}", "--replicas=1", "-n",
                  self._control.plan.namespace)
        comp.wait_agents(k, self._control.plan, nodes)

    def scale(self, replicas: int) -> AgentChange:
        """This many nodes (and pods) for the agent; 0: no node carries its labels any more
        (unless another agent does). Waits until the remaining ones are online."""
        from mockyard.cluster.components import jenkins as comp

        if replicas < 0:
            raise ValueError("replicas must be >= 0")
        k = self._control.need_kubectl("scale")
        before = self._control.replicas.get(self.name)
        self._control.replicas[self.name] = replicas
        self._control.dirty = True
        comp.sync_agents(k, self._control.plan, self._control.agents(), restore=False)
        comp.wait_agents(k, self._control.plan, self.plan.nodes)

        def undo() -> None:
            if before is None:
                self._control.replicas.pop(self.name, None)
            else:
                self._control.replicas[self.name] = before
            comp.sync_agents(k, self._control.plan, self._control.agents(), restore=False)
            comp.wait_agents(k, self._control.plan, self.plan.nodes)

        return AgentChange(f"{self.name} scaled to {replicas}", undo)

    @timing.timed_wait
    def wait_online(self, *, node: str | None = None, timeout: float = 180.0) -> None:
        """Until the node(s) are connected and not marked offline."""
        nodes = self._nodes(node)

        def ok() -> bool:
            s = self.states()
            return all(n in s and s[n].online for n in nodes)

        wait_until(ok, description=f"Jenkins agent node(s) {', '.join(nodes)} online",
                   timeout=timeout, interval=0.5)

    @timing.timed_wait
    def wait_offline(self, *, node: str | None = None, timeout: float = 120.0) -> None:
        """Until Jenkins sees the node(s) offline (after `kill`, `disconnect`)."""
        nodes = self._nodes(node)

        def gone() -> bool:
            s = self.states()
            return all(n not in s or not s[n].online for n in nodes)

        wait_until(gone, description=f"Jenkins agent node(s) {', '.join(nodes)} offline",
                   timeout=timeout, interval=0.25)

    def __repr__(self) -> str:
        return f"JenkinsAgent({self.name!r}, nodes={self.nodes})"


def _offline_script(nodes: list[str], offline: bool, reason: str = "") -> str:
    from mockyard.jenkins.agents import offline_script

    return offline_script(nodes, offline, reason)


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
        auth = (session.endpoints.info.get("jenkins") or {}).get("auth") or {}
        client = JenkinsClient(url, timeout=60.0, auth=(auth["user"], auth["token"])
                               if auth.get("token") else None)
        setattr(session, _CLIENT_ATTR, client)
    return client


def session_agents(session: YardSession) -> AgentControl:
    """The session's agent levers (one per session; restored on reset and at its end)."""
    control = getattr(session, _AGENTS_ATTR, None)
    if control is None:
        env = getattr(session.endpoints, "environment", None)
        plan = env.jenkins_plan(image=False) if env is not None else None
        if plan is None:
            from mockyard.jenkins.manifests import JenkinsPlan

            plan = JenkinsPlan(image="")
        control = AgentControl(session_client(session), plan,
                               env.hub.kubectl if env is not None else None)
        setattr(session, _AGENTS_ATTR, control)
    return control


def close_session(session: YardSession) -> None:
    control = getattr(session, _AGENTS_ATTR, None)
    if control is not None:
        try:
            control.restore(wait=False)
        except Exception as exc:  # the environment may be going away
            warnings.warn(f"mockyard: could not restore the Jenkins agents: {exc}",
                          stacklevel=2)
        setattr(session, _AGENTS_ATTR, None)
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
    info = session.endpoints.info.get("jenkins") or {}
    return Jenkins(session_client(session), admin=session.admin,
                   ghes_url=variables.get("ghes.url"), users=info.get("users"),
                   agents=session_agents(session))


def has_jenkins(session: YardSession) -> bool:
    return "jenkins" in session.endpoints.components


def reset(yard: Yard) -> dict[str, Any] | None:
    """Back to baseline (no jobs, libraries, credentials, global env vars), then the
    project's configuration again (Configuration as Code, Mockyard's settings such as the
    executors, the Job DSL seeds: declared jobs come back, with no builds), before
    control's reset."""
    if not has_jenkins(yard.session):
        return None
    client = session_client(yard.session)
    result = client.baseline()
    result["reapplied"] = client.reapply()
    # Agents: the settings script brought every node back online and dropped scaled-up ones;
    # pods a test killed, held or scaled come back here. A project CasC with `nodes:` made
    # Jenkins re-create Mockyard's nodes: wait until their agents have reconnected.
    control = getattr(yard.session, _AGENTS_ATTR, None)
    recreated = ((result["reapplied"] or {}).get("agents") or {}).get("created") or []
    if control is None and recreated:
        control = session_agents(yard.session)
    if control is not None and control.restore():
        result["agents_restored"] = True
    elif recreated and control is not None and control.kubectl is not None:
        from mockyard.cluster.components import jenkins as comp

        comp.wait_agents(control.kubectl, control.plan, recreated)
        result["agents_reconnected"] = list(recreated)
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
