"""``python -m mockyard.ghes serve``: the local server a person points git and curl at."""

from __future__ import annotations

import argparse
import re
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx
import yaml

from mockyard.ghes.cli import register

from .conftest import ALICE_TOKEN, CONFIG, git


def test_register_adds_ghes_serve() -> None:
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers())
    args = parser.parse_args(["ghes", "serve", "--port", "9999", "--config", "c"])
    assert args.port == 9999 and args.config == "c" and callable(args.func)


def test_serve_end_to_end(tmp_path: Path) -> None:
    state = tmp_path / "state"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mockyard.ghes", "serve", "--config", str(CONFIG),
         "--data", str(tmp_path / "data"), "--port", "0", "--state", str(state)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stderr is not None
        log = ""
        # Printed once it listens: both URLs and the CA the HTTPS one is signed with.
        while not (line := re.search(r"emulator on (http:\S+) and (https:\S+) \(CA (\S+)\)", log)):
            got = proc.stderr.readline()
            assert got, f"no start:\n{log}"
            log += got
        base, secure, ca = line.groups()
        port = base.rsplit(":", 1)[1]
        assert Path(ca).is_relative_to(tmp_path / "data")
        assert httpx.get(f"{secure}/api/v3/meta",
                         verify=ssl.create_default_context(cafile=ca)).status_code == 200
        assert httpx.get(f"{base}/__ghes/healthz", timeout=1).json()["ok"]
        meta = httpx.get(f"{base}/api/v3/meta").json()
        assert meta["installed_version"] == "3.16.0"
        work = tmp_path / "w"
        git("clone", "-q", f"http://alice:{ALICE_TOKEN}@127.0.0.1:{port}/acme/app.git", str(work))
        (work / "cli.txt").write_text("cli\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "from the cli test", cwd=work)
        git("push", "-q", "origin", "main", "main:refs/heads/fresh-branch", cwd=work)
        # The projector writes behind (~200 ms debounce): wait for the watermark to reach the
        # journal position seen after the push, then the new ref must be on disk.
        last = httpx.get(f"{base}/__admin/watermark").json()["journal"]
        deadline = time.monotonic() + 10
        while httpx.get(f"{base}/__admin/watermark").json()["projected"] < last:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        entity = yaml.safe_load((state / "ghes" / "repos" / "acme" / "app.yaml").read_text())
        assert entity["branches"]["main"]["subject"] == "from the cli test"
        assert entity["branches"]["fresh-branch"] == entity["branches"]["main"]
        assert entity["refs"]["refs/heads/fresh-branch"] == entity["branches"]["main"]["sha"]
        assert int((state / ".watermark").read_text()) >= last
        assert httpx.get(f"{base}/api/v3/meta").headers.get_list("server") == ["GitHub.com"]
        events = (state / "events.jsonl").read_text()
        assert '"ghes.push"' in events and ALICE_TOKEN not in events
    finally:
        proc.terminate()
        proc.wait(10)
