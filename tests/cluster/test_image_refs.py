"""The four image-reference parsers must name the same registry, repository and tag/digest:
`cluster/images.py` (the topology), `fetch/oci.py` (the fetch side and the lock),
`cluster/mirror.py` (pod images against the proxy's records) and the registry proxy's
`split_ref` (its config keys). Each is fed what its callers give it: `parse_ref` needs a tag,
`split_ref` takes `<name>:<tag>` keys only, and `normalize_image` names a digest instead of a
tag when there is one (what containerd asks for then)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from mockyard.cluster.images import parse_ref
from mockyard.cluster.mirror import normalize_image
from mockyard.fetch.oci import parse_reference
from mockyard.registry_proxy.server import split_ref

D = "sha256:" + "ab" * 32
Parsed = tuple[str, str, str | None, str | None]  # registry, repository, tag, digest


def _split(name: str) -> tuple[str, str]:
    registry, _, repo = name.partition("/")
    return registry, repo


def via_images(ref: str) -> Parsed:
    r = parse_ref(ref)
    return (*_split(r.name), r.tag, r.digest)


def via_oci(ref: str) -> Parsed:
    r = parse_reference(ref)
    return r.registry, r.repository, r.tag, r.digest


def via_mirror(ref: str) -> Parsed:
    n = normalize_image(ref)
    if "@" in n:
        name, digest = n.split("@", 1)
        return (*_split(name), None, digest)  # a digest replaces the tag here
    name, tag = n.rsplit(":", 1)
    return (*_split(name), tag, None)


def via_proxy(ref: str) -> Parsed:
    name, tag = split_ref(ref.split("@", 1)[0])  # config keys are `<name>:<tag>`
    return (*_split(name), tag, None)


PARSERS: dict[str, Callable[[str], Parsed]] = {
    "images.parse_ref": via_images, "oci.parse_reference": via_oci,
    "mirror.normalize_image": via_mirror, "proxy.split_ref": via_proxy,
}
NEEDS_TAG = {"images.parse_ref": "a tag is required (images are declared by tag)",
             "proxy.split_ref": "config keys always carry a tag"}

ROWS: list[tuple[str, Parsed, dict[str, str]]] = [
    ("nginx:1.27", ("docker.io", "library/nginx", "1.27", None), {}),
    ("istio/pilot:1.24.2", ("docker.io", "istio/pilot", "1.24.2", None), {}),
    ("docker.io/nginx:1.27", ("docker.io", "library/nginx", "1.27", None), {}),
    ("docker.io/library/nginx:1.27", ("docker.io", "library/nginx", "1.27", None), {}),
    ("index.docker.io/library/nginx:1.27", ("docker.io", "library/nginx", "1.27", None), {}),
    ("registry.corp.example:5000/team/app:1.2.3",
     ("registry.corp.example:5000", "team/app", "1.2.3", None), {}),
    ("localhost:5000/app:dev", ("localhost:5000", "app", "dev", None), {}),
    ("localhost/app:dev", ("localhost", "app", "dev", None), {}),
    (f"quay.io/argoproj/argo-rollouts:v1.7.2@{D}",
     ("quay.io", "argoproj/argo-rollouts", "v1.7.2", D), {}),
    (f"nginx@{D}", ("docker.io", "library/nginx", None, D), NEEDS_TAG),
    ("Registry.Corp.Example/team/app:1", ("registry.corp.example", "team/app", "1", None), {}),
]
XFAIL = {
    "index.docker.io/library/nginx:1.27": (
        "only the fetch side maps Docker Hub aliases (index.docker.io, registry-1.docker.io, "
        "registry.hub.docker.com) to docker.io; the cluster side keeps the host a pod names, "
        "and changing that changes which host and `ns=` the proxy matches for a node's pull "
        "(containerd's own normalisation): needs a decision and a live check"),
    "Registry.Corp.Example/team/app:1": (
        "the fetch side lowercases the registry, parse_ref refuses upper case (so it never "
        "reaches the proxy config) and mirror/proxy keep the case: aligning them changes what "
        "a topology may declare"),
}


@pytest.mark.parametrize(
    "ref, expected, skip",
    [pytest.param(*row, id=row[0],
                  marks=[pytest.mark.xfail(reason=XFAIL[row[0]], strict=True)]
                  if row[0] in XFAIL else []) for row in ROWS])
def test_image_reference_parsers_agree(ref: str, expected: Parsed,
                                       skip: dict[str, str]) -> None:
    wrong = {}
    for name, parse in PARSERS.items():
        if name in skip:
            continue
        want = expected
        if name == "mirror.normalize_image" and expected[3]:
            want = (*expected[:2], None, expected[3])
        elif name == "proxy.split_ref":
            want = (*expected[:3], None)
        try:
            got: object = parse(ref)
        except Exception as exc:  # noqa: BLE001 - ValueError, FetchError: a disagreement too
            got = f"{type(exc).__name__}: {exc}"
        if got != want:
            wrong[name] = got
    assert not wrong, f"{ref}: expected {expected}, got {wrong}"
