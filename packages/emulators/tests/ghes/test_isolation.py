"""Subdomain isolation: routing by Host, the URLs written in both modes, names and leaves."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from mockyard_emulators.ghes.client import GhesAdmin
from mockyard_emulators.ghes.isolation import (
    LABELS,
    REFUSED,
    SERVED,
    split_host,
    subdomain_hostnames,
)
from mockyard_emulators.ghes.rest.render import Urls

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
    from mockyard_emulators.ghes.repos import RepoMeta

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
    from mockyard_emulators.ghes.config import GhesConfig, load_config

    assert GhesConfig().enterprise.subdomain_isolation is False
    path = tmp_path / "ghes.yaml"
    path.write_text("enterprise: {hostname: ghes.corp.test, subdomain_isolation: true}\n")
    assert load_config(path).enterprise.subdomain_isolation is True
