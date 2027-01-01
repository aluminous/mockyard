"""The escape hatch: custom stage types and per-pipeline stage overrides in Python.

Put files under ``config/spinnaker/plugins/*.py``::

    from mockyard_emulators.spinnaker.plugins import override, stage

    @stage("runJobManifest")                 # a stage type the emulator does not have
    async def run_job(ctx):
        await ctx.sleep(1)                    # emulated (scaled) seconds; cancel-aware
        return {"outputs": {"jobStatus": "SUCCEEDED"}}

    @override(pipeline="deploy-app", stage="Deploy to account B")   # replace one stage
    def skip_b(ctx):
        return {"context": {"note": "deployed elsewhere"}}

A function gets a :class:`PluginContext` and returns ``None`` (success) or a mapping with
``context`` / ``outputs`` (merged into the stage), ``status`` (``SUCCEEDED`` or
``TERMINAL``) and ``error`` (a message; implies ``TERMINAL``). Raising fails the stage with
the exception text. The stage has one task named after the stage type
(``implementingClass: mockyard.plugin.<function>``). Plugins are trusted code from the
consumer repository; they run in the Spinnaker emulator's process.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mockyard_emulators.spinnaker.model import Task
from mockyard_emulators.spinnaker.stages import (
    StageRegistry,
    StageRun,
    StageType,
    TaskDef,
    TaskResult,
)

PluginFn = Callable[["PluginContext"], Any]


@dataclass
class _Pending:
    kind: str
    fn: PluginFn
    type: str | None = None
    application: str = "*"
    pipeline: str = "*"
    stage: str = "*"


_PENDING: list[_Pending] = []


def stage(type_: str) -> Callable[[PluginFn], PluginFn]:
    """Register ``fn`` as the implementation of stage type ``type_``."""
    def deco(fn: PluginFn) -> PluginFn:
        _PENDING.append(_Pending("stage", fn, type=type_))
        return fn
    return deco


def override(*, stage: str, pipeline: str = "*", application: str = "*"
             ) -> Callable[[PluginFn], PluginFn]:
    """Run ``fn`` instead of the stage named ``stage`` of ``pipeline`` (``*``: any)."""
    def deco(fn: PluginFn) -> PluginFn:
        _PENDING.append(_Pending("override", fn, application=application, pipeline=pipeline,
                                 stage=stage))
        return fn
    return deco


class PluginContext:
    def __init__(self, run: StageRun) -> None:
        self._run = run
        self.context: dict[str, Any] = dict(run.context)
        self.stage_name = run.stage.name
        self.stage_type = run.stage.type
        self.execution: dict[str, Any] = run.execution.to_json()
        self.parameters: dict[str, Any] = dict(run.execution.trigger.get("parameters") or {})

    async def sleep(self, seconds: float) -> None:
        await self._run.sleep(seconds)

    def update(self, values: Mapping[str, Any]) -> None:
        """Merge into the stage context right away (visible to pollers)."""
        self._run.update(values)


class FunctionStage(StageType):
    def __init__(self, type_: str, fn: PluginFn) -> None:
        self.type = type_
        self.fn = fn
        self.task_defs = (TaskDef(type_, f"mockyard.plugin.{getattr(fn, '__name__', 'fn')}"),)
        self.supported_keys = None

    async def run_task(self, run: StageRun, task: Task) -> TaskResult:
        try:
            value = self.fn(PluginContext(run))
            if inspect.isawaitable(value):
                value = await value
        except Exception as exc:  # noqa: BLE001 - becomes the stage failure
            if type(exc).__name__ == "Canceled":
                raise
            return TaskResult.fail(exception={"details": {
                "error": "Plugin failure", "errors": [f"{type(exc).__name__}: {exc}"]}})
        if value is None:
            return TaskResult.ok()
        if not isinstance(value, Mapping):
            return TaskResult.fail(exception={"details": {
                "error": "Plugin failure",
                "errors": [f"plugin returned {type(value).__name__}, expected a mapping"]}})
        status = str(value.get("status") or ("TERMINAL" if value.get("error") else
                                              "SUCCEEDED")).upper()
        result = TaskResult(status if status in ("SUCCEEDED", "TERMINAL") else "TERMINAL",
                            dict(value.get("context") or {}), dict(value.get("outputs") or {}))
        if value.get("error"):
            result.exception = {"details": {"error": "Plugin failure",
                                            "errors": [str(value["error"])]}}
        return result


def load_plugins(directory: Path | None, registry: StageRegistry) -> list[dict[str, Any]]:
    """Import every ``*.py`` in ``directory`` and register what it declares."""
    loaded: list[dict[str, Any]] = []
    if directory is None or not directory.is_dir():
        return loaded
    for path in sorted(directory.glob("*.py")):
        if path.name.startswith("_"):
            continue
        _PENDING.clear()
        name = f"mockyard_spinnaker_plugin_{path.stem}"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load plugin {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        for item in list(_PENDING):
            if item.kind == "stage":
                assert item.type
                registry.register(FunctionStage(item.type, item.fn))
                loaded.append({"file": path.name, "stage": item.type})
            else:
                registry.override(item.application, item.pipeline, item.stage,
                                  FunctionStage(item.stage, item.fn))
                loaded.append({"file": path.name, "override": {
                    "application": item.application, "pipeline": item.pipeline,
                    "stage": item.stage}})
        _PENDING.clear()
    return loaded
