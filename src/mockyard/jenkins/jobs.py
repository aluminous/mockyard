"""Job configuration XML: builders for the job kinds Mockyard creates, and a reader.

Mockyard creates one kind of job: a **Pipeline job per branch** whose definition is "Pipeline
script from SCM" (`CpsScmFlowDefinition`) with the Git SCM pointing at one repository URL and
one branch, a configurable script path, and optional string parameters. Cloning is anonymous
unless a credentials id is given (see `scripts.create_username_password`).

`parse_job_config` reads any job's `config.xml` back into a `JobConfig` (kind, repository URLs,
branches, script path, parameters), including jobs created by hand or by other tools.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

PIPELINE_JOB = "org.jenkinsci.plugins.workflow.job.WorkflowJob"
CPS_SCM = "org.jenkinsci.plugins.workflow.cps.CpsScmFlowDefinition"
CPS_INLINE = "org.jenkinsci.plugins.workflow.cps.CpsFlowDefinition"
GIT_SCM = "hudson.plugins.git.GitSCM"
STRING_PARAM = "hudson.model.StringParameterDefinition"

KINDS = {
    "flow-definition": "pipeline",
    "project": "freestyle",
    "org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject": "multibranch",
    "com.cloudbees.hudson.plugins.folder.Folder": "folder",
}


PARAM_CLASSES = {
    "string": STRING_PARAM,
    "boolean": "hudson.model.BooleanParameterDefinition",
    "choice": "hudson.model.ChoiceParameterDefinition",
    "password": "hudson.model.PasswordParameterDefinition",
    "text": "hudson.model.TextParameterDefinition",
}
PARAM_KINDS = {v: k for k, v in PARAM_CLASSES.items()}


@dataclass(frozen=True)
class Param:
    """A typed job parameter. In `parameters=` a plain value picks the type: `str` a string
    parameter, `bool` a boolean one, a list or tuple a choice (the first is the default);
    `Param.password(...)` and `Param.text(...)` for the others."""

    kind: str
    default: str | bool = ""
    choices: tuple[str, ...] = ()
    description: str = ""

    @classmethod
    def string(cls, default: str = "", description: str = "") -> Param:
        return cls("string", default, description=description)

    @classmethod
    def boolean(cls, default: bool = False, description: str = "") -> Param:
        return cls("boolean", bool(default), description=description)

    @classmethod
    def choice(cls, choices: Sequence[str], description: str = "") -> Param:
        if not choices:
            raise ValueError("a choice parameter needs at least one choice")
        return cls("choice", str(choices[0]), tuple(str(c) for c in choices), description)

    @classmethod
    def password(cls, default: str = "", description: str = "") -> Param:
        return cls("password", default, description=description)

    @classmethod
    def text(cls, default: str = "", description: str = "") -> Param:
        return cls("text", default, description=description)

    @classmethod
    def of(cls, value: object) -> Param:
        if isinstance(value, Param):
            return value
        if isinstance(value, bool):
            return cls.boolean(value)
        if isinstance(value, (list, tuple)):
            return cls.choice([str(v) for v in value])
        if isinstance(value, str):
            return cls.string(value)
        raise TypeError(f"parameter default {value!r}: use a str, bool, list of choices or a "
                        "Param")


@dataclass(frozen=True)
class BranchJob:
    """A Pipeline job building one branch of one Git repository from its Jenkinsfile."""

    repository_url: str
    branch: str
    script_path: str = "Jenkinsfile"
    credentials_id: str | None = None
    parameters: Mapping[str, object] = field(default_factory=dict)
    """Parameters: name -> default (`str`: string, `bool`: boolean, list: choice, or a
    `Param`); the job must declare them to take them on its first build."""
    description: str = "Created by Mockyard"
    lightweight: bool = True
    """Fetch only the Jenkinsfile first (the Jenkinsfile's `checkout scm` does the full clone)."""

    def to_xml(self) -> str:
        return branch_job_xml(self)


def branch_spec(branch: str) -> str:
    """The Git plugin's branch specifier for one branch (`*/main`)."""
    return f"*/{branch}"


def branch_from_spec(spec: str) -> str:
    """`*/main`, `origin/main`, `refs/heads/main` -> `main` (anything else unchanged)."""
    for prefix in ("refs/heads/", "*/", "origin/", "refs/remotes/origin/"):
        if spec.startswith(prefix):
            return spec[len(prefix) :]
    return spec


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def _parameters(parent: ET.Element, parameters: Mapping[str, object]) -> None:
    if not parameters:
        return
    prop = _sub(parent, "hudson.model.ParametersDefinitionProperty")
    defs = _sub(prop, "parameterDefinitions")
    for name, value in parameters.items():
        param = Param.of(value)
        p = _sub(defs, PARAM_CLASSES[param.kind])
        _sub(p, "name", name)
        if param.description:
            _sub(p, "description", param.description)
        if param.kind == "boolean":
            _sub(p, "defaultValue", "true" if param.default else "false")
        elif param.kind == "choice":
            choices = _sub(p, "choices", **{"class": "java.util.Arrays$ArrayList"})
            arr = _sub(choices, "a", **{"class": "string-array"})
            for c in param.choices:
                _sub(arr, "string", c)
        else:
            _sub(p, "defaultValue", str(param.default))
            if param.kind in ("string", "text"):
                _sub(p, "trim", "false")


def git_scm(parent: ET.Element, url: str, branches: Sequence[str], credentials_id: str | None
            ) -> ET.Element:
    scm = _sub(parent, "scm", **{"class": GIT_SCM, "plugin": "git"})
    _sub(scm, "configVersion", "2")
    remotes = _sub(scm, "userRemoteConfigs")
    remote = _sub(remotes, "hudson.plugins.git.UserRemoteConfig")
    _sub(remote, "url", url)
    if credentials_id:
        _sub(remote, "credentialsId", credentials_id)
    specs = _sub(scm, "branches")
    for b in branches:
        spec = _sub(specs, "hudson.plugins.git.BranchSpec")
        _sub(spec, "name", branch_spec(b))
    _sub(scm, "doGenerateSubmoduleConfigurations", "false")
    _sub(scm, "submoduleCfg", **{"class": "empty-list"})
    _sub(scm, "extensions")
    return scm


def branch_job_xml(job: BranchJob) -> str:
    root = ET.Element("flow-definition", {"plugin": "workflow-job"})
    _sub(root, "actions")
    _sub(root, "description", job.description)
    _sub(root, "keepDependencies", "false")
    props = _sub(root, "properties")
    _parameters(props, job.parameters)
    definition = _sub(root, "definition", **{"class": CPS_SCM, "plugin": "workflow-cps"})
    git_scm(definition, job.repository_url, [job.branch], job.credentials_id)
    _sub(definition, "scriptPath", job.script_path)
    _sub(definition, "lightweight", "true" if job.lightweight else "false")
    _sub(root, "triggers")
    _sub(root, "disabled", "false")
    ET.indent(root)
    return "<?xml version='1.1' encoding='UTF-8'?>\n" + ET.tostring(root, encoding="unicode") + "\n"


def inline_pipeline_xml(script: str, *, parameters: Mapping[str, str] | None = None,
                        sandbox: bool = True, description: str = "Created by Mockyard") -> str:
    """A Pipeline job with an inline script (useful for quick checks; not per-branch)."""
    root = ET.Element("flow-definition", {"plugin": "workflow-job"})
    _sub(root, "description", description)
    props = _sub(root, "properties")
    _parameters(props, parameters or {})
    definition = _sub(root, "definition", **{"class": CPS_INLINE, "plugin": "workflow-cps"})
    _sub(definition, "script", script)
    _sub(definition, "sandbox", "true" if sandbox else "false")
    _sub(root, "disabled", "false")
    ET.indent(root)
    return "<?xml version='1.1' encoding='UTF-8'?>\n" + ET.tostring(root, encoding="unicode") + "\n"


# -- reading ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class JobConfig:
    """What a job's `config.xml` says, for assertions."""

    kind: str
    """`pipeline`, `freestyle`, `multibranch`, `folder` or the root element name."""
    definition: str | None = None
    """Pipeline definition class (`...CpsScmFlowDefinition` for script from SCM)."""
    repository_urls: tuple[str, ...] = ()
    branches: tuple[str, ...] = ()
    """Branch names (the specifier with `*/`, `origin/`, `refs/heads/` removed)."""
    branch_specs: tuple[str, ...] = ()
    script_path: str | None = None
    credentials_ids: tuple[str, ...] = ()
    parameters: dict[str, str] = field(default_factory=dict)
    """Parameter -> default (a choice parameter: its first choice)."""
    parameter_types: dict[str, str] = field(default_factory=dict)
    """Parameter -> `string`, `boolean`, `choice`, `password`, `text` (else the class)."""
    lightweight: bool | None = None
    description: str = ""
    disabled: bool = False

    @property
    def repository_url(self) -> str | None:
        return self.repository_urls[0] if self.repository_urls else None

    @property
    def branch(self) -> str | None:
        return self.branches[0] if self.branches else None

    @property
    def from_scm(self) -> bool:
        return self.definition == CPS_SCM

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "definition": self.definition,
            "repository_urls": list(self.repository_urls),
            "branches": list(self.branches),
            "script_path": self.script_path,
            "credentials_ids": list(self.credentials_ids),
            "parameters": dict(self.parameters),
            "parameter_types": dict(self.parameter_types),
            "lightweight": self.lightweight,
            "disabled": self.disabled,
        }


class JobConfigError(ValueError):
    """`config.xml` is not XML."""


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def parse_job_config(xml: str) -> JobConfig:
    try:
        root = ET.fromstring(xml.encode() if isinstance(xml, str) else xml)
    except ET.ParseError as e:
        raise JobConfigError(f"job config is not valid XML: {e}") from None
    kind = KINDS.get(root.tag, root.tag)
    params: dict[str, str] = {}
    types: dict[str, str] = {}
    for p in root.iter("parameterDefinitions"):
        for d in p:
            if d.find("name") is None:
                continue
            name = _text(d.find("name"))
            choices = [_text(c) for c in d.iter("string")] if d.find("choices") is not None \
                else []
            params[name] = choices[0] if choices else _text(d.find("defaultValue"))
            types[name] = PARAM_KINDS.get(d.tag, d.tag)
    definition = root.find("definition")
    def_class = definition.get("class") if definition is not None else None
    # Git SCMs: the pipeline definition's, a freestyle job's, a multibranch's sources.
    scms = [s for s in root.iter("scm") if s.get("class") == GIT_SCM]
    urls: list[str] = []
    specs: list[str] = []
    creds: list[str] = []
    for scm in scms:
        for remote in scm.iterfind("./userRemoteConfigs/hudson.plugins.git.UserRemoteConfig"):
            urls.append(_text(remote.find("url")))
            if c := _text(remote.find("credentialsId")):
                creds.append(c)
        specs += [_text(b.find("name")) for b in scm.iterfind("./branches/*")]
    for source in root.iter("source"):  # multibranch GitSCMSource
        if (remote_url := _text(source.find("remote"))):
            urls.append(remote_url)
            if c := _text(source.find("credentialsId")):
                creds.append(c)
    script_path = None
    lightweight = None
    if definition is not None:
        script_path = _text(definition.find("scriptPath")) or None
        lw = definition.find("lightweight")
        lightweight = None if lw is None else _text(lw) == "true"
    if script_path is None and (sp := root.find("./factory/scriptPath")) is not None:
        script_path = _text(sp) or None
    return JobConfig(
        kind=kind,
        definition=def_class,
        repository_urls=tuple(urls),
        branches=tuple(branch_from_spec(s) for s in specs),
        branch_specs=tuple(specs),
        script_path=script_path,
        credentials_ids=tuple(dict.fromkeys(creds)),
        parameters=params,
        parameter_types=types,
        lightweight=lightweight,
        description=_text(root.find("description")),
        disabled=_text(root.find("disabled")) == "true",
    )
