"""`mockyard dev`: the pod's variables and files for the laptop process, path rewriting."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

from mockyard.cluster import devenv

KUBECONFIG = (b"apiVersion: v1\nclusters:\n- cluster:\n    server: https://my-x-target-a-control"
              b"-plane:6443\n  name: target-a\ncontexts:\n- context: {cluster: target-a, user: "
              b"a}\n  name: target-a\n")


def b64(s: bytes | str) -> str:
    return base64.b64encode(s if isinstance(s, bytes) else s.encode()).decode()


def sources(**kw: Any) -> devenv.Sources:
    base = dict(
        configmaps={
            "standin-config": {"data": {"standin.yaml": "listen: {port: 8080}\n",
                                        "template.json": "{}"}},
            "flags": {"data": {"FEATURE_X": "on", "bad key": "x"}},
            "kube-root-ca.crt": {"data": {"ca.crt": "CA"}},
        },
        secrets={
            "target-kubeconfig": {"data": {"config": b64(KUBECONFIG)}},
            "creds": {"data": {"TOKEN": b64("s3cret"), "USER": b64("bot")}},
        },
        services=[
            {"metadata": {"name": "release-api"}, "spec": {"clusterIP": "10.101.0.20", "ports": [
                {"name": "http", "port": 8080, "protocol": "TCP"}]}},
            {"metadata": {"name": "headless"}, "spec": {"clusterIP": "None", "ports": [
                {"port": 80}]}},
        ],
        kubernetes=("10.101.0.1", 443),
        root_ca="CA",
    )
    base.update(kw)
    return devenv.Sources(**base)  # type: ignore[arg-type]


CTX = devenv.PodContext(name="release-api-mockyard-dev", namespace="app", uid="u-1",
                        pod_ip="10.100.0.17", host_ip="10.89.1.3", node_name="node",
                        service_account="release", labels={"a": "b"})


def container() -> dict[str, Any]:
    return {
        "name": "standin",
        "envFrom": [{"configMapRef": {"name": "flags"}},
                    {"secretRef": {"name": "creds"}, "prefix": "APP_"},
                    {"configMapRef": {"name": "missing", "optional": True}}],
        "env": [
            {"name": "STANDIN_CONFIG", "value": "/etc/standin/config/standin.yaml"},
            {"name": "KUBECONFIG", "value": "/etc/standin/kube/config:/etc/other/kc"},
            {"name": "BASE", "value": "http://$(RELEASE_API_SERVICE_HOST):8080/$$x"},
            {"name": "FEATURE_X", "value": "override"},
            {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
            {"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
            {"name": "LABEL_A", "valueFrom": {"fieldRef": {
                "fieldPath": "metadata.labels['a']"}}},
            {"name": "MEM", "valueFrom": {"resourceFieldRef": {"resource": "limits.memory",
                                                               "divisor": "1Mi"}}},
            {"name": "PASSWORD", "valueFrom": {"secretKeyRef": {"name": "creds",
                                                                "key": "TOKEN"}}},
            {"name": "NOPE", "valueFrom": {"secretKeyRef": {"name": "gone", "key": "x",
                                                            "optional": True}}},
            {"name": "PATH", "value": "/usr/local/bin"},
            {"name": "PYTHONPATH", "value": "/app"},
            {"name": "DATA_DIR", "value": "/data/cache"},
            {"name": "URL", "value": "http://x/etc/standin/config"},
        ],
        "resources": {"limits": {"memory": "256Mi"}},
        "volumeMounts": [
            {"name": "config", "mountPath": "/etc/standin/config", "readOnly": True},
            {"name": "kubeconfig", "mountPath": "/etc/standin/kube"},
            {"name": "one", "mountPath": "/etc/app/flag.txt", "subPath": "FEATURE_X"},
            {"name": "scratch", "mountPath": "/tmp/work"},
            {"name": "pvc", "mountPath": "/data"},
            {"name": "proj", "mountPath": "/etc/proj"},
            {"name": "info", "mountPath": "/etc/podinfo"},
        ],
    }


SPEC: dict[str, Any] = {
    "serviceAccountName": "release",
    "volumes": [
        {"name": "config", "configMap": {"name": "standin-config"}},
        {"name": "kubeconfig", "secret": {"secretName": "target-kubeconfig",
                                          "items": [{"key": "config", "path": "config"}]}},
        {"name": "one", "configMap": {"name": "flags"}},
        {"name": "scratch", "emptyDir": {}},
        {"name": "pvc", "persistentVolumeClaim": {"claimName": "c"}},
        {"name": "proj", "projected": {"sources": [
            {"secret": {"name": "creds", "items": [{"key": "USER", "path": "user"}]}},
            {"serviceAccountToken": {"path": "token", "expirationSeconds": 600}}]}},
        {"name": "info", "downwardAPI": {"items": [
            {"path": "name", "fieldRef": {"fieldPath": "metadata.name"}},
            {"path": "labels", "fieldRef": {"fieldPath": "metadata.labels"}}]}},
    ],
}


def run(tmp_path: Path, src: devenv.Sources | None = None, spec: dict[str, Any] | None = None
        ) -> devenv.Materialised:
    return devenv.materialise(container(), spec or SPEC, src or sources(), CTX, tmp_path)


def test_variables_from_every_source(tmp_path: Path) -> None:
    m = run(tmp_path)
    env = m.env
    assert env["FEATURE_X"] == "override"  # env beats envFrom
    assert env["APP_TOKEN"] == "s3cret" and env["APP_USER"] == "bot"
    assert env["PASSWORD"] == "s3cret" and m.origin["PASSWORD"] == "secret creds key TOKEN"
    assert env["POD_NAME"] == "release-api-mockyard-dev" and env["POD_IP"] == "10.100.0.17"
    assert env["LABEL_A"] == "b" and env["MEM"] == "256"
    assert env["BASE"] == "http://10.101.0.20:8080/$x"
    assert "NOPE" not in env
    assert env["KUBERNETES_SERVICE_HOST"] == "10.101.0.1"
    assert env["KUBERNETES_SERVICE_PORT"] == "443"
    assert env["KUBERNETES_PORT_443_TCP"] == "tcp://10.101.0.1:443"
    assert env["RELEASE_API_SERVICE_PORT_HTTP"] == "8080"
    assert not any(k.startswith("HEADLESS_") for k in env)
    assert m.laptop_kept == {"PATH": "/usr/local/bin", "PYTHONPATH": "/app"}
    assert "PATH" not in env and "PYTHONPATH" not in env
    assert any("'bad key'" in w for w in m.warnings)


def test_service_links_off(tmp_path: Path) -> None:
    m = run(tmp_path, spec={**SPEC, "enableServiceLinks": False})
    assert "RELEASE_API_SERVICE_HOST" not in m.env
    assert m.env["KUBERNETES_SERVICE_HOST"] == "10.101.0.1"  # always injected
    assert m.env["BASE"] == "http://$(RELEASE_API_SERVICE_HOST):8080/$x"  # undefined: kept


def test_files_byte_identical_and_paths_rewritten(tmp_path: Path) -> None:
    m = run(tmp_path)
    devenv.write_files(tmp_path, m)
    files = tmp_path / "files"
    kc = files / "etc/standin/kube/config"
    assert kc.read_bytes() == KUBECONFIG  # contexts and server names untouched
    assert (files / "etc/standin/config/standin.yaml").read_text() == "listen: {port: 8080}\n"
    assert (files / "etc/app/flag.txt").read_text() == "on"  # subPath: the file itself
    assert (files / "tmp/work").is_dir()
    assert (files / "etc/proj/user").read_text() == "bot"
    assert not (files / "etc/proj/token").exists()  # no token unless asked
    assert (files / "etc/podinfo/name").read_text() == "release-api-mockyard-dev"
    assert (files / "etc/podinfo/labels").read_text() == 'a="b"'
    sa = files / "var/run/secrets/kubernetes.io/serviceaccount"
    assert (sa / "ca.crt").read_text() == "CA" and (sa / "namespace").read_text() == "app"
    assert not (sa / "token").exists() and m.sa_mounted
    assert m.env["STANDIN_CONFIG"] == str(files / "etc/standin/config/standin.yaml")
    assert m.env["KUBECONFIG"] == f"{files}/etc/standin/kube/config:/etc/other/kc"
    assert set(m.rewritten) == {"STANDIN_CONFIG", "KUBECONFIG"}
    assert m.env["DATA_DIR"] == "/data/cache"  # a PVC: nothing local to point at
    assert m.env["URL"] == "http://x/etc/standin/config"  # not a path
    pvc = next(mt for mt in m.mounts if mt.path == "/data")
    assert pvc.local is None and pvc.kind == "persistentVolumeClaim"
    # private: folders 0700, files 0600
    for dirpath, _dirs, names in os.walk(tmp_path):
        assert os.stat(dirpath).st_mode & 0o777 == 0o700, dirpath
        for n in names:
            assert os.stat(os.path.join(dirpath, n)).st_mode & 0o777 == 0o600


def test_service_account_token_when_asked(tmp_path: Path) -> None:
    m = run(tmp_path, src=sources(sa_token="tok"))
    devenv.write_files(tmp_path, m)
    sa = tmp_path / "files/var/run/secrets/kubernetes.io/serviceaccount"
    assert (sa / "token").read_text() == "tok"
    assert (tmp_path / "files/etc/proj/token").read_text() == "tok"
    m = run(tmp_path, spec={**SPEC, "automountServiceAccountToken": False})
    assert not m.sa_mounted


def test_missing_required_objects_are_warnings(tmp_path: Path) -> None:
    src = sources(secrets={}, configmaps={})
    m = run(tmp_path, src=src)
    text = " ".join(m.warnings)
    assert "envFrom configmap flags does not exist" in text
    assert "volume kubeconfig: secret target-kubeconfig does not exist" in text
    assert "PASSWORD: secret creds key TOKEN does not exist" in text


def test_rewrite_args(tmp_path: Path) -> None:
    m = run(tmp_path)
    argv, changed = devenv.rewrite_args(
        ["python", "-m", "app", "--config", "/etc/standin/config/standin.yaml",
         "--kube=/etc/standin/kube/config", "/etc/hosts", "relative/etc/standin"],
        m.mounts, tmp_path)
    local = str(tmp_path / "files")
    assert argv == ["python", "-m", "app", "--config", f"{local}/etc/standin/config/standin.yaml",
                    f"--kube={local}/etc/standin/kube/config", "/etc/hosts",
                    "relative/etc/standin"]
    assert len(changed) == 2


def test_expand_rules() -> None:
    assert devenv.expand("$(A)-$(B)-$$(A)", {"A": "1"}) == "1-$(B)-$(A)"
