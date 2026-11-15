import json
import subprocess
import time
from pathlib import Path

from harness.drivers import claude_code
from harness.drivers.base import AgentRequest
from harness.drivers.claude_code import ClaudeCodeDriver, stop_group, wait_for_result


def test_a_run_ends_at_its_result_event_even_if_a_background_shell_lingers(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "RESULT_GRACE_SECONDS", 1)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "assistant"}) + "\n")
    proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        start = time.monotonic()
        transcript.write_text(transcript.read_text() + json.dumps({"type": "result"}) + "\n")
        assert wait_for_result(proc, transcript, timeout=60) == "lingered"
        assert time.monotonic() - start < 10
    finally:
        stop_group(proc)
    assert proc.poll() is not None


def test_timeout_without_a_result(tmp_path):
    proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        assert wait_for_result(proc, tmp_path / "missing.jsonl", timeout=1) == "timeout"
    finally:
        stop_group(proc)


def test_settings_confine_writes_and_reads(tmp_path):
    work = tmp_path / "w" / "work"
    req = AgentRequest(
        workdir=work,
        tmpdir=tmp_path / "w" / "tmp",
        prompt="p",
        model_id="m",
        max_turns=1,
        timeout_seconds=1,
        allowed_tools=["Bash", "Write", "Read"],
        path_value="/bin",
        transcript_path=tmp_path / "t",
        stderr_path=tmp_path / "e",
        run_dir=tmp_path,
        network="none",
        read_deny=[Path("/repo")],
    )
    s = ClaudeCodeDriver().settings(req)
    assert f"Write(/{work.resolve()}/**)" in s["permissions"]["allow"]
    assert "Read(//repo/**)" in s["permissions"]["deny"]
    assert s["permissions"]["defaultMode"] == "dontAsk"
    fs = s["sandbox"]["filesystem"]
    assert fs["denyRead"][0] == "/" + str(Path.home().resolve())
    assert s["sandbox"]["network"] == {"allowedDomains": []}
    assert s["sandbox"]["allowUnsandboxedCommands"] is False


def request(tmp_path, read_deny, tools=("Bash", "Read")):
    return AgentRequest(
        workdir=tmp_path / "w" / "work",
        tmpdir=tmp_path / "w" / "tmp",
        prompt="p",
        model_id="m",
        max_turns=1,
        timeout_seconds=1,
        allowed_tools=list(tools),
        path_value="/bin",
        transcript_path=tmp_path / "t",
        stderr_path=tmp_path / "e",
        run_dir=tmp_path,
        read_deny=read_deny,
    )


def test_the_runs_own_tool_results_folder_is_readable_and_the_rest_of_config_is_not(
    tmp_path, monkeypatch
):
    config = (tmp_path / "config").resolve()
    (config / "projects" / "-Users-someone-dev-mockyard" / "s1").mkdir(parents=True)
    (config / "plugins").mkdir()
    (config / "history.jsonl").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    req = request(tmp_path, [config, Path("/repo")])
    (tmp_path / "w" / "work").mkdir(parents=True)
    own = claude_code.session_project_dir(req.workdir)
    slug = str(req.workdir.resolve()).replace("/", "-").replace("_", "-").replace(".", "-")
    assert own == config / "projects" / slug
    s = ClaudeCodeDriver().settings(req)
    deny, allow = s["permissions"]["deny"], s["permissions"]["allow"]
    assert f"Read(/{own}/**)" in allow
    # everything else under the config folder stays denied to Read, entry by entry ...
    for entry in ("history.jsonl", "plugins", "projects/-Users-someone-dev-mockyard"):
        assert f"Read(/{config / entry})" in deny and f"Read(/{config / entry}/**)" in deny
    # ... but no Read deny rule covers the run's own folder (deny rules beat allow rules)
    assert not [
        r for r in deny if r.startswith("Read(") and own.is_relative_to(r[6:-1].rstrip("*/"))
    ]
    # Glob, Grep and the write tools still deny the whole config folder; so does the sandbox
    for tool in ("Glob", "Grep", "Write", "Edit"):
        assert f"{tool}(/{config}/**)" in deny
    assert "Read(//repo/**)" in deny
    fs = s["sandbox"]["filesystem"]
    assert "/" + str(config) in fs["denyRead"] and "/" + str(own) in fs["allowRead"]


def test_tool_results_are_collected_and_the_runs_project_folder_removed(tmp_path):
    own = tmp_path / "projects" / "-private-var-T-mockyard-eval-abc123-work"
    (own / "sess" / "tool-results").mkdir(parents=True)
    (own / "sess" / "tool-results" / "toolu_1.txt").write_text("big output")
    other = tmp_path / "projects" / "-Users-someone-dev"
    other.mkdir()
    run_dir = tmp_path / "run"
    assert claude_code.collect_tool_results(own, run_dir) == ["toolu_1.txt"]
    assert (run_dir / "tool-results" / "toolu_1.txt").read_text() == "big output"
    assert not own.exists()
    assert claude_code.collect_tool_results(other, run_dir) == [] and other.exists()
