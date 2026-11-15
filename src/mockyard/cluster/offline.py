"""`Environment` extras for the cache, the lock, offline mode and bundles (docs/offline.md)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path

from mockyard.cluster.env_base import EnvironmentBase, log
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.images import parse_ref
from mockyard.cluster.inventory import (
    Inventory,
    Missing,
    build_inventory,
    missing_from_cache,
    resolve_with_lock,
)
from mockyard.core import timing
from mockyard.core.errors import MockyardError
from mockyard.fetch.bundle import import_bundle
from mockyard.fetch.lock import Lock, load_lock


class OfflineMixin(HubMixin, EnvironmentBase):
    _inventory: Inventory | None = None

    def inventory(self, *, platforms: Sequence[str] | None = None,
                  hosts: Sequence[str] | None = None) -> Inventory:
        """Everything `up` needs (docs/offline.md); memoized for the default platforms."""
        if platforms is None and hosts is None:
            if self._inventory is None:
                self._inventory = build_inventory(self)
            return self._inventory
        return build_inventory(self, platforms=platforms, hosts=hosts)

    def needed(self) -> Lock:
        """The inventory with tags pinned from the lock."""
        return resolve_with_lock(self.inventory().lock, self.lock)

    def missing_artifacts(self) -> list[Missing]:
        inv = self.inventory()
        return missing_from_cache(self.needed(), self._fetcher.cache, platforms=inv.platforms,
                                  hosts=inv.hosts)

    def fetch_hint(self) -> str:
        src = self.topology.source
        topo = f" -f {src}" if src else ""
        return (f"on a machine with network access run `mockyard lock update{topo}` and "
                f"`mockyard bundle export{topo} -o bundle.tar`, then `mockyard up{topo} "
                "--bundle bundle.tar` here (or `mockyard up` without --offline to download)")

    def prefetch(self) -> None:
        """Put every inventory artifact into the cache before anything is created.

        Offline: check only; a miss fails here, naming each artifact. Online: download what
        is missing. Every image a pod runs goes into the cache (the registry proxy serves the
        nodes from it); only the node image is left to the runtime with `images.source:
        runtime`."""
        with timing.span("prefetch", offline=self.offline):
            self._prefetch()

    def _prefetch(self) -> None:
        with timing.span("inventory"):
            inv = self.inventory()
        if self.offline:
            with timing.span("verify cache"):
                missing = self.missing_artifacts()
            if missing:
                lines = "\n".join(f"  - {m}" for m in missing[:15])
                more = f"\n  ... and {len(missing) - 15} more" if len(missing) > 15 else ""
                raise MockyardError(
                    f"offline: {len(missing)} artifact(s) needed by environment {self.name!r} "
                    f"are not in the cache {self.cache_dir}:\n{lines}{more}",
                    hint=self.fetch_hint(),
                )
            log.info("offline: all %d artifacts are in the cache", len(inv.labels()))
            if self.topology.local_images:
                log.info("offline: local images are not part of the cache or of bundles; they "
                         "are served from the %s image store: %s", self.engine.provider,
                         ", ".join(i.source for i in self.topology.local_images))
            self.note_published_pilot()
            return
        t0 = time.monotonic()
        _, before = self._fetcher.stats.snapshot()
        need = self.needed()
        for f in need.files:
            if f.host_platform is not None and f.host_platform not in inv.hosts:
                continue
            if f.platform is not None and f.platform not in inv.platforms:
                continue
            with timing.span("artifact", ref=f.label) as s:
                _, b0 = self._fetcher.stats.snapshot()
                self._fetcher.download(f.url, sha256=f.sha256, size=f.size, what=f.label)
                got = self._fetcher.stats.snapshot()[1] - b0
                s.detail.update(cache="download" if got else "hit", bytes=got or f.size)
        node_images = {parse_ref(h.profile.node_image).tagged for h in self.clusters.values()}
        for img in need.images:
            if self.image_source_name != "curl-oci" and parse_ref(img.ref).tagged in node_images:
                continue  # the runtime source pulls the node image itself
            for p in inv.platforms:
                if not img.wanted(p):
                    continue
                with timing.span("image", ref=f"{img.ref} {p}") as s:
                    _, b0 = self._fetcher.stats.snapshot()
                    pulled = self.client.pull(img.pinned_ref, p)
                    got = self._fetcher.stats.snapshot()[1] - b0
                    s.detail["cache"] = "download" if got else "hit"
                    if got:
                        s.detail["bytes"] = got
                want = img.platforms.get(p)
                if want and pulled.manifest_digest != want:
                    raise MockyardError(
                        f"image {img.ref} ({p}): the registry serves {pulled.manifest_digest}, "
                        f"the lock pins {want}",
                        hint="the lock is out of date or the tag was re-pushed: run "
                        "`mockyard lock update --refresh`",
                    )
        _, after = self._fetcher.stats.snapshot()
        log.info("prefetch: %d artifacts in the cache (%.0f MB downloaded, %.1fs)",
                 len(inv.labels()), (after - before) / 1e6, time.monotonic() - t0)
        self.note_published_pilot()

    def note_published_pilot(self) -> None:
        """Say which clusters run the published Istio 1.10 pilot (and the placeholder gateway)
        before any cluster exists."""
        published = self.published_pilot_clusters()
        if published:
            log.warning("istio: clusters %s run the published Istio pilot image %s (pinned in "
                        "the profile; their ingress gateway is a placeholder, docs/legacy.md)",
                        ", ".join(published), next(iter(published.values())))

    def import_bundle(self, path: Path) -> None:
        """Verify and import a bundle into the cache; its lock becomes the environment's."""
        t0 = time.monotonic()
        report = import_bundle(path, self._fetcher.cache)
        if report.lock_text:
            import yaml

            self.lock = Lock.model_validate(yaml.safe_load(report.lock_text) or {})
        log.info("bundle %s imported: %d blobs (%d new) in %.1fs", path, report.blobs,
                 report.imported, time.monotonic() - t0)

    def reload_lock(self) -> None:
        if self.lock_path is not None and self.lock_path.is_file():
            self.lock = load_lock(self.lock_path)
        self._inventory = None
