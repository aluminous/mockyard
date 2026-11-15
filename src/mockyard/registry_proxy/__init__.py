"""The registry proxy: a read-only OCI registry the Kind nodes use as the mirror for every
registry (docs/topology.md, "Images and the registry proxy").

Runs in the environment's own container (`my-<env>-registry`, from the emulator image) as
`python -m mockyard.registry_proxy /registry/config.json`. Standard library only, so it can
also run from a bare Python image. It serves

* pinned images straight from Mockyard's fetch cache (mounted read-only; tags resolve to the
  digests the environment's lock or inventory names; only declared images and their blobs);
* declared local images from the host runtime's image store, through the runtime API socket
  (mounted only when the topology declares local images; one inspect per manifest request,
  an export and conversion only for a new image ID);
* nothing else: every other request is answered 404 and recorded (registry, repository,
  reference, node), which is what `mockyard status` reports as an undeclared image.

It opens no network connection: the only socket it connects to is the runtime API socket.
"""

from __future__ import annotations

CONFIG_SCHEMA = 1
DEFAULT_PORT = 5000
CANARY_REPOSITORY = "mockyard-canary"
"""Last path component of the canary references `up` pulls in every node to prove that the
node asks the proxy (and nothing else) for that registry host."""
