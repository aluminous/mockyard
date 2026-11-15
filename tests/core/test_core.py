from __future__ import annotations

import sys

import pytest

from mockyard.core import naming
from mockyard.core.errors import CommandError, MockyardError, WaitTimeout
from mockyard.core.readiness import wait_until
from mockyard.core.redact import REDACTED, Redactor
from mockyard.core.runner import CommandRunner

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeXN0ZW0ifQ.c2lnbmF0dXJlLXBhcnQ"


# -- redaction ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        f"token is {JWT} here",
        "Authorization: Bearer abc.def-ghi",
        "kubectl --token=s3cr3tvalue get ns",
        "users:\n- name: a\n  user:\n    token: s3cr3tvalue\n",
        '{"data": {"token": "czNjcjN0dmFsdWU=", "ca.crt": "Q0E="}}',
        "client-key-data: LS0tLS1CRUdJTi",
    ],
)
def test_redactor_masks_known_shapes(text: str) -> None:
    out = Redactor().redact(text)
    assert REDACTED in out
    for secret in (JWT, "abc.def-ghi", "s3cr3tvalue", "czNjcjN0dmFsdWU=", "LS0tLS1CRUdJTi"):
        assert secret not in out


def test_redactor_keeps_harmless_text_and_registered_secrets() -> None:
    r = Redactor(["registered-secret-1"])
    assert r.redact("ca.crt: Q0E= ok") == "ca.crt: Q0E= ok"
    assert r.redact("x registered-secret-1 y") == f"x {REDACTED} y"
    r.add("short")  # too short to be a credential; never masked
    assert r.redact("short") == "short"


# -- runner ------------------------------------------------------------------------------------
def test_runner_captures_output() -> None:
    res = CommandRunner().run([sys.executable, "-c", "print('hi')"])
    assert res.ok and res.stdout.strip() == "hi" and res.duration >= 0


def test_runner_passes_input_and_env() -> None:
    code = "import os,sys; print(sys.stdin.read() + os.environ['MY_VAR'])"
    res = CommandRunner().run([sys.executable, "-c", code], input="a", env={"MY_VAR": "b"})
    assert res.stdout.strip() == "ab"


def test_runner_failure_is_structured_and_redacted() -> None:
    runner = CommandRunner()
    runner.redactor.add("supersecretvalue")
    code = "import sys; print('token: supersecretvalue', file=sys.stderr); sys.exit(3)"
    with pytest.raises(CommandError) as ei:
        runner.run([sys.executable, "-c", code, "--token=supersecretvalue"])
    err = ei.value
    assert err.returncode == 3
    assert "supersecretvalue" not in str(err)
    assert "supersecretvalue" not in " ".join(err.command)
    assert "token: ***" in err.stderr_tail


def test_runner_check_false_returns_result() -> None:
    res = CommandRunner().run([sys.executable, "-c", "raise SystemExit(4)"], check=False)
    assert res.returncode == 4 and not res.ok


def test_runner_timeout() -> None:
    with pytest.raises(CommandError) as ei:
        CommandRunner().run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
    assert ei.value.timed_out and "timed out" in str(ei.value)


def test_runner_missing_binary_has_hint() -> None:
    with pytest.raises(CommandError) as ei:
        CommandRunner().run(["definitely-not-a-binary-xyz"])
    assert ei.value.hint and "not installed" in ei.value.hint


def test_runner_json_error_is_expected_failure() -> None:
    res = CommandRunner().run([sys.executable, "-c", "print('nope')"])
    with pytest.raises(MockyardError):
        res.json()


# -- naming ------------------------------------------------------------------------------------
def test_names() -> None:
    assert naming.kind_cluster_name("demo", "hub") == "my-demo-hub"
    assert naming.node_name("my-demo-hub") == "my-demo-hub-control-plane"
    assert naming.network_name("demo") == "mockyard-demo"


@pytest.mark.parametrize("bad", ["", "Demo", "1abc", "a_b", "abc-", "a" * 64])
def test_dns_label_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        naming.check_dns_label(bad)


def test_length_limit_is_exact() -> None:
    env, cluster = "e" * 20, "c" * (naming.MAX_ENV_PLUS_CLUSTER - 20)
    naming.check_name_lengths(env, cluster)
    assert len(naming.node_name(naming.kind_cluster_name(env, cluster))) == 63
    with pytest.raises(ValueError, match="at most 45"):
        naming.check_name_lengths(env, cluster + "c")


def test_dns_name() -> None:
    assert naming.check_dns_name("release-api.corp.test")
    for bad in ("Release.corp", "a..b", "-a.b", "a_b.c"):
        with pytest.raises(ValueError):
            naming.check_dns_name(bad)


# -- readiness ---------------------------------------------------------------------------------
class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


def test_wait_until_returns_value() -> None:
    clock = FakeClock()
    values = iter([None, MockyardError("not yet"), "done"])

    def probe() -> str | None:
        v = next(values)
        if isinstance(v, Exception):
            raise v
        return v

    assert wait_until(probe, timeout=10, what="x", clock=clock.time, sleep=clock.sleep) == "done"


def test_wait_until_times_out_with_last_error() -> None:
    clock = FakeClock()

    def probe() -> None:
        raise MockyardError("still broken")

    with pytest.raises(WaitTimeout, match="still broken"):
        wait_until(probe, timeout=3, what="thing", clock=clock.time, sleep=clock.sleep)
    assert clock.now >= 3
