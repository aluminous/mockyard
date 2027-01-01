"""GitHub Apps: JWT, installations, installation tokens for REST and git."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from mockyard_emulators.ghes.client import GhesAdmin
from parity.openapi import validate, validate_error

from .conftest import Server, git


def jwt(iss: int | str, *, iat: float | None = None, exp: float | None = None) -> str:
    now = time.time()

    def b64(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    claims = {"iat": int(now - 30 if iat is None else iat),
              "exp": int(now + 540 if exp is None else exp), "iss": iss}
    return f"{b64({'alg': 'RS256', 'typ': 'JWT'})}.{b64(claims)}.c2ln"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def test_app_endpoints_with_jwt(ghes: Server) -> None:
    h = bearer(jwt(101))
    with httpx.Client(base_url=ghes.url + "/api/v3", headers=h) as http:
        app = validate(http.get("/app"), "apps/get-authenticated")
        assert app["slug"] == "ci-bot" and app["owner"]["login"] == "acme"
        assert app["installations_count"] == 2
        by_slug = validate(http.get("/apps/ci-bot"), "apps/get-by-slug")
        assert by_slug["id"] == 101
        insts = validate(http.get("/app/installations"), "apps/list-installations")
        assert [(i["id"], i["target_type"]) for i in insts] == [(201, "Organization"),
                                                               (204, "User")]
        one = validate(http.get("/app/installations/201"), "apps/get-installation")
        assert one["account"]["login"] == "acme" and one["repository_selection"] == "all"
        assert validate(http.get("/app/installations/999"), "apps/get-installation")[
            "message"] == "Not Found"
        org = validate(http.get("/orgs/acme/installation"), "apps/get-org-installation")
        assert org["id"] == 201
        user = validate(http.get("/users/alice/installation"), "apps/get-user-installation")
        assert user["id"] == 204 and user["repository_selection"] == "selected"
        repo = validate(http.get("/repos/acme/secret/installation"), "apps/get-repo-installation")
        assert repo["id"] == 201
        none = http.get("/users/bob/installation")
        assert none.status_code == 404
        validate_error(none, "apps/get-user-installation")
        cfg = validate(http.get("/app/hook/config"), "apps/get-webhook-config-for-app")
        assert cfg == {"content_type": "json", "insecure_ssl": "0", "url": "",
                       "secret": "********"}
        upd = http.patch("/app/hook/config", json={"url": "http://127.0.0.1:9/hook",
                                                    "content_type": "form"})
        assert validate(upd, "apps/update-webhook-config-for-app")["content_type"] == "form"
    with httpx.Client(base_url=ghes.url + "/api/v3", headers=bearer(jwt(103))) as http:
        ent = validate(http.get("/app"), "apps/get-authenticated")
        assert ent["owner"]["slug"] == "acme-ent" and "login" not in ent["owner"]
        inst = validate(http.get("/app/installations/203"), "apps/get-installation")
        assert inst["target_type"] == "Enterprise" and inst["account"]["slug"] == "acme-ent"
        assert http.get("/repos/alice/notes/installation").json()["id"] == 203


@pytest.mark.parametrize(
    "token, message",
    [
        (jwt(101, exp=time.time() - 10), "'Expiration time' claim ('exp') must be"),
        (jwt(101, iat=time.time() + 600, exp=time.time() + 900), "'Issued at' claim"),
        (jwt(101, iat=time.time() - 30, exp=time.time() + 3600), "too far in the future"),
        (jwt(999), "Integration not found"),
        ("eyJhbGciOiJSUzI1NiJ9.bm90IGpzb24.c2ln", "could not be decoded"),
    ],
)
def test_bad_jwts(ghes: Server, token: str, message: str) -> None:
    r = httpx.get(ghes.api("/app"), headers=bearer(token))
    assert r.status_code == 401 and message in r.json()["message"]


def test_user_token_on_app_endpoint(ghes: Server) -> None:
    with ghes.http() as http:
        r = http.get("/api/v3/app")
        assert r.status_code == 401
        validate_error(r, "apps/get-authenticated")


def test_installation_token_rest_and_git(ghes: Server, tmp_path: Path) -> None:
    h = bearer(jwt("Iv1.0000000000000065"))  # iss as client_id (101)
    r = httpx.post(ghes.api("/app/installations/201/access_tokens"), headers=h, json={})
    tok = validate(r, "apps/create-installation-access-token")
    assert r.status_code == 201 and tok["token"].startswith("ghs_") and len(tok["token"]) == 40
    assert tok["repository_selection"] == "all" and tok["permissions"]["contents"] == "write"
    assert tok["expires_at"].endswith("Z")
    token = tok["token"]
    auth = {"Authorization": f"token {token}"}
    with httpx.Client(base_url=ghes.url + "/api/v3", headers=auth) as http:
        repos = validate(http.get("/installation/repositories"),
                         "apps/list-repos-accessible-to-installation")
        assert {x["full_name"] for x in repos["repositories"]} == {
            "acme/app", "acme/secret", "acme/empty"}
        assert http.get("/repos/acme/secret").status_code == 200
        assert http.get("/repos/alice/notes").status_code == 200  # public: readable
        put = http.put("/repos/alice/notes/contents/x.md", json={"message": "m", "content": ""})
        assert put.status_code == 403 and put.json()["message"] == (
            "Resource not accessible by integration")
        c = http.put("/repos/acme/app/contents/bot.txt",
                     json={"message": "by bot", "content": base64.b64encode(b"b\n").decode()})
        assert c.status_code == 201
        assert c.json()["commit"]["author"]["name"] == "ci-bot[bot]"
        me = http.get("/users/ci-bot[bot]").json()
        assert me["type"] == "Bot" and me["html_url"].endswith("/apps/ci-bot")
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote("acme/secret", user="x-access-token", password=token),
        str(work))
    (work / "bot.md").write_text("bot\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "bot push", cwd=work)
    git("push", "-q", "origin", "HEAD:refs/heads/bot", cwd=work)
    push = ghes.domain_events("push")[-1]
    assert push.actor.kind == "installation" and push.actor.login == "ci-bot[bot]"
    assert push.actor.installation_id == 201
    # revocation
    revoke = httpx.delete(ghes.api("/installation/token"), headers=auth)
    assert validate(revoke, "apps/revoke-installation-access-token") is None
    after = httpx.get(ghes.api("/repos/acme/app"), headers=auth)
    assert after.status_code == 401 and after.json()["message"] == "Bad credentials"
    res = git("ls-remote", ghes.remote("acme/secret", user="x-access-token", password=token),
              check=False)
    assert res.returncode != 0


def test_token_narrowing_and_permissions(ghes: Server, tmp_path: Path) -> None:
    h = bearer(jwt(101))
    url = ghes.api("/app/installations/201/access_tokens")
    narrow = httpx.post(url, headers=h, json={"repositories": ["app"],
                                              "permissions": {"contents": "read"}})
    tok = validate(narrow, "apps/create-installation-access-token")
    assert [x["full_name"] for x in tok["repositories"]] == ["acme/app"]
    assert tok["permissions"] == {"contents": "read"} and tok["repository_selection"] == "selected"
    auth = {"Authorization": f"token {tok['token']}"}
    with httpx.Client(base_url=ghes.url + "/api/v3", headers=auth) as http:
        assert http.get("/repos/acme/secret").status_code == 404
        repos = http.get("/installation/repositories").json()
        assert repos["total_count"] == 1
        put = http.put("/repos/acme/app/contents/x.txt", json={"message": "m", "content": ""})
        assert put.status_code == 403
    work = tmp_path / "w"
    git("clone", "-q", ghes.remote(user="x-access-token", password=tok["token"]), str(work))
    (work / "x").write_text("x")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "x", cwd=work)
    assert git("push", "origin", "HEAD:refs/heads/x", cwd=work, check=False).returncode != 0
    by_id = httpx.post(url, headers=h, json={"repository_ids": [2]}).json()
    assert [x["full_name"] for x in by_id["repositories"]] == ["acme/secret"]
    for body, msg in [
        ({"repositories": ["notes"]}, "There is at least one repository"),
        ({"permissions": {"administration": "write"}}, "The permissions requested"),
        ({"permissions": {"contents": "admin"}}, "The permissions requested"),
    ]:
        bad = httpx.post(url, headers=h, json=body)
        assert validate(bad, "apps/create-installation-access-token")["message"].startswith(msg)
    readonly = httpx.post(ghes.api("/app/installations/202/access_tokens"),
                          headers=bearer(jwt(102)), json={}).json()
    with httpx.Client(base_url=ghes.url + "/api/v3",
                      headers={"Authorization": f"token {readonly['token']}"}) as http:
        assert http.get("/repos/acme/app").status_code == 200
        assert http.get("/repos/acme/secret").status_code == 404  # not selected
        assert http.post("/repos/acme/app/git/refs",
                         json={"ref": "refs/heads/z", "sha": "0" * 40}).status_code == 403


def test_token_expiry(ghes: Server) -> None:
    with GhesAdmin(ghes.url) as admin:
        token = admin.installation_token(101, 201)
    auth = {"Authorization": f"token {token}"}
    assert httpx.get(ghes.api("/repos/acme/secret"), headers=auth).status_code == 200
    apps = ghes.emulator.service.apps
    real = apps.clock
    apps.clock = lambda: real() + 3601
    try:
        r = httpx.get(ghes.api("/repos/acme/secret"), headers=auth)
        assert r.status_code == 401 and r.json()["message"] == "Bad credentials"
        unknown = httpx.get(ghes.api("/repos/acme/app"),
                            headers={"Authorization": "token ghs_" + "x" * 36})
        assert unknown.status_code == 401
    finally:
        apps.clock = real


def test_tokens_cleared_by_reset(ghes: Server) -> None:
    with GhesAdmin(ghes.url) as admin:
        token = admin.installation_token(101, 201)
        admin.reset()
    r = httpx.get(ghes.api("/repos/acme/app"), headers={"Authorization": f"token {token}"})
    assert r.status_code == 401


# ------------------------------------------------------------------------ strict mode

OPENSSL = shutil.which("openssl")


@pytest.mark.skipif(OPENSSL is None, reason="openssl not installed")
def test_strict_mode_verifies_rs256(tmp_path: Path) -> None:
    from mockyard_emulators.core.app import ControlRuntime
    from mockyard_emulators.ghes import GhesEmulator
    from mockyard_emulators.ghes.config import parse_config

    key = tmp_path / "key.pem"
    subprocess.run([OPENSSL or "openssl", "genrsa", "-out", str(key), "2048"], check=True,
                   capture_output=True)
    pub = subprocess.run([OPENSSL or "openssl", "rsa", "-in", str(key), "-pubout"],
                         check=True, capture_output=True, text=True).stdout

    def signed(claims: dict, k: Path = key) -> str:
        def b64(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        signing = (b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "."
                   + b64(json.dumps(claims).encode()))
        sig = subprocess.run([OPENSSL or "openssl", "dgst", "-sha256", "-sign", str(k)],
                             input=signing.encode(), check=True, capture_output=True).stdout
        return f"{signing}.{b64(sig)}"

    other = tmp_path / "other.pem"
    subprocess.run([OPENSSL or "openssl", "genrsa", "-out", str(other), "2048"], check=True,
                   capture_output=True)
    now = int(time.time())
    claims = {"iat": now - 30, "exp": now + 300, "iss": "7"}

    async def run() -> None:
        cfg = parse_config({
            "users": [{"login": "u"}],
            "organizations": [{"login": "o"}],
            "auth": {"strict": True},
            "apps": [{"id": 7, "slug": "s", "owner": "o", "public_key": pub}],
        })
        emu = GhesEmulator(data_dir=tmp_path / "d", sink=ControlRuntime.create().sink("ghes"),
                           config=cfg)
        transport = httpx.ASGITransport(app=emu.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://h") as http:
            ok = await http.get("/api/v3/app", headers=bearer(signed(claims)))
            assert ok.status_code == 200 and ok.json()["slug"] == "s"
            wrong = await http.get("/api/v3/app", headers=bearer(signed(claims, other)))
            assert wrong.status_code == 401
            unsigned = await http.get("/api/v3/app", headers=bearer(jwt(7)))
            assert unsigned.status_code == 401

    asyncio.run(run())
    with pytest.raises(ValueError, match="public_key"):
        parse_config({"organizations": [{"login": "o"}], "auth": {"strict": True},
                      "apps": [{"id": 1, "slug": "a", "owner": "o"}]})


@pytest.mark.skipif(OPENSSL is None, reason="openssl not installed")
def test_rejected_reload_keeps_app_auth(tmp_path: Path) -> None:
    """A reload whose App key file is missing or not a key is rejected, naming the file, and
    App authentication with the previous key keeps working."""
    import yaml

    from mockyard_emulators.core.app import ControlRuntime
    from mockyard_emulators.ghes import GhesEmulator

    key = tmp_path / "key.pem"
    subprocess.run([OPENSSL or "openssl", "genrsa", "-out", str(key), "2048"], check=True,
                   capture_output=True)
    config = tmp_path / "config"
    (config / "ghes" / "keys").mkdir(parents=True)
    pem = config / "ghes" / "keys" / "s.pem"
    subprocess.run([OPENSSL or "openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pem)],
                   check=True, capture_output=True)
    raw = {"users": [{"login": "u"}], "organizations": [{"login": "o"}],
           "auth": {"strict": True},
           "apps": [{"id": 7, "slug": "s", "owner": "o", "public_key": "keys/s.pem"}]}
    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    now = int(time.time())
    signing = (b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "."
               + b64(json.dumps({"iat": now - 30, "exp": now + 300, "iss": "7"}).encode()))
    sig = subprocess.run([OPENSSL or "openssl", "dgst", "-sha256", "-sign", str(key)],
                         input=signing.encode(), check=True, capture_output=True).stdout
    token = f"{signing}.{b64(sig)}"

    async def run() -> None:
        emu = GhesEmulator(data_dir=tmp_path / "d", sink=ControlRuntime.create().sink("ghes"),
                           config_dir=config)
        await emu.start()
        transport = httpx.ASGITransport(app=emu.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://h") as http:
            assert (await http.get("/api/v3/app", headers=bearer(token))).status_code == 200
            good = pem.read_text()
            for change, message in [("garbage", "not a PEM public key"),
                                    ("missing", "cannot be read")]:
                if change == "garbage":
                    pem.write_text("not a key\n")
                else:
                    pem.write_text(good)
                    raw["apps"][0]["public_key"] = "keys/missing.pem"
                    (config / "ghes.yaml").write_text(yaml.safe_dump(raw))
                status = (await emu.reconcile())["sections"]
                error = " ".join(s.get("error") or "" for s in status.values()
                                 if s["status"] == "rejected")
                assert "app s: public_key file" in error and message in error, status
                r = await http.get("/api/v3/app", headers=bearer(token))
                assert r.status_code == 200 and r.json()["slug"] == "s"
                assert emu.service.account("s[bot]") is not None

    asyncio.run(run())
