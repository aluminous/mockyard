"""The GHES emulator with the rest of Mockyard: cluster names, HTTPS, ``yard.github`` and the
mirrored config folder. The emulator's own tests are in packages/emulators/tests/ghes."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ghes.conftest import ADMIN_TOKEN, BOB_TOKEN, Receiver, Server
from ghes.test_isolation import HOST
from ghes.test_protection import P, merge, open_pr, refused, text
from ghes.test_seed_change_detection import (
    add_dotfile,
    chmod_x,
    delete_dotfile,
    edit_dot_github_repo,
    edit_dotfile,
    edit_hidden_dir,
    edit_visible,
    entry,
    source,
)
from mockyard.cluster.emulators import sync_config
from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.client import GhesAdmin
from mockyard_emulators.ghes.isolation import LABELS, subdomain_hostnames

__all__ = ["source"]  # a fixture


def test_component_and_cluster_claim_the_names(ghes: Server, tmp_path: Path) -> None:
    """What makes the names resolve: the serve component's hostnames (the local proxy port
    and single-port routing go by them) and the cluster plan's (one CoreDNS alias each, in
    the hub and in targets)."""
    from mockyard.cluster import dns
    from mockyard.cluster.emulators import ghes_hostnames, plan
    from mockyard_emulators.ghes.component import GhesComponent

    comp = GhesComponent.__new__(GhesComponent)
    comp.emulator = ghes.emulator
    assert set(comp.hostnames()) == {"ghes", HOST, *subdomain_hostnames(HOST)}

    config = tmp_path / "config"
    config.mkdir()
    (config / "ghes.yaml").write_text("enterprise: {hostname: GHES.corp.test}\n")
    names = ghes_hostnames(config)
    assert names[0] == "ghes.corp.test"  # first: `${ghes.hostname}` and `${ghes.url}`
    assert names[1:] == subdomain_hostnames("ghes.corp.test")
    p = plan("img", config, None)
    component = p.component("ghes")
    assert component is not None
    assert component.hostnames == ("ghes", *names)
    corefile = dns.patch_aliases(
        ".:53 {\n    errors\n}\n",
        [dns.AliasRule(h, "ghes.mockyard-system.svc.cluster.local")
         for h in component.hostnames])
    for label in LABELS:
        assert (f"rewrite name exact {label}.ghes.corp.test "
                "ghes.mockyard-system.svc.cluster.local answer auto") in corefile


def test_emulator_variables_keep_the_hostname(tmp_path: Path) -> None:
    from mockyard.cluster.emulators import emulator_variables, plan

    (tmp_path / "ghes.yaml").write_text("enterprise: {hostname: ghes.corp.test}\n")
    v = emulator_variables(plan("img", tmp_path, None), {})
    assert v["ghes.hostname"] == "ghes.corp.test"
    assert v["ghes.api_url"] == "http://ghes.corp.test/api/v3"


def test_leaf_for_each_subdomain(tmp_path: Path) -> None:
    """The HTTPS listener mints a leaf for the SNI name: every isolation name gets one signed
    by the environment CA with that name as its SAN."""
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric import ec

    from mockyard.core.ca import load_or_create, mint_leaf
    from mockyard.serve.tls import LeafCache

    ca = load_or_create(tmp_path / "ca")
    cache = LeafCache(ca, ["ghes"])
    for name in subdomain_hostnames(HOST):
        assert cache.context(name) is cache.context(name.upper())
        leaf = mint_leaf(ca, cache.leaf_key, [name])
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert san.get_values_for_type(x509.DNSName) == [name]
        assert leaf.issuer == ca.cert.subject
        ca_key = ca.cert.public_key()
        assert isinstance(ca_key, ec.EllipticCurvePublicKey)
        ca_key.verify(leaf.signature, leaf.tbs_certificate_bytes,
                      ec.ECDSA(leaf.signature_hash_algorithm))  # type: ignore[arg-type]


def test_tls_handshake_on_a_subdomain_name(tmp_path: Path) -> None:
    """A client that trusts only the environment CA verifies ``api.<hostname>`` against the
    leaf the SNI callback picks (in-memory handshake, no sockets)."""
    import ssl

    from mockyard.core.ca import CA_CERT, load_or_create
    from mockyard.serve.tls import LeafCache

    ca = load_or_create(tmp_path / "ca")
    cache = LeafCache(ca, ["ghes"])
    client_ctx = ssl.create_default_context(cafile=str(tmp_path / "ca" / CA_CERT))
    for name in (f"api.{HOST}", f"raw.{HOST}", f"uploads.{HOST}"):
        c_in, c_out, s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO(), \
            ssl.MemoryBIO()
        client = client_ctx.wrap_bio(c_in, c_out, server_hostname=name)
        server = cache.default.wrap_bio(s_in, s_out, server_side=True)
        for _ in range(10):
            done = 0
            for side, out, peer_in in ((client, c_out, s_in), (server, s_out, c_in)):
                try:
                    side.do_handshake()
                    done += 1
                except ssl.SSLWantReadError:
                    pass
                peer_in.write(out.read())
            if done == 2:
                break
        assert done == 2
        cert = client.getpeercert()
        assert cert is not None and ("DNS", name) in cert["subjectAltName"]


def test_protect_branch_helper_and_facade(ghes: Server, tmp_path: Path) -> None:
    from mockyard.testing.facades import GitHub

    gh = GitHub(ghes.url, GhesAdmin(ghes.url, token=ADMIN_TOKEN))
    gh.protect_branch("acme/app", required_checks=["ci"], required_reviews=1, strict=True)
    with ghes.http(token=ADMIN_TOKEN) as http:
        got = http.get(P).json()
    assert got["required_status_checks"]["strict"] is True
    number, _ = open_pr(ghes, tmp_path)
    refused(merge(ghes, number, BOB_TOKEN), text("reviews_one"))
    approved = gh.review_pr("acme/app", number, token=BOB_TOKEN)
    assert approved["state"] == "APPROVED"
    refused(merge(ghes, number, BOB_TOKEN), 'Required status check "ci" is expected.')
    gh.unprotect_branch("acme/app")
    assert merge(ghes, number, BOB_TOKEN).status_code == 200
    asyncio.run(asyncio.sleep(0))


def test_create_hook_helper(ghes: Server, receiver: Receiver) -> None:
    from mockyard.testing.facades import GitHub

    receiver.clear()
    gh = GitHub(ghes.url, GhesAdmin(ghes.url, token=ADMIN_TOKEN))
    hook = gh.create_hook("acme", url=receiver.url("/ok/helper"), events=["push"])
    assert hook["scope"] == "organization"
    receiver.wait("ping", path="/ok/helper")
    repo_hook = gh.create_hook("acme/app", url=receiver.url("/ok/helper-repo"))
    assert repo_hook["target"] == "acme/app"
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.drain_webhooks(15)
        assert admin.deliveries(event="ping")[-1]["hook_id"] == repo_hook["id"]


@pytest.mark.parametrize("edit, repo, path, want", [
    pytest.param(edit_visible, "app", "README.md", ("100644", "v2\n"), id="visible-file"),
    pytest.param(edit_hidden_dir, "app", ".github/workflows/ci.yml", ("100644", "v2\n"),
                 id="file-under-hidden-folder"),
    pytest.param(edit_dotfile, "app", ".gitignore", ("100644", "v2\n"), id="dotfile-edited"),
    pytest.param(add_dotfile, "app", ".mergify.yml", ("100644", "v2\n"), id="dotfile-added"),
    pytest.param(delete_dotfile, "app", ".gitignore", None, id="dotfile-deleted"),
    pytest.param(edit_dot_github_repo, ".github", "profile/README.md", ("100644", "v2\n"),
                 id="repository-named-dot-github"),
    pytest.param(chmod_x, "app", "run.sh", ("100755", "#!/bin/sh\n"), id="mode-only"),
])
def test_a_seed_edit_is_a_new_baseline_after_the_mirror_and_a_reconcile(
        source: Path, tmp_path: Path, edit, repo: str, path: str, want) -> None:
    share = tmp_path / "share" / "config"

    async def run() -> None:
        sync_config(source, share)
        emu = GhesEmulator(data_dir=tmp_path / "data",
                           sink=ControlRuntime.create().sink("ghes"), config_dir=share)
        await emu.start()
        before = await entry(emu, repo, path)
        assert before != want
        edit(source)
        assert sync_config(source, share)  # the mirror itself sees every one of these edits
        status = await emu.reconcile()
        assert {s["status"] for s in status["sections"].values()} == {"applied"}
        assert await entry(emu, repo, path) == want
        await emu.reset()
        assert await entry(emu, repo, path) == want

    asyncio.run(run())
