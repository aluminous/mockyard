"""Files written by ``mockyard mock new <name>`` (they pass ``mockyard mock check`` as-is)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

import yaml

from mockyard.mocks.openapi import load_spec
from mockyard.mocks.spec import MockSpecError, check_name, check_upstream_url, hostname_claim

MOCK_PY = '''\
"""Mock of the {name} service.

Implement the *minimum* behaviour the application's flows need, derived from the real
service's handlers (see upstream in mock.yaml). Every route should serve a call listed under
client_calls. Validate with: mockyard mock check {name}
"""

from mockyard.mocks import Mock

# State is per mock, starts as this mapping, and is restored by reset() (between tests and on
# reload). mock.state["key"] reads a missing key as an empty dict.
mock = Mock("{name}", state={{"items": {{}}}})


# Handlers take the Starlette request plus the path parameters by name; sync or async.
# Return a dict/list (JSON 200), (body, status) or (body, status, headers), a str, None (204),
# a starlette Response, or mock.not_found("...") / mock.error(409, "...").
# Replace this example with the real routes, then delete it.
@mock.get("/v1/items/{{item_id}}")
def get_item(request, item_id: str):
    return mock.state["items"].get(item_id) or mock.not_found(f"no item {{item_id}}")
'''

MOCK_YAML = """\
# Mock definition. Reference: docs/mocks.md
name: {name}
# Host header values this mock answers (the name is always included).
hostnames:{hostnames}
description: "TODO: one line on what the real service does"
# Every call the application under test makes to this service. path uses templates like
# /v1/scans/{{id}}; source is file:line relative to the application's root.
client_calls: []
#  - method: POST
#    path: /v1/scans
#    source: src/app/scanner_client.py:42
#    note: starts a scan
# The real service's source the mock was derived from; `mockyard mock stamp {name}` records
# the sha256 of each file so `check` can warn when upstream changes.
upstream:
  repo: ../{name}
  paths: []
#    - path: app/routes/scans.py
# openapi: openapi.yaml   # optional, relative to this folder
"""

STUBS_YAML = """\
# Static responses for trivial endpoints (lower priority than handlers in mock.py).
# `mockyard mock calls {name} --unmatched` prints entries ready to paste here.
stubs: []
#  - method: GET
#    path: /healthz
#    response:
#      status: 200
#      json: {{status: ok}}
"""

TEST_PY = '''\
"""Self-tests for the {name} mock: run by `mockyard mock check {name}` (no network, no cluster).

Test functions take `mock` (the Mock from mock.py) and/or `client` (an httpx client calling it
in-process); state is reset before each test. Build the cases from the real service's own
tests and documented examples.
"""


def test_unknown_item_is_404(mock):
    with mock.test_client() as client:
        response = client.get("/v1/items/missing")
    assert response.status_code == 404


def test_known_item(mock, client):
    mock.state["items"]["a"] = {{"id": "a"}}
    assert client.get("/v1/items/a").json() == {{"id": "a"}}
'''


CAPTURE_YAML = """\
# Mock definition. Reference: docs/mocks.md
name: {name}
# Host header values this mock answers (the name is always included).
hostnames:{hostnames}
description: "TODO: one line on what the real service does"
# Calls no handler or stub answers are forwarded here and recorded. Drive the application's
# flows through `mockyard mock run`, then `mockyard mock capture {name} --write` turns the
# recordings into recordings.yaml, stubs.yaml and client_calls. Delete this line afterwards.
proxy: {proxy}
# Every call the application makes; `capture` adds the observed ones (source: recorded).
client_calls: []
"""

SPEC_YAML = """\
# Mock definition. Reference: docs/mocks.md
name: {name}
# Host header values this mock answers (the name is always included).
hostnames:{hostnames}
description: {description}
# The API description the mock follows (copied into this folder). `source` is where it came
# from (relative to the application's root); `mockyard mock stamp {name}` records its sha256
# so `check` warns when the service's description changes.
openapi:
{openapi}
# Calls no handler or stub answers get a response built from the API description (example,
# else synthesised from the schema; recorded as matched_by: spec). `mockyard mock from-spec
# {name} --write` turns them into stubs; then set this to false. check --strict flags calls
# still answered this way.
spec_fallback: true
{proxy}# Every call the application makes (method, path template, source file:line, or
# `source: recorded` for calls observed through `mockyard mock capture`).
client_calls: []
"""

CAPTURE_STUBS_YAML = """\
# Static responses (lower priority than handlers in mock.py).
# `mockyard mock capture {name}` / `mockyard mock from-spec {name}` append entries here.
stubs: []
"""


def new_mock(
    mocks_dir: Path,
    name: str,
    hostnames: list[str] | None = None,
    *,
    proxy: str | None = None,
    openapi: Path | str | None = None,
    upstream_root: Path | None = None,
) -> Path:
    """Scaffold ``mocks_dir/name``. With ``proxy`` or ``openapi`` the folder starts from that
    instead of a hand-written example route (no mock.py)."""
    check_name(name)
    hosts = [hostname_claim(h) for h in hostnames or []]
    if proxy is not None:
        proxy = check_upstream_url(proxy)
    spec_file: Path | None = None
    spec_doc: dict | None = None
    if openapi is not None:
        if re.match(r"^[a-z][a-z0-9+.-]*://", str(openapi)):
            raise MockSpecError(
                f"--openapi takes a file, not a URL ({openapi}); download it first, e.g. "
                f"`curl -fsSL -o openapi.yaml '{openapi}'`, and pass the file"
            )
        spec_file = Path(openapi)
        spec_doc = load_spec(spec_file)  # validates before anything is created
    folder = mocks_dir / name
    if folder.exists():
        raise MockSpecError(f"{folder} already exists; pick another name or edit it in place")
    host_lines = "".join(f"\n  - {json.dumps(h) if ':' in h else h}"
                         for h in dict.fromkeys([name, *hosts]))
    if spec_file is not None and spec_doc is not None:
        folder.mkdir(parents=True)
        suffix = ".json" if spec_file.suffix == ".json" else ".yaml"
        target = folder / f"openapi{suffix}"
        shutil.copyfile(spec_file, target)
        root = (upstream_root or mocks_dir.resolve().parent).resolve()
        source = os.path.relpath(spec_file.resolve(), root)
        info = {"path": target.name, "source": Path(source).as_posix(),
                "sha256": hashlib.sha256(spec_file.read_bytes()).hexdigest()}
        block = yaml.safe_dump({"openapi": info}, sort_keys=False).split("\n", 1)[1]
        title = str((spec_doc.get("info") or {}).get("title") or "").strip()
        description = json.dumps(f"{title} (from its API description)" if title else
                                 "TODO one line on what the real service does")
        (folder / "mock.yaml").write_text(SPEC_YAML.format(
            name=name, hostnames=host_lines, openapi=block.rstrip("\n"),
            description=description,
            proxy=f"# Calls nothing else answers are forwarded here and recorded.\nproxy: "
                  f"{proxy}\n" if proxy else ""))
        (folder / "stubs.yaml").write_text(CAPTURE_STUBS_YAML.format(name=name))
        return folder
    folder.mkdir(parents=True)
    if proxy is not None:
        (folder / "mock.yaml").write_text(CAPTURE_YAML.format(name=name, hostnames=host_lines,
                                                              proxy=proxy))
        (folder / "stubs.yaml").write_text(CAPTURE_STUBS_YAML.format(name=name))
        return folder
    (folder / "mock.py").write_text(MOCK_PY.format(name=name))
    (folder / "mock.yaml").write_text(MOCK_YAML.format(name=name, hostnames=host_lines))
    (folder / "stubs.yaml").write_text(STUBS_YAML.format(name=name))
    (folder / "test_mock.py").write_text(TEST_PY.format(name=name))
    return folder
