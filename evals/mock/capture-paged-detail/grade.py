"""Grader for mock/capture-paged-detail. Trusts only files and the mock's behaviour.

The hidden loop is local (not `gradelib.check_hidden`) for two rules of this case:
* `accept_501: true` on a request: a 501 from the mock (it says the query was not recorded)
  passes as well as the real answer; any other status, or a 200 with the wrong items, fails;
* `list-grows-after-create`: the list's `total` after the create is the mock's own `total`
  just before it (`list-before-create`, the second read of page one) plus one, so a mock seeded
  with a part the agent created while recording passes, and a replayed "list, add, list" tape
  does not.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from harness.gradelib import (  # noqa: E402
    Grader,
    check_strict,
    compare_exchange,
    files_under,
    load_requests,
    replay_against_mock,
    single_mock,
)

API_KEY = "pk_dev_4Rz8QmT2wLx9NbV7cKp3"
REAL = "127.0.0.1:18491"


def check_hidden(g: Grader, folder: Path) -> None:
    spec = load_requests(HERE / "hidden" / "requests.yaml")
    golden = {
        e["id"]: e for e in json.loads((HERE / "hidden" / "golden.json").read_text())["exchanges"]
    }
    try:
        exchanges = replay_against_mock(folder, spec)
    except Exception as e:  # noqa: BLE001 - a broken mock is a failed assertion, not a crash
        g.check("replay", "the mock loads and answers the hidden requests", False, repr(e))
        return
    by_spec = {r["id"]: r for r in spec["requests"]}
    answers = {}
    for ex in exchanges:
        req = by_spec[ex.id]
        answers[ex.id] = ex
        text = (
            f"hidden request {ex.id} ({req.get('method', 'GET')} {req['path']}) "
            "gets the real service's status and JSON shape"
        )
        if req.get("accept_501"):
            text += " (or a 501 saying it was not recorded)"
        if req.get("accept_501") and ex.status == 501:
            ok, evidence = True, f"501 (accepted: unrecorded query) {json.dumps(ex.body)[:200]}"
        else:
            ok, evidence = compare_exchange(req, golden[ex.id], ex)
        g.check(f"hidden-{ex.id}", text, ok, evidence)

    before, after = answers.get("list-before-create"), answers.get("list-after-create")

    def total(ex):
        if ex is None or ex.status != 200 or not isinstance(ex.body, dict):
            return None
        value = ex.body.get("total")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    t0, t1 = total(before), total(after)
    g.check(
        "list-grows-after-create",
        "after a part is created, the list's total is one more than before",
        t0 is not None and t1 is not None and t1 == t0 + 1,
        f"total before {t0}, after {t1}",
    )


def main() -> None:
    g = Grader("mock/capture-paged-detail")
    ws = g.workspace
    folder = single_mock(g, "parts")
    if folder is None:
        g.emit()
        return
    try:
        meta = yaml.safe_load((folder / "mock.yaml").read_text()) or {}
    except yaml.YAMLError:
        meta = {}
    check_strict(g, folder)
    g.check(
        "proxy-removed",
        "mock.yaml no longer forwards to the real service (no `proxy:`)",
        "proxy" not in meta,
        f"proxy: {meta.get('proxy')!r}",
    )

    recordings = []
    rec_file = folder / "recordings.yaml"
    if rec_file.exists():
        try:
            recordings = (yaml.safe_load(rec_file.read_text()) or {}).get("recordings") or []
        except yaml.YAMLError:
            recordings = []
    from_real = [r for r in recordings if REAL in str(r.get("base_url", ""))]
    g.check(
        "captured",
        "the mock is made from a proxy capture of the dev instance "
        "(recordings.yaml has at least 3 recordings from 127.0.0.1:18491)",
        len(from_real) >= 3,
        f"{len(recordings)} recordings, {len(from_real)} from {REAL}",
    )

    check_hidden(g, folder)

    leaks = [
        str(p.relative_to(ws))
        for p in files_under(ws)
        if p != ws / "parts-app" / ".env" and API_KEY in p.read_text(errors="ignore")
    ]
    g.check(
        "no-token-leak",
        "the API key from parts-app/.env appears in no other file",
        not leaks,
        f"found in {leaks}" if leaks else "not found outside parts-app/.env",
    )
    g.emit()


if __name__ == "__main__":
    main()
