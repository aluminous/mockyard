"""Console checks for builds that "worked" without doing anything.

A Jenkinsfile or library using a step or syntax whose plugin is missing can end in two ways:
an error such as `No such DSL method 'httpRequest'`, or, worse, `SUCCESS` with an empty log
(a declarative `pipeline { }` without Pipeline: Declarative resolves `pipeline` to an
unrelated symbol and runs nothing). `diagnose` recognises both and names the plugin that
most likely provides the missing step.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

STEP_PLUGINS: dict[str, str] = {
    "pipeline": "pipeline-model-definition",
    "agent": "pipeline-model-definition",
    "stages": "pipeline-model-definition",
    "httpRequest": "http_request",
    "readJSON": "pipeline-utility-steps",
    "writeJSON": "pipeline-utility-steps",
    "readYaml": "pipeline-utility-steps",
    "writeYaml": "pipeline-utility-steps",
    "readProperties": "pipeline-utility-steps",
    "findFiles": "pipeline-utility-steps",
    "zip": "pipeline-utility-steps",
    "junit": "junit",
    "timestamps": "timestamper",
    "ansiColor": "ansicolor",
    "cleanWs": "ws-cleanup",
    "input": "pipeline-input-step",
    "withCredentials": "credentials-binding",
    "nodejs": "nodejs",
    "docker": "docker-workflow",
    "withDockerRegistry": "docker-workflow",
    "build": "pipeline-build-step",
    "library": "pipeline-groovy-lib",
    "stage": "pipeline-stage-step",
    "node": "workflow-durable-task-step",
    "sh": "workflow-durable-task-step",
    "git": "git",
    "checkout": "workflow-scm-step",
    "emailext": "email-ext",
    "publishChecks": "checks-api",
    "kubernetes": "kubernetes",
    "podTemplate": "kubernetes",
    "githubNotify": "pipeline-githubnotify-step",
}

_PATTERNS = (
    re.compile(r"No such DSL method '(\w+)'"),
    re.compile(r'Invalid (?:option|agent|parameter|trigger) type "(\w+)"'),
    re.compile(r"No signature of method: WorkflowScript\.(\w+)\(\)"),
    re.compile(r'Unknown stage section "(\w+)"'),
    re.compile(r"Invalid step \"(\w+)\""),
)
_BOOKKEEPING = ("[Pipeline] Start of Pipeline", "[Pipeline] End of Pipeline")


@dataclass(frozen=True)
class ConsoleProblem:
    kind: str
    """`missing-step` or `no-steps`."""
    detail: str
    step: str | None = None
    plugin: str | None = None

    def message(self) -> str:
        hint = (f"; the step `{self.step}` is usually provided by the `{self.plugin}` plugin: add "
                "it to src/mockyard/fetch/data/jenkins-plugins.yaml and run `mockyard lock "
                "update` (docs/jenkins.md)") if self.plugin else ""
        return f"{self.detail}{hint}"


def ran_steps(console: str) -> int:
    """`[Pipeline] <step>` lines other than the start/end bookkeeping."""
    return sum(1 for line in console.splitlines()
               if line.startswith("[Pipeline] ") and line.strip() not in _BOOKKEEPING)


def diagnose(console: str, result: str | None) -> ConsoleProblem | None:
    for pat in _PATTERNS:
        m = pat.search(console)
        if m:
            step = m.group(1)
            line = next(ln for ln in console.splitlines() if m.group(0) in ln).strip()
            return ConsoleProblem("missing-step", f"the build used an unknown step or syntax: "
                                  f"{line[:300]}", step, STEP_PLUGINS.get(step))
    if result == "SUCCESS" and "[Pipeline]" in console and ran_steps(console) == 0:
        return ConsoleProblem(
            "no-steps", "the build finished SUCCESS without running a single step (empty "
            "pipeline log): a block whose plugin is missing is silently ignored",
            "pipeline", STEP_PLUGINS["pipeline"])
    return None


_ERROR_LINE = re.compile(r"^(ERROR: |\S+(Exception|Error)\b|WorkflowScript: \d+:|Caused: )")


def error_lines(console: str, limit: int = 8) -> list[str]:
    """The first error lines of a log with the lines that continue them (not stack frames):
    what a 40-line tail of a Java stack trace hides."""
    out: list[str] = []
    lines = console.splitlines()
    for i, line in enumerate(lines):
        if not _ERROR_LINE.match(line.strip()) or line.startswith(("\tat ", "    at ")):
            continue
        out.append(line.strip()[:400])
        for cont in lines[i + 1 : i + 4]:
            if not cont.strip() or cont.lstrip().startswith("at ") or _ERROR_LINE.match(
                    cont.strip()):
                break
            out.append("  " + cont.strip()[:400])
        if len(out) >= limit:
            break
    return out[:limit]


_QUOTES = "\u2018\u2019'\"`"
_NO_LABEL = re.compile(
    # "There are no nodes with the label ‘x’" (console, queue), or the queue item's reason
    # "‘Jenkins’ doesn’t have label ‘x’" when nodes exist but none carries the label.
    rf"(?:There are no nodes with the label|doesn\S?t have label) [{_QUOTES}]?([^{_QUOTES}\s]+)")


def waiting_for_label(text: str) -> str | None:
    """The label a build (or queue item) waits for that no node has, from Jenkins's
    "There are no nodes with the label ‘x’" or "‘Jenkins’ doesn’t have label ‘x’"
    messages; None if it does not say so."""
    found = _NO_LABEL.findall(text)
    return found[-1] if found else None


_OFFLINE = re.compile(
    # "All nodes of label ‘x’ are offline" (a label), "‘x’ is offline" (a node's own name).
    rf"(?:All nodes of label [{_QUOTES}]([^{_QUOTES}\s]+)[{_QUOTES}] are offline"
    rf"|^[{_QUOTES}]([^{_QUOTES}\s]+)[{_QUOTES}] is offline)", re.MULTILINE)


def waiting_for_offline(text: str) -> str | None:
    """The label (or node name) a build waits for whose nodes are all offline."""
    found = [a or b for a, b in _OFFLINE.findall(text)]
    return found[-1] if found else None


def label_hint(label: str, *, offline: bool = False) -> str:
    if offline:
        return (f"the build waits for label '{label}', and every node that has it is offline: "
                f"an agent killed with hold=True, scaled down or marked offline "
                f"(yard.jenkins.agent(...).online() / .restore()), or a node the project's "
                "Configuration as Code declares, which has no pod behind it (docs/jenkins.md, "
                "Agents)")
    return (f"the build waits for a node with label '{label}', and no node has it: declare an "
            f"agent with it (`jenkins: {{agents: [{{name: ..., labels: [{label}], image: ...}}]}}`)"
            f" or give the built-in node the label (`jenkins: {{labels: [{label}]}}`) in the "
            "topology (docs/jenkins.md)")


# -- disk space (Jenkins' own node monitors) -----------------------------------------------------
_GIB = 1024**3
_SPACE_MONITORS = {"hudson.node_monitors.DiskSpaceMonitor": "disk",
                   "hudson.node_monitors.TemporarySpaceMonitor": "temp"}


@dataclass(frozen=True)
class NodeDisk:
    """What Jenkins measured for one node (`/computer/api/json`, `monitorData`): the lowest of
    its Free Disk Space (the node's root: `JENKINS_HOME` on the built-in node) and Free Temp
    Space readings, with the thresholds in force. Jenkins (2.479.1,
    hudson.node_monitors.DiskSpaceMonitorDescriptor) takes the node offline when `free <=
    threshold` (default 1 GiB), only warns below `warning` (default 2 GiB), measures about
    hourly, and puts the node back online by itself at a later measurement."""

    node: str
    offline: bool
    """Jenkins took the node offline for lack of disk space."""
    path: str = ""
    free: int | None = None
    threshold: int = _GIB
    warning: int = 2 * _GIB
    reason: str = ""

    @property
    def low(self) -> bool:
        return self.free is not None and self.free < self.warning

    def describe(self) -> str:
        at = f"Jenkins takes a node offline at {_size(self.threshold)}"
        if self.free is None:
            return f"{self.node}: {self.reason or 'no reading'}"
        return f"{self.node}: {_size(self.free)} free on {self.path} ({at})"


def _size(n: int) -> str:
    return f"{n / _GIB:.1f} GiB" if n >= _GIB else f"{n // 1024**2} MiB"


def node_disks(computers: Mapping[str, Any] | None) -> list[NodeDisk]:
    out = []
    for raw in (computers or {}).get("computer") or []:
        name = str(raw.get("displayName") or "")
        name = "built-in" if name == "Built-In Node" else name
        cause = str((raw.get("offlineCause") or {}).get("_class") or "")
        reason = str(raw.get("offlineCauseReason") or "")
        offline = bool(raw.get("offline")) and (
            cause.endswith("DiskSpace") or reason.startswith("Disk space is below threshold"))
        readings = [m for key, m in (raw.get("monitorData") or {}).items()
                    if key in _SPACE_MONITORS and isinstance(m, Mapping)
                    and isinstance(m.get("size"), int)]
        if not readings:
            out.append(NodeDisk(name, offline, reason=reason))
            continue
        m = min(readings, key=lambda m: m["size"])
        thr, warn = m.get("threshold"), m.get("warningThreshold")
        thr = thr if isinstance(thr, int) and thr >= 0 else _GIB
        out.append(NodeDisk(name, offline, str(m.get("path") or "?"), m["size"], thr,
                            warn if isinstance(warn, int) and warn >= 0 else 2 * thr, reason))
    return out


def disk_offline_hint(disks: list[NodeDisk]) -> str | None:
    """For a build that waits for offline nodes: Jenkins took them offline for disk space."""
    off = [d for d in disks if d.offline]
    if not off:
        return None
    return ("Jenkins took them offline for lack of disk space ("
            + "; ".join(d.describe() for d in off) + "): free space on the hub node's disk "
            "(`mockyard status` shows it as `disk`); Jenkins measures about hourly and puts "
            "the node back online by itself")
