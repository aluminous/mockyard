"""Push detection: a ``post-receive`` hook that hands ``<old> <new> <ref>`` lines back.

Mechanism (local, no sockets): for every ``git-receive-pack`` request the CGI bridge creates a
private temp file name under ``<data>/tmp/`` and passes it to ``git http-backend`` as
``MOCKYARD_GHES_PUSH_FILE`` (with ``MOCKYARD_GHES_REQUEST_ID`` and ``MOCKYARD_GHES_PUSHER``).
The environment flows http-backend -> receive-pack -> hook. The hook, installed once for all
repositories through ``core.hooksPath`` in each bare repo's config, copies its stdin (exactly the
ref updates git applied) to that file. receive-pack runs post-receive synchronously before it
exits, so once the backend process has exited the bridge reads the file, removes it and
reports the updates. The bridge holds back the last chunk of the HTTP response until the
updates are processed, so ``git push`` returns only after the journal and domain events exist.

A push that did not update any ref (everything up to date, or all updates rejected) runs no
hook and produces no file.

Branch protection: an ``update`` hook (per ref, before git applies it) runs the emulator's
``protection.py`` (a copy of ``protection_hook.py`` here) with the Python interpreter
of the emulator, but only when the bridge passed ``MOCKYARD_GHES_PROTECTION_FILE`` (the pusher
meets at least one protected branch it does not bypass); otherwise it exits at once.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

PUSH_FILE_ENV = "MOCKYARD_GHES_PUSH_FILE"
REQUEST_ID_ENV = "MOCKYARD_GHES_REQUEST_ID"
PUSHER_ENV = "MOCKYARD_GHES_PUSHER"
PYTHON_ENV = "MOCKYARD_GHES_PYTHON"

POST_RECEIVE = f"""#!/bin/sh
# Installed by the Mockyard GHES emulator (core.hooksPath). Do not edit.
if [ -n "${PUSH_FILE_ENV}" ]; then
  cat > "${PUSH_FILE_ENV}.tmp" && mv "${PUSH_FILE_ENV}.tmp" "${PUSH_FILE_ENV}"
else
  cat > /dev/null
fi
exit 0
"""


UPDATE = f"""#!/bin/sh
# Installed by the Mockyard GHES emulator (core.hooksPath). Do not edit.
if [ -n "$MOCKYARD_GHES_PROTECTION_FILE" ]; then
  exec "${PYTHON_ENV}" -I -S "$(dirname "$0")/protection.py" "$@"
fi
exit 0
"""


def _protection_script() -> str:
    from mockyard_emulators.ghes import protection_hook

    return Path(protection_hook.__file__).read_text()


@dataclass(frozen=True)
class RefUpdate:
    ref: str
    old: str
    new: str


def install_hooks(hooks_dir: Path) -> Path:
    """Write the hook scripts (idempotent). Blocking file I/O: call at start-up."""
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (("post-receive", POST_RECEIVE), ("update", UPDATE),
                          ("protection.py", _protection_script())):
        hook = hooks_dir / name
        if not hook.exists() or hook.read_text() != content:
            tmp = hooks_dir / f".{name}.tmp"
            tmp.write_text(content)
            tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            os.replace(tmp, hook)
    return hooks_dir


def parse_updates(text: str) -> list[RefUpdate]:
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3:
            old, new, ref = parts
            out.append(RefUpdate(ref, old, new))
    return out


def take_push_file(path: Path) -> list[RefUpdate]:
    """Read and delete the hook's output (empty list when the hook did not run)."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    finally:
        for p in (path, path.with_name(path.name + ".tmp")):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
    return parse_updates(text)
