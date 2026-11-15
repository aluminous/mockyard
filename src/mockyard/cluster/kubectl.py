"""A thin `kubectl` wrapper bound to one kubeconfig file."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mockyard.core.runner import CommandResult, CommandRunner

Manifest = Mapping[str, Any]


class Kubectl:
    def __init__(
        self,
        runner: CommandRunner,
        kubeconfig: Path,
        *,
        context: str | None = None,
        binary: str = "kubectl",
    ) -> None:
        self.runner = runner
        self.kubeconfig = kubeconfig
        self.context = context
        self.binary = binary

    def base_args(self) -> list[str]:
        args = [self.binary, "--kubeconfig", str(self.kubeconfig)]
        if self.context:
            args += ["--context", self.context]
        return args

    def run(
        self,
        *args: str,
        input: str | None = None,
        timeout: float = 120.0,
        check: bool = True,
    ) -> CommandResult:
        return self.runner.run(
            [*self.base_args(), *args], input=input, timeout=timeout, check=check
        )

    def apply(
        self,
        objects: Manifest | Sequence[Manifest],
        *,
        server_side: bool = False,
        namespace: str | None = None,
        timeout: float = 180.0,
    ) -> CommandResult:
        items = [objects] if isinstance(objects, Mapping) else list(objects)
        doc = json.dumps({"apiVersion": "v1", "kind": "List", "items": items})
        args = ["apply", "-f", "-"] + (["-n", namespace] if namespace else [])
        if server_side:
            args += ["--server-side", "--force-conflicts", "--field-manager", "mockyard"]
        return self.run(*args, input=doc, timeout=timeout)

    def get_json(
        self, *args: str, namespace: str | None = None, timeout: float = 60.0
    ) -> dict[str, Any]:
        ns = ["-n", namespace] if namespace else []
        return self.run("get", *args, *ns, "-o", "json", timeout=timeout).json()

    def get_optional(
        self, kind: str, name: str, *, namespace: str | None = None, timeout: float = 60.0
    ) -> dict[str, Any] | None:
        """The object as JSON, or None if it does not exist."""
        ns = ["-n", namespace] if namespace else []
        res = self.run("get", kind, name, *ns, "-o", "json", "--ignore-not-found", timeout=timeout)
        return res.json() if res.stdout.strip() else None

    def wait(
        self,
        resource: str,
        *,
        condition: str,
        namespace: str | None = None,
        timeout: float = 180.0,
    ) -> CommandResult:
        ns = ["-n", namespace] if namespace else []
        return self.run(
            "wait",
            resource,
            *ns,
            f"--for={condition}",
            f"--timeout={int(timeout)}s",
            timeout=timeout + 15,
        )

    def rollout_status(
        self, resource: str, *, namespace: str, timeout: float = 180.0
    ) -> CommandResult:
        return self.run(
            "rollout",
            "status",
            resource,
            "-n",
            namespace,
            f"--timeout={int(timeout)}s",
            timeout=timeout + 15,
        )

    def exec(
        self,
        pod: str,
        command: Sequence[str],
        *,
        namespace: str,
        container: str | None = None,
        timeout: float = 60.0,
        check: bool = True,
    ) -> CommandResult:
        c = ["-c", container] if container else []
        return self.run(
            "exec", pod, "-n", namespace, *c, "--", *command, timeout=timeout, check=check
        )

    def delete(
        self, kind: str, name: str, *, namespace: str | None = None, timeout: float = 120.0
    ) -> CommandResult:
        ns = ["-n", namespace] if namespace else []
        return self.run(
            "delete", kind, name, *ns, "--ignore-not-found", "--wait=false", timeout=timeout
        )


def namespace_manifest(name: str) -> dict[str, Any]:
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}
