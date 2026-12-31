"""Subdomain isolation: routing by Host, the URLs written in both modes, names and leaves."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mockyard.ghes.client import GhesAdmin
from mockyard.ghes.isolation import LABELS, REFUSED, SERVED, split_host, subdomain_hostnames
from mockyard.ghes.rest.render import Urls

from .conftest import ADMIN_TOKEN, ALICE_TOKEN, Server

HOST = "ghes.acme.test"


def on(ghes: Server, label: str | None, token: str | None = ALICE_TOKEN) -> httpx.Client:
    """A client whose requests carry ``Host: <label>.ghes.acme.test`` (the hostname itself for
    None): what an application sends once the name resolves to the emulator."""
    http = ghes.http(token=token)
    http.headers["Host"] = f"{label}.{HOST}" if label else HOST
    return http


@pytest.fixture
def isolated(ghes: Server, monkeypatch: pytest.MonkeyPatch) -> Server:
    """The emulator with ``enterprise.subdomain_isolation: true``."""
    monkeypatch.setattr(ghes.emulator.service.config.enterprise, "subdomain_isolation", True)
    return ghes


# ------------------------------------------------------------------------------- names


def test_split_host() -> None:
    assert split_host("api.ghes.acme.test") == ("api", "ghes.acme.test")
    assert split_host("RAW.ghes.acme.test:8443") == ("raw", "ghes.acme.test:8443")
    assert split_host("api.localhost:7301") == ("api", "localhost:7301")
    assert split_host("ghes.acme.test:80") == (None, "ghes.acme.test:80")
    assert split_host("127.0.0.1:7301") == (None, "127.0.0.1:7301")
    assert split_host("[::1]:7301") == (None, "[::1]:7301")
    assert split_host("api") == (None, "api") and split_host("api:80") == (None, "api:80")
    # An enterprise hostname may itself start with one of the labels.
    main = frozenset({"pages.corp.test"})
    assert split_host("pages.corp.test:443", main) == (None, "pages.corp.test:443")
    assert split_host("api.pages.corp.test", main) == ("api", "pages.corp.test")


def test_every_documented_subdomain_is_a_name() -> None:
    """The rows of GitHub's "Enabling subdomain isolation" table (GHES 3.16), the names only
    older releases had (2.9: ``gist-assets``, ``gist-raw``; until 3.6: ``render``), and ``api``."""
    documented = {"docker", "npm", "rubygems", "maven", "nuget", "assets", "avatars",
                  "codeload", "gist", "media", "notebooks", "pages", "raw", "reply", "uploads",
                  "viewscreen", "containers"}
    older = {"gist-assets", "gist-raw", "render"}
    assert set(LABELS) == documented | older | {"api"} and len(LABELS) == len(set(LABELS))
    assert set(SERVED) == {"api", "raw"} and not set(SERVED) & set(REFUSED)
    names = subdomain_hostnames("GHES.Acme.Test.")
    assert names[:2] == ["api.ghes.acme.test", "raw.ghes.acme.test"]
    assert len(names) == 21 and all(n.endswith(".ghes.acme.test") for n in names)


def test_component_and_cluster_claim_the_names(ghes: Server, tmp_path: Path) -> None:
    """What makes the names resolve: the serve component's hostnames (the local proxy port
    and single-port routing go by them) and the cluster plan's (one CoreDNS alias each, in
    the hub and in targets)."""
    from mockyard.cluster import dns
    from mockyard.cluster.emulators import ghes_hostnames, plan
    from mockyard.serve.components import GhesComponent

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


# ----------------------------------------------------------------------------- routing


def test_api_subdomain_serves_rest_without_prefix(ghes: Server, admin: GhesAdmin) -> None:
    admin.commit_files("acme", "app", {"new.txt": "n\n"}, branch="topic")
    n = admin.open_pr("acme", "app", head="topic", title="Topic")["number"]
    with on(ghes, "api") as api, on(ghes, None) as main:
        r = api.get("/repos/acme/app")
        assert r.status_code == 200 and r.json()["full_name"] == "acme/app"
        assert r.headers["x-github-enterprise-version"] == "3.16.0"
        assert api.get("/user").json()["login"] == "alice"
        assert api.get("/").json()["current_user_url"] == f"http://api.{HOST}/user"
        # The prefix belongs to the hostname, not to api.<hostname>.
        missing = api.get("/api/v3/repos/acme/app")
        assert missing.status_code == 404 and missing.json()["message"] == "Not Found"
        # ... where it keeps working.
        assert main.get("/api/v3/repos/acme/app").json()["full_name"] == "acme/app"
        assert main.get("/repos/acme/app").status_code == 404
        # Writes too.
        created = api.post(f"/repos/acme/app/issues/{n}/comments", json={"body": "x"})
        assert created.status_code == 201 and created.json()["body"] == "x"
    with on(ghes, "api", token=None) as anon:
        assert anon.get("/repos/acme/secret").status_code == 404
        assert anon.get("/__ghes/healthz").json()["ok"] is True


def test_api_subdomain_request_is_journalled_like_any_other(ghes: Server) -> None:
    since = ghes.last_seq()
    with on(ghes, "api") as api:
        assert api.get("/repos/acme/app/branches").status_code == 200
    events = ghes.events("ghes.api.request", after=since)
    assert [(e.data["path"], e.data["operation_id"]) for e in events] == [
        ("/repos/acme/app/branches", "repos/list-branches")]


def test_api_subdomain_unimplemented_operation_is_501(ghes: Server) -> None:
    with on(ghes, "api") as api:
        r = api.get("/gists")
    assert r.status_code == 501 and "does not implement" in r.json()["message"]


def test_raw_subdomain_serves_files(ghes: Server) -> None:
    with on(ghes, "raw", token=None) as anon:
        r = anon.get("/acme/app/main/manifests/rollout.yaml")
        assert r.status_code == 200 and "kind: Rollout" in r.text
        assert r.headers["content-type"].startswith("text/plain")
        assert anon.get("/acme/app/develop/README.md").text.startswith("# app")
        assert anon.get("/acme/app/main/missing.txt").status_code == 404
        assert anon.get("/acme/secret/main/SECRET.md").status_code == 404
        assert anon.get("/acme/app").status_code == 404
        # The hostname's path form is not a path of raw.<hostname>.
        assert anon.get("/raw/acme/app/main/README.md").status_code == 404
        # No REST and no git here.
        assert anon.get("/api/v3/repos/acme/app").status_code == 404
    with on(ghes, "raw", token=ADMIN_TOKEN) as http:
        assert http.get("/acme/secret/main/SECRET.md").text == "top secret\n"
    with on(ghes, "raw", token=None) as anon:
        r = anon.get("/acme/secret/main/SECRET.md", params={"token": ADMIN_TOKEN})
        assert r.text == "top secret\n"


@pytest.mark.parametrize("label", sorted(REFUSED))
def test_other_subdomains_are_refused_here(ghes: Server, label: str) -> None:
    since = ghes.last_seq()
    with on(ghes, label) as http:
        r = http.get("/u/1")
        post = http.post("/repos/acme/app/releases/1/assets?name=a.zip", content=b"zip")
    for resp in (r, post):
        assert resp.status_code == 501
        body = resp.json()
        assert f"{label}.{HOST}" in body["message"] and "api, raw" in body["message"]
        assert body["status"] == "501" and "subdomain-isolation" in body["documentation_url"]
    events = ghes.events("ghes.subdomain.unserved", after=since)
    assert [(e.data["subdomain"], e.data["method"], e.data["path"]) for e in events] == [
        (label, "GET", "/u/1"), (label, "POST", "/repos/acme/app/releases/1/assets")]
    # The admin API answers on every name (health probes go by address, not by name).
    with on(ghes, label, token=None) as anon:
        assert anon.get("/__ghes/healthz").status_code == 200


def test_hostname_that_starts_with_a_label_is_the_instance(
        ghes: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghes.emulator.service.config.enterprise, "hostname", "pages.corp.test")
    with ghes.http() as http:
        http.headers["Host"] = "pages.corp.test"
        r = http.get("/api/v3/repos/acme/app")
        assert r.status_code == 200
        assert r.json()["url"] == "http://pages.corp.test/api/v3/repos/acme/app"
        http.headers["Host"] = "api.pages.corp.test"
        assert http.get("/repos/acme/app").json()["html_url"] == "http://pages.corp.test/acme/app"


def test_faults_on_the_api_subdomain_have_the_rest_shape(ghes: Server) -> None:
    with GhesAdmin(ghes.url, token=ADMIN_TOKEN) as admin:
        admin.fault(preset="bad_credentials", path="/repos/{owner}/{repo}")
    with on(ghes, "api") as api:
        r = api.get("/repos/acme/app")
    assert r.status_code == 401
    assert r.json()["message"] == "Bad credentials" and "documentation_url" in r.json()
    assert "x-github-enterprise-version" in r.headers


# -------------------------------------------------------------------------------- URLs


def test_urls_object_in_both_modes() -> None:
    from mockyard.ghes.repos import RepoMeta

    repo = RepoMeta.__new__(RepoMeta)
    repo.owner, repo.name = "acme", "app"
    off = Urls("https://ghes.test", "ghes.test")
    assert off.api == "https://ghes.test/api/v3"
    assert off.raw(repo, "rel/v1", "a b.txt") == "https://ghes.test/raw/acme/app/rel/v1/a%20b.txt"
    assert off.avatar("u", 7) == "https://ghes.test/avatars/u/7"
    iso = Urls("https://ghes.test", "ghes.test", isolated=True)
    assert iso.api == "https://ghes.test/api/v3"
    assert iso.raw(repo, "rel/v1", "a b.txt") == "https://raw.ghes.test/acme/app/rel/v1/a%20b.txt"
    assert iso.avatar("b", 1) == "https://avatars.ghes.test/b/1"
    via_api = Urls("https://ghes.test:8443/mnt", "ghes.test:8443", api_host=True)
    assert via_api.api == "https://api.ghes.test:8443/mnt"
    assert via_api.repo_api(repo) == "https://api.ghes.test:8443/mnt/repos/acme/app"
    assert via_api.repo_web(repo) == "https://ghes.test:8443/mnt/acme/app"


def _urls(ghes: Server, label: str | None) -> dict[str, str]:
    prefix = "" if label == "api" else "/api/v3"
    with on(ghes, label) as http:
        repo = http.get(f"{prefix}/repos/acme/app").json()
        f = http.get(f"{prefix}/repos/acme/app/contents/manifests/rollout.yaml").json()
        page = http.get(f"{prefix}/repos/acme/app/branches", params={"per_page": 1})
    assert page.status_code == 200 and len(page.json()) == 1
    return {
        "url": repo["url"],
        "html_url": repo["html_url"],
        "clone_url": repo["clone_url"],
        "avatar_url": repo["owner"]["avatar_url"],
        "owner_url": repo["owner"]["url"],
        "contents_url": f["url"],
        "download_url": f["download_url"],
        "file_html_url": f["html_url"],
        "next": page.links["next"]["url"],
    }


def test_emitted_urls_without_isolation(ghes: Server) -> None:
    """The default: every URL on the hostname; API URLs in the form the request used."""
    main = _urls(ghes, None)
    assert main == {
        "url": f"http://{HOST}/api/v3/repos/acme/app",
        "html_url": f"http://{HOST}/acme/app",
        "clone_url": f"http://{HOST}/acme/app.git",
        "avatar_url": main["avatar_url"],
        "owner_url": f"http://{HOST}/api/v3/users/acme",
        "contents_url": f"http://{HOST}/api/v3/repos/acme/app/contents/manifests/rollout.yaml"
                        "?ref=main",
        "download_url": f"http://{HOST}/raw/acme/app/main/manifests/rollout.yaml",
        "file_html_url": f"http://{HOST}/acme/app/blob/main/manifests/rollout.yaml",
        "next": f"http://{HOST}/api/v3/repos/acme/app/branches?per_page=1&page=2",
    }
    assert main["avatar_url"].startswith(f"http://{HOST}/avatars/u/")
    api = _urls(ghes, "api")
    assert api == {
        **main,
        "url": f"http://api.{HOST}/repos/acme/app",
        "owner_url": f"http://api.{HOST}/users/acme",
        "contents_url": f"http://api.{HOST}/repos/acme/app/contents/manifests/rollout.yaml"
                        "?ref=main",
        "next": f"http://api.{HOST}/repos/acme/app/branches?per_page=1&page=2",
    }


def test_emitted_urls_with_isolation(isolated: Server) -> None:
    """``subdomain_isolation: true``: raw files and avatars move to their subdomains; the
    rest is as without it."""
    main = _urls(isolated, None)
    assert main["url"] == f"http://{HOST}/api/v3/repos/acme/app"
    assert main["html_url"] == f"http://{HOST}/acme/app"
    assert main["clone_url"] == f"http://{HOST}/acme/app.git"
    assert main["download_url"] == f"http://raw.{HOST}/acme/app/main/manifests/rollout.yaml"
    assert main["avatar_url"].startswith(f"http://avatars.{HOST}/u/")
    assert main["next"] == f"http://{HOST}/api/v3/repos/acme/app/branches?per_page=1&page=2"
    api = _urls(isolated, "api")
    assert api["url"] == f"http://api.{HOST}/repos/acme/app"
    assert api["download_url"] == main["download_url"]
    assert api["avatar_url"] == main["avatar_url"]
    assert api["next"] == f"http://api.{HOST}/repos/acme/app/branches?per_page=1&page=2"


def test_emitted_urls_are_followable(isolated: Server) -> None:
    """Each URL a response carries is answered when sent back with the Host it names."""
    urls = _urls(isolated, "api")
    with isolated.http() as http:
        for key in ("url", "owner_url", "contents_url", "download_url", "next"):
            u = httpx.URL(urls[key])
            r = http.get(u.raw_path.decode(), headers={"Host": u.host})
            assert r.status_code == 200, (key, urls[key])


def test_external_url_and_isolation(isolated: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolated.emulator.service.config, "external_url",
                        "https://github.corp.test")
    with isolated.http() as http:  # Host: 127.0.0.1:<port>
        f = http.get("/api/v3/repos/acme/app/contents/README.md").json()
    assert f["url"].startswith("https://github.corp.test/api/v3/repos/acme/app/contents/")
    assert f["download_url"] == "https://raw.github.corp.test/acme/app/main/README.md"
    with on(isolated, "api") as api:
        assert api.get("/repos/acme/app").json()["url"] == \
            "https://api.github.corp.test/repos/acme/app"


def test_webhook_payload_urls_follow_the_setting(isolated: Server) -> None:
    r = isolated.emulator.service.webhooks.renderer()
    assert r.u.isolated and r.u.api == f"http://{HOST}/api/v3"
    assert r.u.avatar("u", 3) == f"http://avatars.{HOST}/u/3"


def test_config_setting_defaults_off(tmp_path: Path) -> None:
    from mockyard.ghes.config import GhesConfig, load_config

    assert GhesConfig().enterprise.subdomain_isolation is False
    path = tmp_path / "ghes.yaml"
    path.write_text("enterprise: {hostname: ghes.corp.test, subdomain_isolation: true}\n")
    assert load_config(path).enterprise.subdomain_isolation is True
