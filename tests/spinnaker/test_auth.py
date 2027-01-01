"""Opt-in Gate authentication and Fiat-like authorization (``config/spinnaker/auth.yaml``):
answers per upstream source, execution identity, deploy-stage account checks, judgment roles,
diagnosability, and the x509 API port over a real TLS socket."""

from __future__ import annotations

import asyncio
import json
import shutil
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from mockyard.spinnaker import x509
from mockyard.spinnaker.auth import (
    AuthConfig,
    AuthUser,
    ServiceAccount,
    X509Settings,
    run_as_identity,
    start_listener,
    stop_listener,
)
from mockyard.spinnaker.config import ConfigError, Seeds, SpinnakerConfig
from parity.sink import GoldenSink

from .harness import Harness, golden_config, running

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

CHECKOUT = {"READ": ["devs", "deployers"], "EXECUTE": ["deployers"], "WRITE": ["deployers"]}
USERS = {"admin": ["admins"], "dev": ["devs"], "deployer": ["deployers"], "outsider": [],
         "runner": ["deployers", "releasers"]}


def auth_config(**kw: Any) -> AuthConfig:
    base: dict[str, Any] = dict(
        enabled=True, basic=True, admin_roles=["admins"],
        users=[AuthUser(n, f"{n}-pw", r) for n, r in USERS.items()],
        service_accounts=[ServiceAccount("bot", ["deployers"]),
                          ServiceAccount("relbot", ["releasers", "deployers"]),
                          ServiceAccount("devbot", ["devs"])],
        accounts={"target-a": {"READ": ["devs", "deployers"], "WRITE": ["deployers"]},
                  "target-b": {"WRITE": ["admins"]}})
    base.update(kw)
    return AuthConfig(**base)


@contextmanager
def emulator(auth: AuthConfig | None) -> Iterator[Harness]:
    with GoldenSink(0.0, hold_at=20.0) as sink:
        cfg = golden_config(sink.url, scale=0.01, echo=False)
        cfg.seeds = Seeds(applications=[{"name": "checkout", "permissions": CHECKOUT},
                                        {"name": "open"},
                                        {"name": "legacy", "permissions": {"READ": ["devs"]}}])
        cfg.auth = auth
        with running(cfg, sink=sink) as h:
            yield h


@pytest.fixture
def h() -> Iterator[Harness]:
    with emulator(auth_config()) as harness:
        harness.gate.auth = ("admin", "admin-pw")
        yield harness


def client(h: Harness, user: str | None = None) -> httpx.Client:
    return httpx.Client(base_url=h.url, timeout=30, follow_redirects=False,
                        auth=(user, f"{user}-pw") if user else None)


def wait_pipeline(name: str, app: str = "checkout", **kw: Any) -> dict[str, Any]:
    return {"application": app, "name": name,
            "stages": [{"refId": "1", "requisiteStageRefIds": [], "type": "wait",
                        "name": "W", "waitTime": 30}], **kw}


def denied_body(resp: httpx.Response) -> dict[str, Any]:
    body = resp.json()
    assert set(body) >= {"timestamp", "status", "error", "message"}
    return dict(body)


# ------------------------------------------------------------------------------- config


def test_auth_yaml_loads_and_rejects_mistakes(tmp_path: Path) -> None:
    root = tmp_path / "spinnaker"
    root.mkdir()
    assert SpinnakerConfig.load(tmp_path).auth.enabled is False  # no auth.yaml: off
    (root / "auth.yaml").write_text(
        "basic: true\nx509: {port: 0, role_oid: 1.2.3.4, required_roles: [ops]}\n"
        "admin_roles: [admins]\n"
        "users: [{name: alice, password: pw, roles: [devs]}, {name: bot@acme.test}]\n"
        "service_accounts: [{name: deploy-bot, memberOf: [deployers]}]\n"
        "accounts: {target-a: {WRITE: [deployers]}}\n")
    auth = SpinnakerConfig.load(tmp_path).auth
    assert (auth.enabled, auth.basic, auth.fiat) == (True, True, True)
    assert auth.x509.dir == root / "x509" and auth.x509.role_oid == "1.2.3.4"
    assert auth.user("ALICE").password == "pw" and auth.user("bot@acme.test").password is None
    assert auth.service_account("deploy-bot").member_of == ["deployers"]
    for text, error in [("basic: true\nusers: [{name: a, pasword: x}]\n", "pasword"),
                        ("enabled: true\n", "at least one of basic or x509"),
                        ("basic: true\naccounts: {a: {EXECUTE: [x]}}\n", "EXECUTE"),
                        ("basic: true\nfoo: 1\n", "foo")]:
        (root / "auth.yaml").write_text(text)
        with pytest.raises(ConfigError, match=error):
            SpinnakerConfig.load(tmp_path)
    (root / "auth.yaml").write_text("enabled: false\nbasic: true\n")
    assert SpinnakerConfig.load(tmp_path).auth.enabled is False


@pytest.mark.parametrize("text", ["x509: {}\n", "x509:\n", "x509: true\n",
                                  "basic: true\nx509: {}\n"])
def test_an_empty_x509_section_means_the_defaults(tmp_path: Path, text: str) -> None:
    """shipwatch bug 2 / promoter N2: ``x509: {}`` silently turned x509 off."""
    root = tmp_path / "spinnaker"
    root.mkdir()
    (root / "auth.yaml").write_text(text)
    auth = SpinnakerConfig.load(tmp_path).auth
    assert auth.x509 is not None and auth.x509.port == 8085
    assert auth.x509.dir == root / "x509"
    (root / "auth.yaml").write_text("basic: true\nx509: false\n")
    assert SpinnakerConfig.load(tmp_path).auth.x509 is None


def test_auth_off_is_unchanged() -> None:
    """No auth.yaml: anonymous everywhere (features/auth/anonymous), admin unaffected."""
    with emulator(None) as h:
        user = h.gate.get("/auth/user").json()
        assert (user["username"], user["roles"], user["enabled"]) == ("anonymous", [], True)
        h.emu.config.credentials_visible = True  # features/auth/anonymous/03-credentials.json
        assert h.gate.get("/credentials").json() == [
            {"name": n, "type": "kubernetes", "requiredGroupMembership": [], "permissions": {},
             "authorized": True} for n in ("target-b", "target-a")]
        assert h.gate.get("/applications/checkout").status_code == 200
        h.save_pipeline(wait_pipeline("p"))
        eid = h.trigger("checkout", "p", {"type": "manual"})
        ex = h.gate.get(f"/pipelines/{eid}").json()
        assert ex["trigger"]["user"] == "anonymous"
        assert ex["authentication"] == {"user": "anonymous",
                                        "allowedAccounts": ["target-b", "target-a"]}
        cfg = h.gate.get("/applications/checkout/pipelineConfigs/p").json()
        assert cfg["lastModifiedBy"] == "anonymous"
        assert h.gate.get("/__spinnaker/auth").json()["enabled"] is False


# ------------------------------------------------------------------------ authentication


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
def test_basic_unauthenticated_redirects_to_login_for_every_method(h: Harness,
                                                                   method: str) -> None:
    """gate-basic: LoginUrlAuthenticationEntryPoint("/login") for httpBasic and formLogin."""
    with client(h) as anon:
        for headers in ({}, {"Accept": "application/json"},
                        {"X-Requested-With": "XMLHttpRequest"}):
            resp = anon.request(method, "/pipelines/whatever/x", headers=headers)
            assert resp.status_code == 302, resp.text
            assert resp.headers["location"] == f"{h.url}/login"
            assert resp.content == b""
            assert "no credentials" in resp.headers["x-mockyard-auth"]
            assert resp.headers["x-frame-options"] == "DENY"  # Gate's headers still there
    with client(h, "dev") as dev, httpx.Client(base_url=h.url, auth=("dev", "nope")) as bad:
        assert dev.get("/applications/open").status_code == 200
        resp = bad.get("/applications/open")
        assert resp.status_code == 302 and "bad Basic credentials" in \
            resp.headers["x-mockyard-auth"]


def test_permit_all_paths_and_auth_user(h: Harness) -> None:
    with client(h) as anon:
        resp = anon.get("/auth/user")  # permitAll; the controller returns null
        assert resp.status_code == 200 and resp.content == b""
        assert "content-type" not in resp.headers
        assert anon.get("/auth/loggedOut").status_code == 200
        assert anon.options("/applications").status_code != 302
    with client(h, "deployer") as dep:
        user = dep.get("/auth/user").json()
        assert list(user) == ["email", "username", "firstName", "lastName", "roles",
                              "allowedAccounts", "enabled", "accountNonExpired",
                              "credentialsNonExpired", "accountNonLocked", "authorities"]
        assert user["username"] == user["email"] == "deployer"
        assert user["roles"] == ["deployers"]
        assert user["authorities"] == [{"authority": "deployers"}]
        assert user["allowedAccounts"] == ["target-a"]  # accounts with WRITE
        assert dep.get("/auth/user/serviceAccounts").json() == ["bot"]
        assert dep.get("/auth/user/serviceAccounts",
                       params={"application": "legacy"}).json() == []
    with client(h, "outsider") as out:
        assert out.get("/auth/user").json()["roles"] == ["USER"]  # no Fiat roles
        assert out.get("/auth/user").json()["allowedAccounts"] == []


def test_form_login_session_cookie_and_logout(h: Harness) -> None:
    with client(h) as anon:
        assert "<form" in anon.get("/login").text
        bad = anon.post("/login", data={"username": "dev", "password": "x"})
        assert bad.status_code == 302 and bad.headers["location"] == f"{h.url}/login?error"
        ok = anon.post("/login", data={"username": "dev", "password": "dev-pw"})
        assert ok.status_code == 302 and ok.headers["location"] == f"{h.url}/"
        cookie = ok.headers["set-cookie"]
        assert cookie.startswith("SESSION=") and "HttpOnly" in cookie
        sid = cookie.split(";")[0].split("=", 1)[1]
        with httpx.Client(base_url=h.url, cookies={"SESSION": sid}) as sess:
            assert sess.get("/auth/user").json()["username"] == "dev"
            out = sess.get("/auth/logout")
            assert out.status_code == 302 and out.headers["location"].endswith(
                "/auth/loggedOut")
            assert sess.get("/applications/open").status_code == 302


# ------------------------------------------------------------------------- authorization


def test_application_read(h: Harness) -> None:
    with client(h, "outsider") as out, client(h, "dev") as dev:
        resp = out.get("/applications/checkout")
        body = denied_body(resp)
        assert resp.status_code == 403 and body["message"] == "403 " and \
            body["error"] == "Forbidden"
        assert body["url"].endswith("/v2/applications/checkout")
        assert json.loads(body["body"])["message"] == "Access is denied"
        assert "READ on application checkout" in resp.headers["x-mockyard-auth"]
        assert dev.get("/applications/checkout").status_code == 200
        assert out.get("/applications/nope").status_code == 404  # Front50's 404 first
        names = [a["name"] for a in out.get("/applications").json()]
        assert names == ["open"]  # @PostFilter READ
        assert [a["name"] for a in dev.get("/applications").json()] == \
            ["checkout", "legacy", "open"]
        assert out.get("/applications/checkout/pipelineConfigs").status_code == 403
        assert out.get("/applications/checkout/pipelines").status_code == 403


def test_identity_of_a_trigger_that_runs_as_a_service_account(h: Harness) -> None:
    identity = run_as_identity(h.emu, {"type": "cron", "runAsUser": "bot"})
    assert identity is not None
    assert (identity.user, identity.allowed_accounts) == ("bot", ["target-a"])
    assert run_as_identity(h.emu, {"type": "cron"}) is None


def test_pipeline_save_write_and_run_as_user(h: Harness) -> None:
    with client(h, "dev") as dev, client(h, "deployer") as dep, \
            client(h, "runner") as runner:
        resp = dev.post("/pipelines", json=wait_pipeline("p"))
        assert resp.status_code == 400 and denied_body(resp)["message"] == "Access is denied"
        assert "WRITE on application checkout" in resp.headers["x-mockyard-auth"]
        assert dep.post("/pipelines", json=wait_pipeline("p")).status_code == 200
        # runAsUser: the user needs every memberOf role of the service account ...
        sa = wait_pipeline("q", triggers=[{"type": "webhook", "runAsUser": "relbot"}])
        resp = dep.post("/pipelines", json=sa)
        assert resp.status_code == 400 and "may not use it" in resp.headers["x-mockyard-auth"]
        assert runner.post("/pipelines", json=sa).status_code == 200
        # ... and the service account EXECUTE on the application
        dev_sa = wait_pipeline("r", triggers=[{"type": "cron", "runAsUser": "devbot"}])
        resp = h.gate.post("/pipelines", json=dev_sa)  # admin may use any service account
        assert resp.status_code == 400
        assert "devbot may not EXECUTE" in resp.headers["x-mockyard-auth"]
        unknown = wait_pipeline("s", triggers=[{"type": "cron", "runAsUser": "ghost"}])
        assert dep.post("/pipelines", json=unknown).status_code == 400
        # an application Fiat does not know: nothing is granted
        assert dep.post("/pipelines", json=wait_pipeline("t", app="newapp")).status_code == 400
        assert h.gate.post("/pipelines", json=wait_pipeline("t", app="newapp")).status_code \
            == 200  # admin
        cfg = h.gate.get("/applications/checkout/pipelineConfigs/p").json()
        assert cfg["lastModifiedBy"] == "deployer"
        assert dev.delete("/pipelines/checkout/p").status_code == 403


def test_triggers_read_execute(h: Harness) -> None:
    h.save_pipeline(wait_pipeline("p"))
    with client(h, "outsider") as out, client(h, "dev") as dev, \
            client(h, "deployer") as dep:
        resp = out.post("/pipelines/checkout/p", json={"type": "manual"})
        assert resp.status_code == 400 and denied_body(resp)["message"] == "403 "
        # Gate 1.21.0 checks no EXECUTE on the direct trigger: READ is enough
        resp = dev.post("/pipelines/checkout/p", json={"type": "manual"})
        assert resp.status_code == 202, resp.text
        resp = dev.post("/pipelines/v2/checkout/p", json={})
        assert resp.status_code == 403 and denied_body(resp)["message"] == "Access is denied"
        assert "EXECUTE on application checkout" in resp.headers["x-mockyard-auth"]
        resp = dep.post("/pipelines/v2/checkout/p", json={})
        assert resp.status_code == 202, resp.text
        eid = resp.json()["ref"].rsplit("/", 1)[-1]
        resp = out.get(f"/pipelines/{eid}")  # Orca's 403 swallowed by Gate's controller
        assert resp.status_code == 200 and resp.content == b""
        resp = dev.put(f"/pipelines/{eid}/cancel")
        assert resp.status_code == 403 and denied_body(resp)["url"].endswith(
            f"/pipelines/{eid}/cancel?force=false")
        stage = dep.get(f"/pipelines/{eid}").json()["stages"][0]["id"]
        resp = dev.patch(f"/pipelines/{eid}/stages/{stage}", json={"skipRemainingWait": True})
        assert resp.status_code == 403
        assert out.put("/pipelines/01UNKNOWN/cancel").status_code == 404
        assert dep.put(f"/pipelines/{eid}/cancel").status_code == 200
        ex = h.finish(eid)
        assert ex["canceledBy"] == "deployer"


def test_execution_records_the_caller(h: Harness) -> None:
    h.save_pipeline(wait_pipeline("p", app="open"))
    with client(h, "deployer") as dep:
        eid = dep.post("/pipelines/open/p", json={"type": "manual"}).json()["ref"][11:]
        ex = dep.get(f"/pipelines/{eid}").json()
        assert ex["trigger"]["user"] == "deployer"
        assert ex["authentication"] == {"user": "deployer", "allowedAccounts": ["target-a"]}
        # PipelineController keeps a user given in the body (trigger.user ?: spinnakerUser);
        # the execution still runs as the caller
        eid2 = dep.post("/pipelines/open/p", json={"user": "alice"}).json()["ref"][11:]
        ex2 = dep.get(f"/pipelines/{eid2}").json()
        assert ex2["trigger"]["user"] == "alice" and ex2["authentication"]["user"] == "deployer"
        stage = ex["stages"][0]["id"]
        ex = dep.patch(f"/pipelines/{eid}/stages/{stage}",
                       json={"skipRemainingWait": True}).json()
        assert ex["stages"][0]["context"]["lastModifiedBy"] == "deployer"
        assert ex["stages"][0]["lastModified"]["user"] == "deployer"
    h.gate.put(f"/pipelines/{eid2}/cancel")
    h.finish(eid)


def deploy_pipeline(name: str, account: str) -> dict[str, Any]:
    return {"application": "open", "name": name, "stages": [{
        "refId": "1", "requisiteStageRefIds": [], "type": "deployManifest", "name": "Deploy",
        "account": account, "cloudProvider": "kubernetes", "source": "text",
        "moniker": {"app": "open"}, "manifests": [{
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "c", "namespace": "default"}, "data": {"a": "b"}}]}]}


def test_deploy_stage_needs_account_write(h: Harness) -> None:
    """Clouddriver DescriptionAuthorizerService: the trigger is accepted, the deploy stage
    fails with ``Access denied to account <name>`` (Validation Failed, 400)."""
    h.save_pipeline(deploy_pipeline("d", "target-b"))
    with client(h, "deployer") as dep:
        resp = dep.post("/pipelines/open/d", json={"type": "manual"})
        assert resp.status_code == 202
        ex = h.finish(resp.json()["ref"][11:])
    stage = ex["stages"][0]
    assert ex["status"] == "TERMINAL" and stage["status"] == "TERMINAL"
    details = stage["context"]["exception"]["details"]
    assert details["errors"] == ["Access denied to account target-b"]
    assert json.loads(details["responseBody"])["message"] == "Validation Failed"
    assert [t["status"] for t in stage["tasks"]][:2] == ["SUCCEEDED", "TERMINAL"]
    denial = h.gate.get("/__spinnaker/auth/denials").json()["denials"][-1]
    assert denial["user"] == "deployer" and denial["required"] == "WRITE on account target-b"
    assert denial["execution"] == ex["id"]
    # the admin may deploy anywhere
    eid = h.trigger("open", "d", {"type": "manual"})
    assert h.finish(eid)["status"] == "SUCCEEDED"


def test_judgment_roles(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    h.save_pipeline({"application": "open", "name": "j", "stages": [{
        "refId": "1", "requisiteStageRefIds": [], "type": "manualJudgment", "name": "Approve",
        "requiredJudgmentRoles": ["releasers"]}]})
    eid = h.trigger("open", "j", {"type": "manual"})
    dep = Spinnaker(h.url, auth=("deployer", "deployer-pw"))
    dep.wait_for_judgment(eid, "Approve")
    dep.judge(eid, "Approve", "continue")
    waiting = dep.wait_for_judgment(eid, "Approve")  # ignored: still RUNNING, status reset
    h.wait(lambda: dep.execution(eid).stage("Approve")["context"].get("judgmentStatus") == "",
           "judgment reset")
    assert waiting["status"] == "RUNNING"
    assert dep.auth_denials()[-1]["upstream"] == "Orca ManualJudgmentAuthorization.isAuthorized"
    Spinnaker(h.url, auth=("runner", "runner-pw")).judge(eid, "Approve", "continue")
    assert h.finish(eid)["status"] == "SUCCEEDED"


def test_pipeline_stage_child_runs_as_parent(h: Harness) -> None:
    h.save_pipeline(wait_pipeline("child", app="open"))
    child_id = h.gate.get("/applications/open/pipelineConfigs/child").json()["id"]
    h.save_pipeline({"application": "open", "name": "parent", "stages": [{
        "refId": "1", "requisiteStageRefIds": [], "type": "pipeline", "name": "Run",
        "application": "open", "pipeline": child_id, "waitForCompletion": False}]})
    with client(h, "deployer") as dep:
        eid = dep.post("/pipelines/open/parent", json={}).json()["ref"][11:]
    parent = h.finish(eid)
    child = h.gate.get(f"/pipelines/{parent['stages'][0]['context']['executionId']}").json()
    assert child["authentication"] == {"user": "deployer", "allowedAccounts": ["target-a"]}
    assert child["trigger"]["user"] == "deployer"
    h.gate.put(f"/pipelines/{child['id']}/cancel")


def test_whoami_and_state(h: Harness) -> None:
    from mockyard.testing.facades import Spinnaker

    spin = Spinnaker(h.url)
    me = spin.whoami("dev")
    assert me["roles"] == ["devs"] and me["admin"] is False
    assert me["applications"] == {"checkout": ["READ"], "legacy": ["READ", "EXECUTE"],
                                  "open": ["READ", "WRITE", "EXECUTE"]}
    assert me["accounts"] == {"target-a": ["READ"], "target-b": []}
    assert spin.whoami("bot")["kind"] == "serviceAccount"
    assert spin.whoami("bot")["roles"] == ["deployers"]
    with client(h, "dev") as dev:
        dev.post("/pipelines/v2/checkout/x", json={})
    h.runtime.sink("t").flush(5)
    denial = spin.auth_denials()[-1]
    assert denial["user"] == "dev" and denial["required"] == "EXECUTE on application checkout"
    assert denial["roles"] == ["devs"] and denial["answer"] == 403
    store = h.runtime.store
    h.emu.sink.flush(5)
    n = denial["n"]
    assert store.get(f"spinnaker/auth/denials/{n}").state["reason"] == denial["reason"]
    assert store.get("spinnaker/auth/users/dev").state["authenticatedBy"] == "basic"
    h.reset()
    assert spin.auth_denials() == []


def test_fiat_off_authenticates_only() -> None:
    with emulator(auth_config(fiat=False)) as h, client(h, "outsider") as out:
        assert out.get("/applications/checkout").status_code == 200
        assert out.post("/pipelines", json=wait_pipeline("p")).status_code == 200
        assert out.get("/auth/user").json()["allowedAccounts"] == ["target-b", "target-a"]
        with client(h) as anon:
            assert anon.get("/applications").status_code == 302


# --------------------------------------------------------------------------- x509 port


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl")
    root = tmp_path_factory.mktemp("x509")
    ca = x509.init_ca(root / "ca")
    other = x509.init_ca(root / "other-ca")
    out = root / "out"
    return {
        "dir": root / "ca", "ca": ca[x509.CA_CERT],
        "promoter": x509.issue(root / "ca", "promoter@acme.test", out,
                               roles=["Deployers", "ops"]),
        "cn": x509.issue(root / "ca", "jenkins", out),
        "stranger": x509.issue(root / "other-ca", "evil@acme.test", root / "evil"),
        "other_ca": other[x509.CA_CERT],
    }


@contextmanager
def x509_gate(certs: dict[str, Any], **kw: Any) -> Iterator[tuple[Harness, str]]:
    auth = auth_config(basic=kw.pop("basic", False), x509=X509Settings(
        port=0, dir=certs["dir"], role_oid=x509.DEFAULT_ROLE_OID, **kw))
    with emulator(auth) as h:
        h.gate.auth = ("admin", "admin-pw")
        loop = asyncio.new_event_loop()
        url = loop.run_until_complete(start_listener(h.emu))
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            yield h, url
        finally:
            asyncio.run_coroutine_threadsafe(stop_listener(h.emu), loop).result(10)
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)


@needs_openssl
def test_x509_handshake_requires_a_client_certificate(certs: dict[str, Any]) -> None:
    with x509_gate(certs) as (h, url):
        promoter: x509.ClientCert = certs["promoter"]
        # the certificate really is required: no cert, or one from another CA, fails in the
        # TLS handshake (clientAuth NEED), before any HTTP
        no_cert = ssl.create_default_context(cafile=str(certs["ca"]))
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"{url}/auth/user", verify=no_cert)
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"{url}/auth/user", verify=certs["stranger"].ssl_context())
        # httpx 0.28 drops ``cert=`` when ``verify`` is a path (promoter NEEDS.md #11): the
        # emulator rejects that client exactly like a real Gate would
        with pytest.warns(DeprecationWarning):
            buggy = httpx.Client(verify=str(certs["ca"]),
                                 cert=(str(promoter.cert), str(promoter.key)))
        with buggy, pytest.raises(httpx.ConnectError):
            buggy.get(f"{url}/auth/user")
        # shipit F9: those handshakes leave a denial record (and a log line)
        reasons = [d["reason"] for d in h.gate.get("/__spinnaker/auth/denials").json()[
            "denials"] if d["request"] == "TLS handshake"]
        assert reasons.count("TLS handshake without a client certificate") == 2, reasons
        assert any("does not trust the server certificate" in r for r in reasons), reasons
        resp = httpx.get(f"{url}/auth/user", verify=promoter.ssl_context())
        user = resp.json()
        # identity: the e-mail SAN; roles: the e-mail plus the role OID's lines, lowercase
        assert user["username"] == user["email"] == "promoter@acme.test"
        assert user["roles"] == ["deployers", "ops", "promoter@acme.test"]
        assert user["allowedAccounts"] == ["target-a"]
        resp = httpx.post(f"{url}/pipelines/v2/checkout/nope", json={},
                          verify=promoter.ssl_context())
        assert resp.status_code == 404  # authorized (EXECUTE via the cert's role); no config
        cn = httpx.get(f"{url}/auth/user", verify=certs["cn"].ssl_context()).json()
        assert cn["username"] == "jenkins" and cn["roles"] == ["jenkins"]
        # the main port with x509 only: Http403ForbiddenEntryPoint
        resp = httpx.get(f"{h.url}/applications")
        assert resp.status_code == 403 and resp.json()["message"] == "Access Denied"
        assert url in resp.headers["x-mockyard-auth"]
        assert httpx.get(f"{h.url}/auth/user").content == b""  # permitAll
        assert h.gate.get("/__spinnaker/auth").json()["x509"]["url"] == url


@needs_openssl
def test_x509_runs_executions_as_the_certificate_user(certs: dict[str, Any]) -> None:
    with x509_gate(certs, basic=True) as (h, url):
        h.save_pipeline(deploy_pipeline("d", "target-a"))
        promoter = certs["promoter"].ssl_context()
        resp = httpx.post(f"{url}/pipelines/open/d", json={"type": "manual"}, verify=promoter)
        assert resp.status_code == 202
        ex = h.finish(resp.json()["ref"][11:])
        assert ex["status"] == "SUCCEEDED"  # WRITE on target-a through the cert's role
        assert ex["authentication"]["user"] == "promoter@acme.test"
        assert ex["trigger"]["user"] == "promoter@acme.test"
        # basic and x509 together: the main port answers the basic way, the API port x509
        assert httpx.get(f"{h.url}/applications").status_code == 302


@needs_openssl
def test_facade_speaks_x509(certs: dict[str, Any], tmp_path: Path) -> None:
    """promoter N3: with x509-only auth every ``yard.spinnaker`` helper failed (403). With a
    client certificate the facade calls Gate on the x509 port and the admin API on the plain
    one."""
    from mockyard.testing.facades import Spinnaker, SpinnakerError

    with x509_gate(certs) as (h, url):
        plain = Spinnaker(h.url)
        with pytest.raises(SpinnakerError, match="403"):
            plain.executions("open", pipeline="d")
        spin = plain.as_cert(certs["promoter"])
        assert spin.x509_url == url
        spin.save_pipeline(deploy_pipeline("d", "target-a"))
        ex = spin.trigger("open", "d", {})
        assert ex.wait().status == "SUCCEEDED"
        assert ex.data["authentication"]["user"] == "promoter@acme.test"
        assert [e.data["id"] for e in spin.executions("open", pipeline="d")] == [ex.data["id"]]
        assert spin.whoami("promoter@acme.test")["roles"]  # admin path, plain port
        # the files of `x509 issue`, or a folder as the environment writes them
        folder = tmp_path / "ns.secret"
        folder.mkdir()
        p: x509.ClientCert = certs["promoter"]
        for src, name in ((p.cert, "client.pem"), (p.key, "client-key.pem"),
                          (p.ca, "ca.pem")):
            (folder / name).write_bytes(src.read_bytes())
        assert plain.as_cert(folder, url=url).executions("open", pipeline="d")
        assert plain.as_cert(p.cert, p.key, p.ca).executions("open", pipeline="d")
        spin.close()
        plain.close()


@needs_openssl
def test_x509_required_roles(certs: dict[str, Any]) -> None:
    with x509_gate(certs, required_roles=["ops"]) as (h, url):
        assert httpx.get(f"{url}/applications", verify=certs["promoter"].ssl_context()) \
            .status_code == 200
        resp = httpx.get(f"{url}/applications", verify=certs["cn"].ssl_context())
        assert resp.status_code == 403 and resp.json()["message"] == "Access Denied"
        assert "required roles" in resp.headers["x-mockyard-auth"]


@needs_openssl
def test_serve_component_starts_the_x509_port(tmp_path: Path) -> None:
    """``mockyard serve spinnaker``: auth.yaml in the config folder opens the API port."""
    from mockyard.runtime.app import ControlRuntime
    from mockyard.serve.components import ComponentContext, component_spec

    root = tmp_path / "config" / "spinnaker"
    x509.init_ca(root / "x509")
    (root / "auth.yaml").write_text("x509: {port: 0}\nusers: [{name: bot@acme.test, "
                                    "roles: [deployers]}]\n")
    client_cert = x509.issue(root / "x509", "bot@acme.test", tmp_path / "out")
    runtime = ControlRuntime.create()
    ctx = ComponentContext(name="spinnaker", sink=runtime.sink("spinnaker"),
                           data_dir=tmp_path / "data", config_dir=tmp_path / "config",
                           config_poll=None)

    async def scenario() -> None:
        comp = component_spec("spinnaker").build(ctx)
        await comp.start()
        url = comp.emulator.config.auth and (await start_listener(comp.emulator))
        async with httpx.AsyncClient(verify=client_cert.ssl_context()) as c:
            user = (await c.get(f"{url}/auth/user")).json()
        assert user["username"] == "bot@acme.test" and "deployers" in user["roles"]
        await comp.stop()
        with pytest.raises(httpx.ConnectError):
            async with httpx.AsyncClient(verify=client_cert.ssl_context()) as c:
                await c.get(f"{url}/auth/user")

    asyncio.run(scenario())


@needs_openssl
def test_config_reload_starts_rebinds_and_stops_the_x509_port(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A config change (``mockyard config push``, an edit under ``serve``) takes the x509
    listener along: started, rebound for new certificates, stopped; the hub's advertised but
    unserved port is a warning (shipwatch bug 2, promoter N2)."""
    from mockyard.runtime.app import ControlRuntime
    from mockyard.serve.components import ComponentContext, component_spec

    monkeypatch.setenv(x509.HOST_ENV, "127.0.0.1")  # as in the hub's emulator Pod
    root = tmp_path / "config" / "spinnaker"
    x509.init_ca(root / "x509")
    users = "users: [{name: bot@acme.test, roles: [deployers]}]\n"
    (root / "auth.yaml").write_text("basic: true\n" + users)
    client_cert = x509.issue(root / "x509", "bot@acme.test", tmp_path / "out")
    runtime = ControlRuntime.create()
    ctx = ComponentContext(name="spinnaker", sink=runtime.sink("spinnaker"),
                           data_dir=tmp_path / "data", config_dir=tmp_path / "config",
                           config_poll=None)

    async def admin(comp: Any) -> dict[str, Any]:
        from mockyard.spinnaker.auth import admin_answer

        return dict(json.loads(admin_answer(comp.emulator, "/__spinnaker/auth").body))

    async def user(url: str, cert: x509.ClientCert) -> str:
        async with httpx.AsyncClient(verify=cert.ssl_context()) as c:
            return str((await c.get(f"{url}/auth/user")).json()["username"])

    async def scenario() -> None:
        comp = component_spec("spinnaker").build(ctx)
        await comp.start()
        try:
            view = await admin(comp)
            assert view["x509"] is None and "advertises port 8085" in view["warnings"][0]
            assert "advertises" in comp.health()["warnings"][0]
            (root / "auth.yaml").write_text("basic: true\nx509: {port: 0}\n" + users)
            status = await comp.reconcile()
            assert status["sections"]["spinnaker"]["status"] == "applied", status
            view = await admin(comp)
            url = view["x509"]["url"]
            assert view["x509"]["listening"] and not view["warnings"]
            assert await user(url, client_cert) == "bot@acme.test"
            # new certificates (x509 init again): the listener is rebound with them
            shutil.rmtree(root / "x509")
            x509.init_ca(root / "x509")
            fresh = x509.issue(root / "x509", "bot@acme.test", tmp_path / "out2")
            await comp.reconcile()
            url = (await admin(comp))["x509"]["url"]
            assert await user(url, fresh) == "bot@acme.test"
            # x509 removed: stopped
            (root / "auth.yaml").write_text("basic: true\n" + users)
            await comp.reconcile()
            with pytest.raises(httpx.ConnectError):
                await user(url, fresh)
            # a listener that cannot start after a reload is an error in the views
            (root / "auth.yaml").write_text("basic: true\nx509: {port: 0, dir: nowhere}\n")
            await comp.reconcile()
            view = await admin(comp)
            assert view["x509"]["listening"] is False and "missing" in view["x509"]["error"]
            assert "not listening" in comp.health()["warnings"][0]
        finally:
            await comp.stop()

    asyncio.run(scenario())


@needs_openssl
def test_x509_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from mockyard.spinnaker.cli import main

    (tmp_path / "spinnaker").mkdir()
    assert main(["x509", "init", "--config", str(tmp_path)]) == 0
    assert (tmp_path / "spinnaker" / "x509" / "server.pem").exists()
    assert main(["x509", "issue", "a@b.test", "--config", str(tmp_path), "--out",
                 str(tmp_path / "out"), "--roles", "x,y"]) == 0
    assert "a@b.test.pem" in capsys.readouterr().out
    assert x509.extension_roles(_der(tmp_path / "out" / "a@b.test.pem"),
                                x509.DEFAULT_ROLE_OID) == ["x", "y"]
    assert main(["x509", "issue", "a", "--config", str(tmp_path / "none"), "--out",
                 str(tmp_path)]) == 2


@needs_openssl
def test_x509_issue_roles_without_a_role_oid_warns(tmp_path: Path,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    """shipwatch bug 3 / promoter N7: Gate ignores a certificate's roles unless
    ``x509.role_oid`` is set (its default); ``issue --roles`` says so, ``init`` writes an
    example that sets it."""
    from mockyard.spinnaker.cli import main

    root = tmp_path / "spinnaker"
    root.mkdir()
    assert main(["x509", "init", "--config", str(tmp_path)]) == 0
    example = root / "x509" / "auth.yaml.example"
    assert str(example) in capsys.readouterr().out
    (root / "auth.yaml").write_text("x509: {}\n")
    out = ["--config", str(tmp_path), "--out", str(tmp_path / "out")]
    assert main(["x509", "issue", "a@b.test", "--roles", "devs", *out]) == 0
    err = capsys.readouterr().err
    assert "does not set x509.role_oid" in err and "role_oid: 1.2.840.10070.8.1" in err
    assert main(["x509", "issue", "a@b.test", *out]) == 0  # no roles: nothing to say
    assert "warning" not in capsys.readouterr().err
    (root / "auth.yaml").write_text(example.read_text())
    assert SpinnakerConfig.load(tmp_path).auth.x509.role_oid == x509.DEFAULT_ROLE_OID
    assert main(["x509", "issue", "a@b.test", "--roles", "devs", *out]) == 0
    assert "warning" not in capsys.readouterr().err


def _der(pem: Path) -> bytes:
    return ssl.PEM_cert_to_DER_cert(pem.read_text())
