"""Project reset hooks: Python the project provides, run by every ``yard.reset()``.

Mockyard resets what it runs (Jenkins, the emulators, the mocks). The application under test
keeps state of its own (a database, caches, configuration it read at start) that only the
project knows how to put back, so the project names a function and Mockyard calls it with the
``yard`` object on every reset (docs/testing.md, "Reset hook"):

* topology ``reset_hook: tests/reset_app.py:reset_app`` (cluster backend), loaded here;
* ``def pytest_mockyard_reset(yard)`` in a ``conftest.py`` (any backend);
* ``YardSession.add_reset_hook(fn)`` without pytest.

A hook runs in a worker thread so that one that hangs fails the reset after its timeout
instead of hanging the session; an exception fails the reset with the hook's traceback.
"""

from __future__ import annotations

import contextvars
import hashlib
import importlib.util
import inspect
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any

DEFAULT_TIMEOUT = 60.0
"""Seconds a hook may take (topology ``reset_hook.timeout``)."""


def _failed(message: str) -> Exception:
    from mockyard.testing.yard import ResetFailed

    return ResetFailed(message)


def _own_frames_dropped(tb: TracebackType | None) -> TracebackType | None:
    """The traceback from the first frame outside this module (the hook's own code)."""
    rest = tb
    while rest is not None and rest.tb_frame.f_code.co_filename == __file__:
        rest = rest.tb_next
    return rest or tb


def _format(exc: BaseException) -> str:
    return "".join(traceback.format_exception(
        type(exc), exc, _own_frames_dropped(exc.__traceback__))).rstrip()


def load_function(path: Path, function: str) -> Callable[[Any], Any]:
    """Import the file at ``path`` (by path: it need not be on ``sys.path``) and return its
    ``function``; ``ResetFailed`` names the file and the function when that fails."""
    where = f"reset hook {path}:{function}"
    if not path.is_file():
        raise _failed(f"{where}: file not found (topology `reset_hook`)")
    name = "mockyard_reset_hook_" + hashlib.sha1(str(path).encode()).hexdigest()[:10]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise _failed(f"{where}: not a Python file (the name must end in .py)")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException as exc:  # noqa: BLE001 - SystemExit, pytest's outcomes: all reported
        sys.modules.pop(name, None)
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise _failed(f"{where}: importing {path.name} failed:\n{_format(exc)}") from exc
    fn = getattr(module, function, None)
    if not callable(fn):
        have = sorted(k for k, v in vars(module).items()
                      if inspect.isfunction(v) and v.__module__ == name and not k.startswith("_"))
        raise _failed(f"{where}: {path.name} has no function {function!r} (it defines: "
                      f"{', '.join(have) or 'no functions'}); set topology `reset_hook` to "
                      f"`{path.name}:<function>`")
    if inspect.iscoroutinefunction(fn):
        raise _failed(f"{where}: {function} is `async def`; a reset hook is a plain function "
                      f"`def {function}(yard)` (call `asyncio.run` inside it)")
    return fn  # type: ignore[no-any-return]


class ResetHook:
    """One hook: ``run(yard)`` calls it with a time limit and turns its failure into
    ``ResetFailed``. ``label`` is how messages and ``yard.timings`` name it."""

    def __init__(self, fn: Callable[[Any], Any] | None = None, *, label: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT, path: Path | None = None,
                 function: str | None = None) -> None:
        self.fn = fn
        self.path = path
        self.function = function
        self.timeout = float(timeout)
        if label is None:
            label = (f"{path}:{function}" if path is not None
                     else getattr(fn, "__qualname__", None) or repr(fn))
        self.label = label
        self._running: threading.Thread | None = None

    @classmethod
    def from_file(cls, path: str | Path, function: str = "reset",
                  timeout: float = DEFAULT_TIMEOUT) -> ResetHook:
        """A hook in a file, imported when it first runs (topology ``reset_hook``)."""
        return cls(path=Path(path), function=function, timeout=timeout)

    def load(self) -> Callable[[Any], Any]:
        if self.fn is None:
            assert self.path is not None and self.function is not None
            self.fn = load_function(self.path, self.function)
        return self.fn

    def run(self, yard: Any) -> None:
        fn = self.load()
        old = self._running
        if old is not None and old.is_alive():
            raise _failed(f"reset hook {self.label} is still running from an earlier reset "
                          f"(it did not finish in {self.timeout:g}s); it is here:\n"
                          f"{_stack(old)}")
        failure: list[BaseException] = []
        context = contextvars.copy_context()  # timing spans of the hook nest under the reset's

        def call() -> None:
            try:
                context.run(fn, yard)
            except BaseException as exc:  # noqa: BLE001 - reported by the thread that waits
                failure.append(exc)

        thread = threading.Thread(target=call, name="mockyard-reset-hook", daemon=True)
        thread.start()
        thread.join(self.timeout)
        if thread.is_alive():
            self._running = thread
            raise _failed(
                f"reset hook {self.label} did not finish in {self.timeout:g}s (topology "
                "`reset_hook.timeout`); the reset failed and the hook is still running "
                f"here:\n{_stack(thread)}")
        self._running = None
        if failure:
            exc = failure[0]
            raise _failed(f"reset hook {self.label} failed: {type(exc).__name__}: {exc}\n"
                          f"{_format(exc)}") from exc


def _stack(thread: threading.Thread) -> str:
    """Where a running hook is: its thread's stack from the hook's own first frame."""
    frame = sys._current_frames().get(thread.ident or -1)
    if frame is None:
        return "  (it finished just now)"
    frames = traceback.extract_stack(frame)
    own = [i for i, f in enumerate(frames) if f.filename == __file__]
    return "".join(traceback.format_list(frames[own[-1] + 1:] if own else frames)).rstrip()


__all__ = ["DEFAULT_TIMEOUT", "ResetHook", "load_function"]
