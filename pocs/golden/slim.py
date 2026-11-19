"""Archive the raw golden capture outside git and write the commit-sized fixture set.

    uv run python pocs/golden/slim.py            # archive new raw files, then (re)slim
    uv run python pocs/golden/slim.py --check    # list committed files over 500 KB
    uv run python pocs/golden/slim.py --only stages/ expressions-stages/   # session 2 only

1. Archive: every recorded file under fixtures/spinnaker/1.25.4/ that is not itself a slimmed
   output is gzip-copied to pocs/golden/out/raw/<same path>.gz (git-ignored; never overwritten
   by a slimmed file).
2. Slim: the committed set is regenerated from out/raw/:
   - Echo event files (`*-echo-events.json`, `*-echo-requests.json`): every request is kept in
     arrival order with all its sink fields and headers; `bodyText` is replaced by its length and
     sha256; `bodyJson` keeps `details` (and `eventId`, `eventName`) in full and `content` with
     the embedded `execution` replaced by a summary (type, id, application, name, status,
     startTime, endTime, trigger type/user/parameters, per-stage id/refId/name/type/status/
     startTime/endTime) plus `executionSha256` = sha256 of the full embedded execution
     (json.dumps(sort_keys=True, separators=(",", ":"))); a stage/task `content.context` larger than
     1 KiB (compact JSON) is replaced by {"_slimmed": true, "keys": [...], "contextSha256": ...}
     (the same context is in the execution JSON of that run). For `flatten` endpoints `content` stays
     a JSON string (of the slimmed content) and `details` stays the original string.
   - `echo/examples/<plain|wrap|flatten>/<event-type>.json`: one complete, unmodified sink
     request per event type and endpoint configuration (the smallest one found in the reference
     run and in failures/webhook-500-default), raw `bodyText` included.
   - `*-polling.json` (one derived status entry per 1 s poll): only the first, the last and every
     poll whose execution/stage/task statuses changed are kept, each with its `pollIndex`.
   - `failures/*/run-webhook-requests.json`: only requests to the case's own webhook path(s).
   - Session 2 (`stages/`): Echo files keep only /echo/plain/ deliveries and drop the per-stage
     list from the execution summary (stageCount + stagesSha256); `stages/pipeline/*` Gate
     execution lists keep per-execution summaries except child-success-wait (complete).
   - Everything else is copied unchanged (`reference/run1-snapshots/` already holds only the
     first, every status-changing and the final raw GET /pipelines/{id} response).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURES = REPO / "fixtures" / "spinnaker" / "1.25.4"
RAW = HERE / "out" / "raw"
MARK = "slimmed by pocs/golden/slim.py"
EXAMPLE_SOURCES = ["reference/run1-echo-events.json", "failures/webhook-500-default/run-echo-events.json"]


def canon_sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def is_echo(rel: str) -> bool:
    return rel.endswith("-echo-events.json") or rel.endswith("-echo-requests.json")


ONLY: tuple[str, ...] = ()


def selected(rel: str) -> bool:
    return not ONLY or rel.startswith(ONLY)


def archive() -> int:
    n = 0
    for f in sorted(FIXTURES.rglob("*")):
        if not f.is_file() or f.name == "README.md":
            continue
        rel = f.relative_to(FIXTURES).as_posix()
        if not selected(rel):
            continue
        if rel.startswith("echo/examples/"):
            continue
        data = f.read_bytes()
        if MARK.encode() in data[:2000]:
            continue
        dest = RAW / (rel + ".gz")
        if dest.exists():
            with gzip.open(dest, "rb") as fh:
                if fh.read() == data:
                    continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(dest, "wb", compresslevel=6) as fh:
            fh.write(data)
        n += 1
    return n


def summarize_execution(ex: dict) -> dict:
    trig = ex.get("trigger") or {}
    return {
        "type": ex.get("type"), "id": ex.get("id"), "application": ex.get("application"),
        "name": ex.get("name"), "status": ex.get("status"),
        "startTime": ex.get("startTime"), "endTime": ex.get("endTime"),
        "trigger": {"type": trig.get("type"), "user": trig.get("user"), "parameters": trig.get("parameters")},
        "stages": [{k: s.get(k) for k in ("id", "refId", "name", "type", "status", "startTime", "endTime")}
                   for s in ex.get("stages") or []],
    }


CONTEXT_LIMIT = 1024


def slim_content(content):
    if not isinstance(content, dict):
        return content
    out = dict(content)
    if "execution" in out:
        ex = out.pop("execution")
        out["execution"] = summarize_execution(ex) if isinstance(ex, dict) else ex
        out["executionSha256"] = canon_sha(ex)
    ctx = out.get("context")
    if isinstance(ctx, dict) and len(json.dumps(ctx, separators=(",", ":"))) > CONTEXT_LIMIT:
        out["context"] = {"_slimmed": True, "keys": sorted(ctx), "contextSha256": canon_sha(ctx)}
    return out


def slim_event(event: dict, flatten: bool) -> dict:
    out = dict(event)
    content = out.get("content")
    if flatten and isinstance(content, str):
        try:
            out["content"] = json.dumps(slim_content(json.loads(content)), separators=(",", ":"))
        except ValueError:
            pass
    else:
        out["content"] = slim_content(content)
    return out


def slim_request(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k not in ("bodyText", "bodyJson")}
    text = r.get("bodyText") or ""
    out["bodyTextLength"] = len(text.encode())
    out["bodyTextSha256"] = hashlib.sha256(text.encode()).hexdigest()
    body = r.get("bodyJson")
    if body is None and r.get("bodyIsJson"):
        body = json.loads(text)
    flatten = "/flatten" in r.get("path", "")
    if isinstance(body, dict):
        if "/wrap" in r.get("path", "") and isinstance(body.get("payload"), dict):
            body = {**body, "payload": slim_event(body["payload"], flatten)}
        else:
            body = slim_event(body, flatten)
    out["bodyJson"] = body
    return out


COMPACT_PREFIXES = ("stages/", "features/")


def compact_echo(data: dict) -> dict:
    """Session-2 rule (stages/ only): the wrap/flatten/toggle deliveries are byte-for-byte
    transformations of the plain one (recorded in full in session 1 and echo/examples), so only
    /echo/plain/ requests are kept; the execution summary drops the per-stage list (the polling
    file has stage statuses) and keeps stageCount plus a sha256 of that list."""
    out = slim_echo(data)
    reqs = out["requests"]
    plain = [r for r in reqs if r.get("path", "").startswith("/echo/plain")]
    for r in plain:
        content = (r.get("bodyJson") or {}).get("content")
        ex = content.get("execution") if isinstance(content, dict) else None
        if isinstance(ex, dict) and "stages" in ex:
            stages = ex.pop("stages")
            ex["stageCount"] = len(stages)
            ex["stagesSha256"] = canon_sha(stages)
    counts: dict[str, int] = {}
    for r in reqs:
        counts[r.get("path", "")] = counts.get(r.get("path", ""), 0) + 1
    out["_note"] += ("; session-2 compact rule: only /echo/plain/ kept (counts per endpoint in "
                     "deliveriesPerEndpoint), execution.stages -> stageCount + stagesSha256")
    out["deliveriesPerEndpoint"] = counts
    out["requests"] = plain
    return out


def slim_echo(data: dict) -> dict:
    out = {"_note": f"{MARK}: bodyText -> bodyTextLength/bodyTextSha256; content.execution -> summary + "
                    "executionSha256 (see slim.py docstring). Raw: pocs/golden/out/raw/<path>.gz"}
    out.update({k: v for k, v in data.items() if k != "requests"})
    out["requests"] = [slim_request(r) for r in data.get("requests", [])]
    return out


def event_type(r: dict) -> tuple[str, str] | None:
    path = r.get("path", "")
    cfg = next((c for c in ("plain", "wrap", "flatten") if f"/echo/{c}" in path), None)
    if not cfg:
        return None
    body = r.get("bodyJson") or json.loads(r.get("bodyText") or "null") or {}
    event = body.get("payload", body) if cfg == "wrap" else body
    details = event.get("details")
    if isinstance(details, str):
        details = json.loads(details)
    return cfg, (details or {}).get("type", "unknown")


def write_examples(raw_echo: dict[str, dict]) -> int:
    best: dict[tuple[str, str], tuple[int, str, dict]] = {}
    for rel in EXAMPLE_SOURCES:
        data = raw_echo.get(rel)
        if not data:
            continue
        for r in data["requests"]:
            key = event_type(r)
            if not key:
                continue
            size = len(r.get("bodyText") or "")
            if key not in best or size < best[key][0]:
                best[key] = (size, rel, r)
    out = FIXTURES / "echo" / "examples"
    shutil.rmtree(out, ignore_errors=True)
    for (cfg, etype), (_, rel, r) in sorted(best.items()):
        entry = {k: v for k, v in r.items() if k != "bodyJson"}
        doc = {"_note": f"{MARK}: one complete, unmodified sink request (raw bodyText) for event type "
                        f"{etype} on the {cfg} endpoint; smallest such request in {rel}",
               "source": rel, "request": entry}
        dest = out / cfg / (etype.replace(":", "_") + ".json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return len(best)


def filter_case_hooks(gz: Path, data: dict) -> dict:
    """Keep only requests to the webhook URLs of this case's own pipeline.

    The sink window of a failure case can contain requests from other executions that were
    still retrying (see docs/poc-findings/golden.md); they are dropped here, counted, and
    remain in the raw file.
    """
    from urllib.parse import urlsplit

    pipe_gz = gz.parent / "pipeline.json.gz"
    if not pipe_gz.exists():
        return data
    with gzip.open(pipe_gz, "rb") as fh:
        pipeline = json.loads(fh.read())
    urls = [st.get("url") for st in pipeline.get("stages", []) if st.get("type") == "webhook"]
    urls += [(pipeline.get("variables") or {}).get("callbackUrl")]
    paths = {urlsplit(u).path for u in urls if u and "${" not in u}
    kept = [r for r in data["requests"] if r["path"] in paths]
    return {"_note": f"{MARK}: only requests to this case's webhook path(s) {sorted(paths)} are kept; "
                     f"{len(data['requests']) - len(kept)} requests from other executions in the same "
                     "time window were dropped (raw: pocs/golden/out/raw/<path>.gz)",
            **{k: v for k, v in data.items() if k != "requests"}, "requests": kept}


def summarize_list_exchange(data: dict) -> dict:
    """GET /applications/{app}/pipelines repeats full executions; one complete example is kept
    (stages/pipeline/child-success-wait), the others keep request/status/headers and a
    per-execution summary plus sha256 of each full execution."""
    out = dict(data)
    resp = dict(out["response"])
    body = resp.get("body")
    if isinstance(body, list):
        resp["body"] = [{**summarize_execution(e), "executionSha256": canon_sha(e)} for e in body]
    out["response"] = resp
    out["_note"] = (f"{MARK}: response.body executions -> summary + executionSha256; the complete "
                    "shape is in stages/pipeline/child-success-wait/04-executions-list.json")
    return out


def slim_polling(data: dict) -> dict:
    """Keep the first poll, every poll whose execution/stage/task statuses differ from the
    previous poll, and the last poll; each kept entry carries its original pollIndex."""
    polls = data.get("polls", [])
    kept, prev = [], None
    for i, entry in enumerate(polls):
        key = json.dumps([entry.get("http"), entry.get("status"), entry.get("stages")], sort_keys=True)
        if i == 0 or i == len(polls) - 1 or key != prev:
            kept.append({"pollIndex": i, **entry})
        prev = key
    return {"_note": f"{MARK}: of {len(polls)} polls (one per second), only the first, the last and those "
                     "whose execution/stage/task statuses changed are kept, with their pollIndex; "
                     "raw: pocs/golden/out/raw/<path>.gz",
            **{k: v for k, v in data.items() if k != "polls"}, "totalPolls": len(polls), "polls": kept}


def slim() -> None:
    raw_echo: dict[str, dict] = {}
    for gz in sorted(RAW.rglob("*.gz")):
        rel = gz.relative_to(RAW).as_posix()[:-3]
        if not selected(rel):
            continue
        dest = FIXTURES / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(gz, "rb") as fh:
            data = fh.read()
        if rel.startswith("failures/") and rel.endswith("-webhook-requests.json"):
            dest.write_text(json.dumps(filter_case_hooks(gz, json.loads(data)), indent=2, ensure_ascii=False) + "\n")
        elif (rel.startswith("stages/pipeline/") and rel.endswith("-executions-list.json")
              and not rel.startswith("stages/pipeline/child-success-wait/")):
            dest.write_text(json.dumps(summarize_list_exchange(json.loads(data)), indent=2, ensure_ascii=False) + "\n")
        elif rel.endswith("-polling.json"):
            dest.write_text(json.dumps(slim_polling(json.loads(data)), indent=2, ensure_ascii=False) + "\n")
        elif is_echo(rel):
            parsed = json.loads(data)
            if rel in EXAMPLE_SOURCES:
                raw_echo[rel] = parsed
            fn = compact_echo if rel.startswith(COMPACT_PREFIXES) else slim_echo
            dest.write_text(json.dumps(fn(parsed), indent=1, ensure_ascii=False) + "\n")
        else:
            dest.write_bytes(data)
    if ONLY:
        print(f"slimmed {ONLY} only (echo/examples untouched)")
        return
    n = write_examples(raw_echo)
    print(f"slimmed; {n} echo examples")


def check() -> None:
    files = sorted((f.stat().st_size, f) for f in FIXTURES.rglob("*") if f.is_file())
    total = sum(s for s, _ in files)
    print(f"committed set: {total / 1e6:.1f} MB in {len(files)} files")
    for size, f in reversed(files[-10:]):
        print(f"{size / 1e3:9.0f} KB  {f.relative_to(FIXTURES)}")


if __name__ == "__main__":
    if "--only" in sys.argv:
        # e.g. --only stages/ expressions-stages/ : archive and slim just these prefixes, so the
        # first session's committed files are never rewritten.
        ONLY = tuple(a for a in sys.argv[sys.argv.index("--only") + 1:] if not a.startswith("--"))
    if "--check" not in sys.argv:
        print(f"archived {archive()} raw files into {RAW}")
        slim()
    check()
