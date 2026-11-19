"""Analysis verdicts on demand: the metric source of an AnalysisTemplate that a test flips.

Written by `mockyard rollouts verdict-mock` (docs/testing.md, "Analysis verdicts"). Each
verdict has a key (a template argument, e.g. the cluster or the app); unknown keys get the
`default` key's verdict, which starts as `pass`.

* `GET /verdict/{key}`: the `web` provider's call -> `{"key", "verdict", "value"}` (pass 1,
  fail 0, inconclusive 0.5); `hang` answers 503, so each measurement is an Error.
* `GET|POST /api/v1/query` (`query=...`, form-encoded for POST: Argo's Prometheus provider
  POSTs its queries): a Prometheus instant-vector answer with the value of the first key that
  appears in the query (else `default`).
* `PUT /control/{key}` `{"verdict": "pass"|"fail"|"inconclusive"|"hang"}` or `{"value": x}`
  (the test's lever; `yard.rollouts.verdict(...)`); `GET /control` lists them.
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs

from mockyard.mocks import Mock

VALUES = {"pass": 1.0, "fail": 0.0, "inconclusive": 0.5, "hang": None}

mock = Mock("analysis-verdict", state={"verdicts": {"default": {"verdict": "pass",
                                                                 "value": 1.0}}})


def _lookup(key: str) -> dict:
    verdicts = mock.state["verdicts"]
    return verdicts.get(key) or verdicts.get("default") or {"verdict": "pass", "value": 1.0}


@mock.get("/verdict/{key}")
def verdict(request, key: str):
    v = _lookup(key)
    if v["verdict"] == "hang":
        return {"error": f"verdict {key}: hang (measurement error, the run stays Running)"}, 503
    return {"key": key, "verdict": v["verdict"], "value": v["value"]}


def _prometheus(query: str):
    keys = sorted((k for k in mock.state["verdicts"] if k != "default" and k in query),
                  key=len, reverse=True)
    v = _lookup(keys[0] if keys else "default")
    if v["verdict"] == "hang":
        return {"status": "error", "errorType": "unavailable", "error": "hang"}, 503
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"verdict": v["verdict"]}, "value": [round(time.time(), 3),
                                                        repr(float(v["value"]))]}]}}


@mock.get("/api/v1/query")
def prom_get(request):
    return _prometheus(request.query_params.get("query", ""))


@mock.post("/api/v1/query")
async def prom_post(request):
    form = parse_qs((await request.body()).decode())
    query = (form.get("query") or [request.query_params.get("query", "")])[0]
    return _prometheus(query)


@mock.put("/control/{key}")
async def set_verdict(request, key: str):
    body = await request.json()
    if "value" in body:
        entry = {"verdict": body.get("verdict", "value"), "value": float(body["value"])}
    else:
        name = str(body.get("verdict", ""))
        if name not in VALUES:
            return {"error": f"verdict must be one of {sorted(VALUES)} or a value"}, 400
        entry = {"verdict": name, "value": VALUES[name]}
    mock.state["verdicts"][key] = entry
    return {"key": key, **entry}


@mock.get("/control")
def list_verdicts(request):
    return mock.state["verdicts"]
