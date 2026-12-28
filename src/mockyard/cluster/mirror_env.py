"""`Environment` side of the registry proxy (cluster/mirror.py, mockyard.registry_proxy):
node configuration, the proxy container, canary pulls, `status` checks and `reload`."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from mockyard.cluster import mirror
from mockyard.cluster.env_base import EnvironmentBase, log
from mockyard.cluster.handle import ClusterHandle
from mockyard.cluster.hub import HubMixin
from mockyard.cluster.images import parse_ref
from mockyard.cluster.kind import ExtraMount
from mockyard.cluster.registry import EnvRecord
from mockyard.cluster.status import Check
from mockyard.core import timing
from mockyard.core.errors import CommandError, MockyardError

ENV_LABEL = "io.mockyard.environment"
ROLE_LABEL = "io.mockyard.role"
ROLE = "registry-proxy"
IMAGE_LABEL = "io.mockyard.image"
SOCKET_LABEL = "io.mockyard.runtime-socket"
CODE_LABEL = "io.mockyard.code"
WORKSPACE_LABEL = "io.mockyard.workspace"
"""The workspace whose `mockyard up` started the proxy: two checkouts of one topology have the
same container names, and `down` must not delete the other one's environment."""
CONTAINER_SOCKET = "/run/mockyard/runtime.sock"
OLD_ENVIRONMENT = (
    "environment {name!r} was created by an older Mockyard: its nodes are not configured to "
    "pull through the registry proxy"
)
RECREATE = "environments are recreate-only: run `mockyard down` then `mockyard up`"


class MirrorMixin(HubMixin, EnvironmentBase):
    _proxy_image: str | None = None
    _status_proxy: tuple[str, dict[str, str], str] | None = None
    _status_records: list[dict[str, Any]] | None = None

    # -- names -------------------------------------------------------------------------------
    @property
    def proxy_name(self) -> str:
        return mirror.proxy_name(self.name)

    @property
    def proxy_url(self) -> str:
        return mirror.proxy_url(self.name)

    def certs_mount(self) -> ExtraMount:
        return ExtraMount(self.layout.certs_dir.resolve(), mirror.CERTS_PATH, read_only=True)

    def containerd_patches(self, h: ClusterHandle) -> tuple[list[str], list[str]]:
        """(merge patches, RFC 6902 patches) for this cluster's containerd config."""
        if mirror.needs_config_patch(h.profile.kind.version):
            return [mirror.CONFIG_PATH_PATCH], [mirror.REMOVE_MIRRORS_PATCH]
        return [], []

    # -- what the proxy serves ---------------------------------------------------------------
    def local_images(self) -> list[mirror.LocalImage]:
        out = []
        for img in self.topology.local_images:
            nodes = tuple(self.clusters[k].node_name for k in self.topology.image_clusters(img))
            out.append(mirror.LocalImage(parse_ref(img.ref).tagged, img.source, nodes))
        return out

    def proxy_image(self) -> str:
        """The image the proxy runs: the pinned Python base (the emulator image's base) from
        the fetch cache, loaded into the runtime under a local tag with its digest checked
        (no pull; offline and bundles hold it like any other inventory image)."""
        from mockyard.cluster.images import (
            RuntimeImageSource,
            ensure_node_image,
            load_archive,
            local_node_image,
        )
        from mockyard.fetch.recipes import PYTHON_BASE

        if self._proxy_image is None:
            with timing.span("proxy image"):
                pinned = self.pinned_ref(PYTHON_BASE)
                if isinstance(self.image_source, RuntimeImageSource):  # pulled by digest
                    self._proxy_image = ensure_node_image(self.engine, pinned, self.image_source)
                    return self._proxy_image
                archive = self.image_source.fetch(pinned, platform=self.node_platform())
                md = getattr(archive, "manifest_digest", "")
                cache = self._fetcher.cache
                if not md or not cache.has(md):
                    self._proxy_image = ensure_node_image(self.engine, pinned, self.image_source)
                    return self._proxy_image
                # The runtime may already hold the same image (same config, so the same image
                # ID) with another manifest digest: compare image IDs, not repo digests.
                # Docker's containerd image store uses the manifest digest as the image ID.
                want = str(cache.read_json(md)["config"]["digest"])
                local = local_node_image(pinned)
                if self.engine.image_id(local) not in (want, md):
                    load_archive(self.engine, archive, local)  # never re-points a user's tag
                    if self.engine.image_id(local) not in (want, md):
                        raise MockyardError(f"loaded {archive.path} but {local} is not image "
                                            f"{want}")
                self._proxy_image = local
        return self._proxy_image

    def write_proxy_code(self) -> str:
        """Copy the proxy's code (standard library only) into the environment folder, mounted
        read-only into the container; returns its hash (a change restarts the proxy)."""
        import hashlib

        import mockyard.registry_proxy as pkg

        src = Path(pkg.__file__).parent
        dest = self.layout.registry_dir / "code" / "mockyard"
        files = {"__init__.py": b'"""Only the registry proxy (copied by `mockyard up`)."""\n'}
        for f in sorted(src.glob("*.py")):
            files[f"registry_proxy/{f.name}"] = f.read_bytes()
        h = hashlib.sha256()
        for rel, data in sorted(files.items()):
            h.update(rel.encode() + b"\0" + data)
            p = dest / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.is_file() or p.read_bytes() != data:
                p.write_bytes(data)
        return h.hexdigest()[:12]

    def served_images(self) -> tuple[dict[str, str], list[str], dict[str, list[str]]]:
        """(ref -> digest servable from the cache, declared refs that are not, ref -> the
        nodes allowed to pull it when not every cluster runs it): every image a cluster runs
        plus the derived images (the emulator image and Jenkins, built into the cache by
        `emulator_build`/`jenkins_build`, hub only)."""
        platform = self.node_platform()
        nodes: dict[str, set[str]] = {}
        pinned: dict[str, str] = {}
        for h in self.clusters.values():
            refs = self.required_images(h, platform)  # type: ignore[attr-defined]
            if h.is_hub and self.emulators_enabled:
                refs.append(str(self.emulator_build().name))
            if h.is_hub and "jenkins" in self.hub.components:
                refs.append(str(self.jenkins_build().name))
            for ref in refs:
                r = parse_ref(self.pinned_ref(ref))
                nodes.setdefault(r.tagged, set()).add(h.node_name)
                if r.digest:  # pinned by the profile or the topology itself: no lock needed
                    pinned.setdefault(r.tagged, r.digest)
        everywhere = {h.node_name for h in self.clusters.values()}
        cache = self._fetcher.cache
        cached: dict[str, str] = {}
        declared: list[str] = []
        only: dict[str, list[str]] = {}
        for ref, on in nodes.items():
            r = parse_ref(self.pinned_ref(ref))
            digest = r.digest or pinned.get(r.tagged) or cache.lookup_ref(r.tagged)
            if digest and cache.has(digest):
                cached[r.tagged] = digest
            else:
                declared.append(r.tagged)
            if on != everywhere:
                only[r.tagged] = sorted(on)
        return cached, declared, only

    def registry_hosts(self) -> list[str]:
        """Registry hosts the nodes get a `hosts.toml` directory for."""
        hosts = set(mirror.COMMON_REGISTRIES)
        for img in self.needed().images:  # type: ignore[attr-defined]
            hosts.add(mirror.registry_host(img.ref))
        for li in self.local_images():
            hosts.add(mirror.registry_host(li.ref))
        return sorted(hosts)

    def write_node_registry_config(self) -> None:
        """The `certs.d` folder every node mounts (before the clusters are created; rewritten
        by every `up`, picked up without a restart)."""
        mirror.write_certs_dir(self.layout.certs_dir, self.proxy_url, self.registry_hosts())

    def write_proxy_config(self, *, nodes: dict[str, str] | None = None) -> dict[str, Any]:
        cached, declared, only = self.served_images()
        if nodes is None:
            record = self.record()
            nodes = {c.node_ip: c.node_name for c in (record.clusters.values() if record else [])
                     if c.node_ip}
        doc = mirror.proxy_config(cached=cached, declared=declared, local=self.local_images(),
                                  nodes=nodes, runtime_api=self.engine.provider,
                                  cached_nodes=only)
        path = self.layout.registry_config
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(doc, indent=1, sort_keys=True) + "\n"
        if not path.is_file() or path.read_text() != text:
            tmp = path.with_name(".config.json.tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        return doc

    # -- local images ------------------------------------------------------------------------
    def check_local_images(self) -> None:
        """Every declared local image exists in the runtime's store (before anything is
        created or changed)."""
        missing = []
        for i, img in enumerate(self.topology.images.refs):
            if img.is_local and not self.engine.image_exists(img.source):
                missing.append((i, img.source))
        if missing:
            lines = "; ".join(f"images.refs[{i}]: local image {src} is not in the "
                              f"{self.engine.provider} image store" for i, src in missing)
            src = missing[0][1]
            raise MockyardError(lines, hint=f"build it first: `{self.engine.provider} build -t "
                                f"{src} <context>` (local images are never pulled)")
        if self.topology.local_images:
            log.info("local images (served from the %s store, never locked or bundled): %s",
                     self.engine.provider,
                     ", ".join(f"{i.ref} <- {i.source}" for i in self.local_images()))

    # -- the proxy container -----------------------------------------------------------------
    def proxy_state(self) -> tuple[str, dict[str, str], str] | None:
        return self.engine.container_state(self.proxy_name)

    def ensure_registry(self) -> None:
        """Write the node configuration and the proxy's config, and (re)start the proxy when
        it is missing, stopped, on another image or lacks the runtime socket it now needs."""
        with timing.span("registry proxy") as s:
            self.write_node_registry_config()
            self.write_proxy_config()
            image = self.proxy_image()
            code = self.write_proxy_code()
            socket = bool(self.topology.local_images)
            state = self.proxy_state()
            if state is not None:
                st, labels, _ = state
                if labels.get(ENV_LABEL) != self.name or labels.get(ROLE_LABEL) != ROLE:
                    raise MockyardError(
                        f"container {self.proxy_name} exists but was not created for environment "
                        f"{self.name!r}", hint="rename the environment or delete that container")
                if (st == "running" and labels.get(IMAGE_LABEL) == image
                        and labels.get(CODE_LABEL) == code
                        and labels.get(SOCKET_LABEL) == str(int(socket))
                        and labels.get(WORKSPACE_LABEL) == str(self.workspace)):
                    s.detail["state"] = "running"
                    return
                self.engine.remove_container(self.proxy_name)
            self._start_proxy(image, code, socket)
            s.detail["state"] = "started"

    def _start_proxy(self, image: str, code: str, socket: bool) -> None:
        d = self.layout.registry_dir
        self.layout.registry_store.mkdir(parents=True, exist_ok=True)
        volumes = [f"{self._fetcher.cache.blobs_dir.resolve()}:/cache/blobs:ro",
                   f"{d.resolve()}:/registry",
                   f"{(d / 'code').resolve()}:/opt/mockyard-registry:ro"]
        options = []
        if socket:
            # The runtime API socket: root in the VM. SELinux on Fedora CoreOS denies the
            # connect without label=disable (docs/topology.md, "Security").
            volumes.append(f"{self.engine.runtime_socket()}:{CONTAINER_SOCKET}")
            options += ["--security-opt", "label=disable"]
        def starts() -> set[str]:
            # Each start record is unique (its time and pid); a set, not a count, so a log
            # rotation that drops an old start record cannot hide the new one. No comparison
            # with this machine's clock either: the VM's clock may drift from it.
            return {json.dumps(r, sort_keys=True)
                    for r in mirror.read_records(self.layout.registry_log)
                    if r.get("event") == "start"}

        before = starts()
        self.engine.run_detached(
            self.proxy_name, image,
            ["python", "-m", "mockyard.registry_proxy", "/registry/config.json"],
            network=self.network,
            labels={ENV_LABEL: self.name, ROLE_LABEL: ROLE, IMAGE_LABEL: image,
                    CODE_LABEL: code, SOCKET_LABEL: str(int(socket)),
                    WORKSPACE_LABEL: str(self.workspace)},
            volumes=volumes,
            options=[*options, "-e", "PYTHONPATH=/opt/mockyard-registry",
                     "-e", "PYTHONDONTWRITEBYTECODE=1"])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if starts() - before:
                log.info("registry proxy %s started (%s)", self.proxy_name, image)
                return
            state = self.proxy_state()
            if state is not None and state[0] not in ("running", "created", "configured"):
                break
            time.sleep(0.1)
        logs = self.runner.run([self.engine.binary, "logs", "--tail", "20", self.proxy_name],
                               check=False, timeout=30)
        raise MockyardError(f"registry proxy {self.proxy_name} did not start: "
                            f"{(logs.stdout + logs.stderr).strip()[-600:]}", hint=RECREATE)

    def remove_registry(self) -> bool:
        """Remove the proxy container (only when it is this environment's) and its folder."""
        state = self.proxy_state()
        removed = False
        if state is not None and state[1].get(ENV_LABEL) == self.name and \
                state[1].get(ROLE_LABEL) == ROLE:
            self.runner.run([self.engine.binary, "rm", "-f", *(
                ["-t", "0"] if self.engine.provider == "podman" else []), self.proxy_name],
                check=False, timeout=60)
            removed = True
        shutil.rmtree(self.layout.registry_dir, ignore_errors=True)
        return removed

    # -- canary ------------------------------------------------------------------------------
    def canary(self) -> None:
        """Every node pulls `<host>/mockyard-canary:<token>` for every configured registry
        host; the proxy must have seen each one, else that node would pull from outside."""
        hosts = [h for h in self.registry_hosts()]
        token = "c" + uuid.uuid4().hex[:12]
        refs = [mirror.canary_ref(h, token) for h in hosts]
        script = ("for r in " + " ".join(shlex.quote(r) for r in refs) +
                  "; do timeout 15 crictl pull \"$r\" >/dev/null 2>&1 & done; wait; true")

        def pull(h: ClusterHandle) -> None:
            self.engine.exec(h.node_name, ["sh", "-c", script], timeout=60)

        with timing.span("registry canary", hosts=len(hosts)):
            self._parallel(pull, self.clusters.values(), "registry canary", span="canary pull")
            seen = mirror.canary_hosts(mirror.read_records(self.layout.registry_log), token)
        problems = []
        for h in self.clusters.values():
            lost = sorted(set(hosts) - seen.get(h.node_name, set()))
            if lost:
                problems.append(f"{h.key} ({h.node_name}): {', '.join(lost)}")
        if problems:
            raise MockyardError(
                "registry canary: these nodes did not ask the registry proxy for these registry "
                "hosts, so their pulls would bypass it (and reach the real registry): "
                + "; ".join(problems),
                hint="check `/etc/containerd/certs.d` and `containerd config dump` in the node; "
                "then `mockyard down` and `mockyard up`")

    # -- status ------------------------------------------------------------------------------
    def node_config_current(self, record: EnvRecord | None) -> bool:
        return record is None or record.node_config >= mirror.NODE_CONFIG_VERSION

    def old_environment_error(self) -> MockyardError:
        return MockyardError(OLD_ENVIRONMENT.format(name=self.name), hint=RECREATE)

    def _prepare_status(self) -> None:
        self._status_proxy = self.proxy_state()
        self._status_records = mirror.read_records(self.layout.registry_log)

    def registry_check(self, h: ClusterHandle, record: EnvRecord | None) -> Check:
        if not self.node_config_current(record):
            return Check("registry", "fail", OLD_ENVIRONMENT.format(name=self.name) + "; "
                         + RECREATE)
        state = self._status_proxy
        if state is None or state[0] != "running":
            what = "missing" if state is None else state[0]
            return Check("registry", "fail", f"registry proxy {self.proxy_name} is {what}: no "
                         "pod can pull an image; run `mockyard up` to restart it")
        try:
            res = self.engine.exec(h.node_name, [
                "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5",
                f"{self.proxy_url}/v2/"], timeout=20)
            code = res.stdout.strip()
        except CommandError as e:
            code = e.message.splitlines()[0]
        if code != "200":
            return Check("registry", "fail", f"{h.node_name} cannot reach {self.proxy_url} "
                         f"({code}); run `mockyard up` to restart the registry proxy")
        return Check("registry", "ok", f"{self.proxy_url} reachable")

    def undeclared_images(self, key: str, *, since: float | None = None
                          ) -> list[mirror.Violation]:
        """Images the proxy refused for this cluster's node that a pod still asks for
        (`since`: every refusal after that time, also of pods that are gone)."""
        h = self.cluster(key)
        records = self._status_records
        if records is None:
            records = mirror.read_records(self.layout.registry_log)
        if not mirror.refused(records, h.node_name, since=since or 0.0):
            return []
        pods = mirror.pod_images(h.kubectl.get_json("pods", "--all-namespaces", timeout=30))
        failed = mirror.failed_pulls(h.kubectl.get_json(
            "events", "--all-namespaces", "--field-selector", "reason=Failed", timeout=30))
        return mirror.violations(records, h.node_name, pods=pods, failed=failed,
                                 since=since or 0.0, keep_gone=since is not None,
                                 runtime=self.engine.provider)

    def images_check(self, h: ClusterHandle) -> Check:
        try:
            found = self.undeclared_images(h.key)
        except CommandError as e:
            return Check("images", "warn", e.message.splitlines()[0])
        if not found:
            return Check("images", "ok", "no undeclared image requests")
        shown = "; ".join(v.message() for v in found[:3])
        more = f"; and {len(found) - 3} more" if len(found) > 3 else ""
        return Check("images", "fail", shown + more)

    # -- reload ------------------------------------------------------------------------------
    def reload(self, workload: str, *, namespace: str = "default", cluster: str | None = None,
               kind: str | None = None, timeout: float = 300) -> dict[str, Any]:
        from mockyard.cluster import reload as rl

        t0 = time.monotonic()
        record = self.record()
        if record is None:
            raise MockyardError(f"environment {self.name!r} is not up", hint="run `mockyard up`")
        if not self.node_config_current(record):
            raise self.old_environment_error()
        h = self.cluster(cluster or self.hub.key)
        wkind, name = rl.parse_workload(workload, kind)
        obj = h.kubectl.get_optional(wkind, name, namespace=namespace)
        if obj is None:
            raise MockyardError(f"no {wkind} {name!r} in namespace {namespace} of cluster {h.key}",
                                hint="pass -n <namespace> and --cluster <key> "
                                f"(clusters: {', '.join(self.clusters)})")
        local = {li.ref: li.source for li in self.local_images() if h.node_name in li.nodes}
        plan = rl.plan_reload(obj, local, kind=wkind, name=name, namespace=namespace)
        digests: dict[str, str] = {}
        for t in plan.targets:
            if t.ref in digests:
                continue
            res = self.engine.exec(h.node_name, rl.manifest_head_command(self.proxy_url, t.ref),
                                   timeout=660)
            status, digest = rl.parse_head(res.stdout)
            if status == 404 or digest is None:
                raise MockyardError(
                    f"the registry proxy has no image for {t.ref}: the local image {t.source} "
                    f"is not in the {self.engine.provider} image store (HTTP {status})",
                    hint=f"build it: `{self.engine.provider} build -t {t.source} <context>`")
            digests[t.ref] = digest
        t_resolved = time.monotonic()
        changes = rl.set_image_args(plan, digests)
        target = f"{wkind}/{name}"
        if changes:
            h.kubectl.run("set", "image", target, *changes, "-n", namespace, timeout=60)
            action = "set image"
        else:
            h.kubectl.run("rollout", "restart", target, "-n", namespace, timeout=60)
            action = "restart"
        h.kubectl.rollout_status(target, namespace=namespace, timeout=timeout)
        seconds = time.monotonic() - t0
        return {"workload": target, "namespace": namespace, "cluster": h.key, "action": action,
                "changed": changes, "digests": digests,
                "lines": rl.describe(plan, digests, changes),
                "resolve_seconds": round(t_resolved - t0, 3), "seconds": round(seconds, 3)}
