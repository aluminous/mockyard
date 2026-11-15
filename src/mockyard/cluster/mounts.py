"""Host folders mounted into the hub node.

Only the environment's `share/` folder (at /mockyard/share) and the optional consumer mocks folder
(read-only, at /mockyard/mocks) are mounted. The kubeconfig directory is never mounted.
Pods reach them through `hostPath` volumes; the pod side must poll for host-side changes,
because inotify does not fire for host writes on virtiofs (docs/poc-findings/mount.md).
"""

from __future__ import annotations

from pathlib import Path

from mockyard.cluster.kind import ExtraMount
from mockyard.cluster.registry import EnvLayout

SHARE_PATH = "/mockyard/share"
MOCKS_PATH = "/mockyard/mocks"


def prepare_share(layout: EnvLayout) -> None:
    layout.share_config.mkdir(parents=True, exist_ok=True)
    layout.share_state.mkdir(parents=True, exist_ok=True)


def hub_mounts(layout: EnvLayout, mocks: Path | None) -> list[ExtraMount]:
    mounts = [ExtraMount(layout.share.resolve(), SHARE_PATH)]
    if mocks is not None:
        mounts.append(ExtraMount(mocks.resolve(), MOCKS_PATH, read_only=True))
    return mounts
