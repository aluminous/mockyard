"""Make a cluster unreachable on purpose: pause and resume its node container.

A Kind cluster is one node container; pausing it (``podman pause`` / ``docker pause``) freezes
the API server and every pod on it, so clients see connection timeouts, as with a region that
dropped off the network. The container, its state and its IP stay as they were: ``resume``
continues where it stopped. ``mockyard cluster <key> pause|resume`` and
``yard.cluster(key).unreachable()`` (docs/testing.md) use this; ``status`` shows the
cluster as ``paused``, not as a broken environment.
"""

from __future__ import annotations

import time

from mockyard.cluster.engine import ContainerEngine
from mockyard.cluster.handle import ClusterHandle
from mockyard.core.errors import MockyardError

READY_TIMEOUT = 60.0


def state(engine: ContainerEngine, handle: ClusterHandle) -> str | None:
    """``running``, ``paused``, ``exited``, ... or None when the node container is missing."""
    found = engine.container_state(handle.node_name)
    return found[0] if found else None


def pause(engine: ContainerEngine, handle: ClusterHandle, *, allow_hub: bool = False) -> bool:
    """Pause the cluster's node; False when it already was paused."""
    if handle.is_hub and not allow_hub:
        raise MockyardError(
            f"{handle.key} is the hub: it runs the emulators, Jenkins and the test's "
            "port-forwards, so pausing it stops the whole environment",
            hint="pause a target cluster; for the hub use `mockyard cluster <key> pause "
            "--force` and expect every emulator to go quiet")
    now = state(engine, handle)
    if now is None:
        raise MockyardError(f"{handle.key}: node container {handle.node_name} does not exist",
                            hint="run `mockyard up`")
    if now == "paused":
        return False
    if now != "running":
        raise MockyardError(f"{handle.key}: node container {handle.node_name} is {now}, not "
                            "running", hint="`mockyard status`")
    engine.runner.run([engine.binary, "pause", handle.node_name], timeout=60)
    return True


def resume(engine: ContainerEngine, handle: ClusterHandle, *, wait: bool = True,
           timeout: float = READY_TIMEOUT) -> bool:
    """Unpause the cluster's node (False when it was not paused); with ``wait``, until its API
    server answers ``/readyz`` again."""
    if state(engine, handle) != "paused":
        return False
    engine.runner.run([engine.binary, "unpause", handle.node_name], timeout=60)
    if wait:
        deadline = time.monotonic() + timeout
        while True:
            ready = handle.kubectl.run("get", "--raw", "/readyz", timeout=10, check=False)
            if ready.ok and ready.stdout.strip() == "ok":
                break
            if time.monotonic() > deadline:
                raise MockyardError(f"{handle.key}: API server not ready {timeout:g}s after "
                                    "resume", hint="`mockyard status`")
            time.sleep(0.5)
    return True
