"""Unit tests: config, JWT, kubeconfig, Rollout health, Echo parsing, Gate error parsing,
GitHub routing."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from mockyard.standin import ConfigError, Standin, load_config
from mockyard.standin.echo import parse_echo_event
from mockyard.standin.gate import error_message, execution_id_from_ref, task_error
from mockyard.standin.jwt import AppJwt, load_private_key
from mockyard.standin.kube import Kubeconfig, KubeContextError, KubeError, rollout_status
from mockyard_emulators.ghes import jwt as ghes_jwt

from .fakes import RECORDED, SHAPES, rollout

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "standin"

# --------------------------------------------------------------------------- config


def test_example_config_loads_and_env_overrides() -> None:
    cfg = load_config(EXAMPLES / "standin.yaml", environ={
        "STANDIN_GITHUB__APP_ID": "999",
        "STANDIN_KUBE__TARGETS": "[{account: prod-a, context: ctx-a, cluster: a}]",
        "STANDIN_RECONCILE_INTERVAL": "0.5",
        "STANDIN_CONFIG": "ignored-when-path-given",
    })
    assert cfg.github.app_id == 999
    assert cfg.reconcile_interval == 0.5
    [t] = cfg.kube.targets
    assert (t.account, t.context_name, t.cluster_name) == ("prod-a", "ctx-a", "a")
    assert cfg.resolve(cfg.gate.template_path) == EXAMPLES / "template.json"
    assert cfg.github.webhook_secret == "whsec-standin"


def test_defaults_and_errors() -> None:
    cfg = load_config(environ={})
    assert [t.context_name for t in cfg.kube.targets] == ["target-a", "target-b"]
    with pytest.raises(ConfigError, match=r"gate\.colour: Extra inputs"):
        load_config(environ={"STANDIN_GATE__COLOUR": "red"})
    with pytest.raises(ConfigError, match="duplicate account"):
        load_config(environ={"STANDIN_KUBE__TARGETS": "[{account: a}, {account: a}]"})


# ------------------------------------------------------------------------------ JWT


def test_unsigned_jwt_is_well_formed() -> None:
    token = AppJwt(301).token(1_800_000_000)
    decoded = ghes_jwt.decode(token)
    assert decoded.header == {"alg": "RS256", "typ": "JWT"}
    assert decoded.claims == {"iat": 1_800_000_000 - 60, "exp": 1_800_000_000 + 540,
                              "iss": "301"}
    ghes_jwt.check_times(decoded.claims, 1_800_000_000)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
@pytest.mark.parametrize("form", ["pkcs8", "pkcs1"])
def test_signed_jwt_verifies_with_the_emulators_checker(tmp_path: Path, form: str) -> None:
    key = tmp_path / "key.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt",
                    "rsa_keygen_bits:2048", "-out", str(key)], check=True, capture_output=True)
    if form == "pkcs1":
        out = subprocess.run(["openssl", "rsa", "-in", str(key), "-traditional"],
                             capture_output=True, text=True)
        if out.returncode != 0:  # LibreSSL: plain `rsa` already writes PKCS#1
            out = subprocess.run(["openssl", "rsa", "-in", str(key)], capture_output=True,
                                 text=True, check=True)
        key.write_text(out.stdout)
        if "BEGIN RSA PRIVATE KEY" not in out.stdout:
            pytest.skip("openssl cannot write PKCS#1 here")
    pub = subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout"], capture_output=True,
                         text=True, check=True).stdout
    load_private_key(key.read_text())
    signer = AppJwt(301, key)
    assert signer.signed
    decoded = ghes_jwt.decode(signer.token(1_800_000_000))
    assert ghes_jwt.verify_rs256(ghes_jwt.load_public_key(pub), decoded.signing_input,
                                 decoded.signature)


# ------------------------------------------------------------------------ kubeconfig


def _kubeconfig(tmp_path: Path, **user: object) -> Path:
    ca = base64.b64encode(b"not a real CA").decode()
    data = {
        "clusters": [{"name": "c-a", "cluster": {"server": "https://hub-a:6443/",
                                                 "insecure-skip-tls-verify": True}},
                     {"name": "c-b", "cluster": {"server": "https://b:6443",
                                                 "certificate-authority-data": ca}}],
        "users": [{"name": "u", "user": user or {"token": "t0k"}}],
        "contexts": [{"name": "target-a", "context": {"cluster": "c-a", "user": "u",
                                                      "namespace": "ns"}},
                     {"name": "dangling", "context": {"cluster": "nope", "user": "u"}}],
    }
    path = tmp_path / "config"
    path.write_text(yaml.safe_dump(data))
    return path


def test_kubeconfig_resolution(tmp_path: Path) -> None:
    kc = Kubeconfig.load(_kubeconfig(tmp_path))
    access = kc.access("target-a")
    assert (access.server, access.token, access.verify, access.namespace) == (
        "https://hub-a:6443", "t0k", False, "ns")
    with pytest.raises(KubeContextError, match=r"kube context 'target-b' not found in "
                       r"kubeconfig .* \(contexts: target-a, dangling\)"):
        kc.access("target-b")
    with pytest.raises(KubeContextError, match="names cluster 'nope'"):
        kc.access("dangling")
    with pytest.raises(KubeError, match="cannot read kubeconfig"):
        Kubeconfig.load(tmp_path / "missing")


def test_kubeconfig_token_file_and_client_cert(tmp_path: Path) -> None:
    (tmp_path / "token").write_text("from-file\n")
    cert = base64.b64encode(b"CERT").decode()
    kc = Kubeconfig.load(_kubeconfig(tmp_path, tokenFile="token",
                                     **{"client-certificate-data": cert,
                                        "client-key-data": cert}))
    access = kc.access("target-a")
    assert access.token == "from-file"
    assert access.cert and Path(access.cert[0]).read_bytes() == b"CERT"
    kc.close()
    assert not Path(access.cert[0]).exists()


def test_rollout_health_rules() -> None:
    assert rollout_status(rollout("r", "ns", "Healthy")).healthy
    assert not rollout_status(rollout("r", "ns", "Progressing")).healthy
    assert not rollout_status(rollout("r", "ns", "Healthy", generation=3, observed=2)).healthy
    assert not rollout_status(rollout("r", "ns", "Healthy", stable="a", canary="b")).healthy
    st = rollout_status(rollout("r", "ns", "Paused", step=1, stable="a", canary="b"))
    assert (st.current_step, st.steps, st.stable_hash, st.canary_hash) == (1, 2, "a", "b")
    assert rollout_status(rollout("r", "ns", "Degraded", abort=True)).aborted


# ------------------------------------------------------------------------------ Echo


def test_echo_parse_recorded_events() -> None:
    rec = SHAPES["reference"]["echo"]
    events = [parse_echo_event(e) for e in rec["events"]]
    assert {e.execution_id for e in events} == {rec["executionId"]}
    assert {e.release_id for e in events} == {SHAPES["reference"]["release_parameter"]}
    complete = [e for e in events if e.type == "orca:stage:complete"]
    assert [(e.stage_ref, e.stage_type, e.stage_name) for e in complete] == [
        ("webhook", "webhook", "Notify callback"),
        ("deployA", "deployManifest", "Deploy to account A"),
        ("deployB", "deployManifest", "Deploy to account B")]
    last = events[-1]
    assert (last.level, last.phase, last.execution_status) == ("pipeline", "complete",
                                                               "SUCCEEDED")
    assert len({e.key for e in events}) == len(events)


def test_echo_parse_wrapped_and_flattened() -> None:
    plain = SHAPES["reference"]["echo"]["events"][0]
    wrapped = {"eventName": "spinnaker_events", "payload": plain}
    flat = {**plain, "details": json.dumps(plain["details"]),
            "content": json.dumps(plain["content"])}
    a, b, c = (parse_echo_event(x) for x in (plain, wrapped, flat))
    assert a == b == c
    empty = parse_echo_event("not json at all")
    assert empty.execution_id is None and empty.type == ""


def test_pending_echo_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mockyard.standin import service as service_module

    monkeypatch.setattr(service_module, "MAX_PENDING_ECHO_PER_EXECUTION", 3)
    monkeypatch.setattr(service_module, "MAX_PENDING_ECHO", 5)
    cfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
        "gate": {"url": "http://127.0.0.1:9"}, "http": {"retries": 0, "timeout": 0.2},
        "kube": {"kubeconfig": str(tmp_path / "none")}})

    def event(execution: str, n: int) -> bytes:
        return json.dumps({"eventId": f"{execution}-{n}",
                           "details": {"type": "orca:stage:starting"},
                           "content": {"executionId": execution}}).encode()

    async def scenario() -> dict[str, list[str]]:
        s = Standin(cfg)
        for n in range(4):
            assert (await s.echo_event(event("ex-a", n))).status == 202
        for n in range(3):
            await s.echo_event(event("ex-b", n))
        pending = {k: [e.key for _, e, _ in v] for k, v in s.pending_echo.items()}
        await s.stop()
        return pending

    pending = asyncio.run(scenario())
    # ex-a keeps its 3 newest; then its oldest goes to keep 5 in all.
    assert pending == {"ex-a": ["ex-a-2", "ex-a-3"], "ex-b": ["ex-b-0", "ex-b-1", "ex-b-2"]}
    assert sum(len(v) for v in pending.values()) == 5


# ------------------------------------------------------------------------------ Gate


def test_gate_error_parsing_on_recorded_bodies() -> None:
    assert error_message(RECORDED["template_unknown"]["body"]) == \
        "No item found in cache with id of no-such-template"
    assert error_message(RECORDED["trigger_unknown_pipeline"]["body"]) == \
        "Pipeline configuration not found (id: no-such-pipeline)"
    assert task_error(RECORDED["template_create_duplicate"]["body"]) == \
        "A pipeline template with the id golden-reference already exists"
    assert execution_id_from_ref(RECORDED["trigger"]["body"]["ref"]).startswith("01")


# ------------------------------------------------------------------- GitHub routing


def test_push_routing_and_dedupe_with_merge(tmp_path: Path) -> None:
    cfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
        "github": {"release_on_push": True, "webhook_secret": None},
        "gate": {"url": "http://127.0.0.1:9"}, "http": {"retries": 0, "timeout": 0.2},
        "kube": {"kubeconfig": str(tmp_path / "none")}})

    async def scenario() -> list[dict]:
        s = Standin(cfg)
        repo = {"full_name": "acme/app", "default_branch": "main"}
        out = []
        for event, payload in [
            ("push", {"ref": "refs/heads/feature", "after": "b" * 40, "repository": repo}),
            ("push", {"ref": "refs/heads/main", "after": "a" * 40, "repository": repo}),
            ("pull_request", {"action": "closed", "number": 7, "repository": repo,
                              "pull_request": {"merged": True, "base": {"ref": "main"},
                                               "merge_commit_sha": "a" * 40}}),
            ("pull_request", {"action": "closed", "number": 8, "repository": repo,
                              "pull_request": {"merged": True, "base": {"ref": "release"},
                                               "merge_commit_sha": "c" * 40}}),
            ("issue_comment", {"action": "created", "repository": repo}),
        ]:
            reply = await s.github_webhook(
                {"x-github-event": event, "x-github-delivery": f"d{len(out)}",
                 "content-type": "application/json"}, json.dumps(payload).encode())
            out.append(reply.body)
        form = await s.github_webhook(
            {"x-github-event": "ping", "x-github-delivery": "form",
             "content-type": "application/x-www-form-urlencoded"},
            b"payload=" + json.dumps({"zen": "z"}).encode())
        out.append(form.body)
        await s.reset()
        await s.stop()
        return out

    replies = asyncio.run(scenario())
    assert replies[0]["reason"] == "push to 'refs/heads/feature', not the default branch 'main'"
    assert replies[1]["outcome"] == "release"
    assert replies[2]["outcome"] == "ignored" and replies[2]["release"] == replies[1]["release"]
    assert replies[3]["reason"] == "merged into 'release', not the default branch 'main'"
    assert replies[4]["reason"] == "event 'issue_comment' is not handled"
    assert replies[5]["outcome"] == "ping" and replies[5]["zen"] == "z"


# ------------------------------------------------------------- execution polling


def test_poll_execution_fallback(tmp_path: Path) -> None:
    import httpx

    from mockyard.standin.releases import ClusterState, Release

    from .fakes import Execution, FakeGate

    cfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
        "gate": {"url": "http://gate", "poll_execution": True},
        "github": {"comment_on_finish": False},
        "kube": {"kubeconfig": str(tmp_path / "none")}})
    gate = FakeGate()
    gate.executions["E1"] = Execution("E1", "release-app", "deploy-app", {"releaseId": "r1"}, {})
    gate.executions["E2"] = Execution("E2", "release-app", "deploy-app", {"releaseId": "r2"}, {},
                                      status="TERMINAL", stage_status={
                                          "webhook": "SUCCEEDED", "deployA": "SUCCEEDED",
                                          "deployB": "TERMINAL"})

    async def scenario() -> tuple[Release, Release]:
        s = Standin(cfg)
        s.gate.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gate.app()))
        releases = []
        for rid, eid in (("r1", "E1"), ("r2", "E2")):
            rel = Release(id=rid, repo="acme/app", sha="a" * 40, source="push", created=0,
                          state="triggered", created_mono=s.clock.monotonic())
            rel.execution["id"] = eid
            rel.clusters["target-a"] = ClusterState("target-a", "target-a", "target-a", "ns")
            s.releases[rid] = rel
            releases.append(rel)
        gate.set_execution("E1", "SUCCEEDED")
        await s.reconcile_once()
        await s.gate.client.aclose()
        await s.stop()
        return releases[0], releases[1]

    ok, bad = asyncio.run(scenario())
    assert ok.execution["status"] == "SUCCEEDED"
    # Pipeline success moves to deploying; the kubeconfig is missing, which is a clear error.
    assert ok.state == "failed" and "cannot read kubeconfig" in (ok.reason or "")
    assert bad.state == "failed"
    assert bad.reason == "pipeline execution E2 TERMINAL (Deploy to account B TERMINAL)"


# ------------------------------------------------------- per-account namespaces


def test_template_gets_a_namespace_per_target(tmp_path: Path) -> None:
    """namespaceA/namespaceB follow kube.targets[].namespace (default kube.namespace), so two
    accounts on one cluster (single-cluster mode) deploy into separate namespaces."""
    from mockyard.standin.releases import Release

    cfg = load_config(EXAMPLES / "standin.yaml", environ={}, overrides={
        "kube": {"kubeconfig": str(tmp_path / "none"), "namespace": "app",
                 "targets": [{"account": "target-a", "namespace": "app-a"},
                             {"account": "target-b"}]}})
    template = {"variables": [{"name": "namespaceA"}, {"name": "namespaceB"},
                              {"name": "accountB"}]}
    release = Release(id="r", repo="acme/app", sha="a" * 40, source="pr", created=0.0)
    out = Standin(cfg).variables(release, template)
    assert out == {"namespaceA": "app-a", "namespaceB": "app", "accountB": "target-b"}
