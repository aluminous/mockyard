"""One case: a golden folder replayed against a target and compared with what it recorded.

A golden folder (``fixtures/spinnaker/1.25.4/<case>/``) is the case's data: the requests in
order with their times (``_exchanges.json`` and the files it names) and, per execution
``<label>``, what the capture saw afterwards: ``<label>-final.json``, ``-polling.json``,
``-echo-events.json``, ``-webhook-requests.json``, ``-objects*.yaml``. What the folder cannot
say (set-up, waivers with their reasons) stands in ``cases/spinnaker.yaml``.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .compare import Comparison, compare
from .targets import GHES, GITEA, ROOT

FIX = ROOT / "fixtures" / "spinnaker" / "1.25.4"
CASES = Path(__file__).parent / "cases" / "spinnaker.yaml"
ID = re.compile(r"0[0-9A-HJKMNP-TV-Z]{25}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|"
                r"\b[0-9a-f]{40}\b")
HEADERS = ("content-type", "x-content-type-options", "cache-control", "x-frame-options",
           "access-control-allow-origin")
CLUSTERS_OWN = re.compile(r"(ReplicaSet|Pod|ServiceAccount)/|ConfigMap/kube-root-ca.crt$")
"""Objects the capture's cluster created by itself."""


def read(ref: str) -> Any:
    """``<file under fixtures/spinnaker/1.25.4>[#<key>.<key>]``."""
    name, _, keys = ref.partition("#")
    text = (FIX / name).read_text()
    value = json.loads(text) if name.endswith(".json") else text
    for key in keys.split(".") if keys else ():
        value = value[key]
    return value


@dataclass
class Check:
    """One comparison: ``what`` was compared, how many values matched, what differs."""

    group: str
    what: str
    matched: int
    leaves: int
    waived: list[str] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)


@dataclass
class Case:
    name: str
    extra: Mapping[str, Any]
    all_waivers: list[Mapping[str, str]]

    @property
    def dir(self) -> Path:
        return FIX / self.name

    @cached_property
    def index(self) -> dict[str, Any]:
        return dict(read(f"{self.name}/_exchanges.json"))

    @cached_property
    def finals(self) -> dict[str, dict[str, Any]]:
        """label -> the recorded final execution."""
        found = {p.name.removesuffix("-final.json"): json.loads(p.read_text())
                 for p in sorted(self.dir.glob("[!0-9]*-final.json"))}
        return {label: doc.get("body", doc) for label, doc in found.items()}

    @cached_property
    def types(self) -> set[str]:
        """Stage types the recorded executions ran."""
        return {s["type"] for ex in self.finals.values() for s in ex["stages"]}

    def replay(self, target: Any) -> Replay:
        return Replay(self, target)

    def exchange(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        return dict(json.loads((self.dir / entry["file"]).read_text()))

    def waivers(self, what: str) -> list[tuple[str, str]]:
        return [(w.get("path", "^"), w["reason"])
                for w in [*self.all_waivers, *self.extra.get("waivers", ())]
                if fnmatch.fnmatch(what, w.get("in", "*"))]


def load_cases(target: str = "emulator") -> dict[str, Case]:
    """Every golden folder with recorded exchanges, plus what ``cases/spinnaker.yaml`` adds
    (without the waivers meant for another ``target``)."""
    data = yaml.safe_load(CASES.read_text())
    folders = sorted(str(p.parent.relative_to(FIX)) for p in FIX.rglob("_exchanges.json")
                     if json.loads(p.read_text())["exchanges"])
    unused = set(data["cases"]) - {f for f in folders} - {
        k for k in data["cases"] if fnmatch.filter(folders, k)}
    if unused:
        raise ValueError(f"{CASES}: no golden folder for {', '.join(sorted(unused))}")
    out = {}
    for name in folders:
        extra: dict[str, Any] = {}
        for pattern, more in data["cases"].items():  # a pattern first, then the case's own
            if fnmatch.fnmatch(name, pattern):
                extra = {**extra, **more, "waivers": [
                    *extra.get("waivers", ()),
                    *(w for w in more.get("waivers", ()) if w.get("target", target) == target)]}
        out[name] = Case(name, extra, data["waivers"])
    return out


class Replay:
    def __init__(self, case: Case, target: Any) -> None:
        self.case = case
        self.target = target
        self.ids: dict[str, str] = {}
        """recorded id or git commit -> the target's"""
        self.started = 0.0
        """When the capture ran the case."""
        self.checks: list[Check] = []

    # ------------------------------------------------------------------------ running

    def run(self) -> list[Check]:
        self.target.begin(self._deployer())
        for name in self.case.extra.get("after", ()):
            before = Replay(load_cases()[name], self.target)
            before.play()
            self.ids.update(before.ids)
            before.finish()
            self.target.advance(35, 0)  # Echo reads the saved pipelines every 30 s
        self.play()
        self.finish()
        self.check_finals()
        self.check_objects()
        self.check_webhooks()
        self.check_expressions()
        return self.checks

    def finish(self) -> None:
        done = set(self.executions().values())
        self.target.finish(sorted(done))
        if started := set(self.executions().values()) - done:  # by a webhook or a stage
            self.target.finish(sorted(started))

    def play(self) -> None:
        self._set_up()
        last = None
        for entry in self.case.index["exchanges"]:
            ex = self.case.exchange(entry)
            start = datetime.fromisoformat(ex["startedAt"]).timestamp()
            duration = ex["elapsedMs"] / 1000
            self.started = self.started or start
            self.target.advance(max(0.0, start - (last or start)), duration)
            last = start + duration
            for prefix, rule in self.case.extra.get("sink", {}).get(entry["file"], {}).items():
                self.target.control(prefix, rule)
            self._exchange(entry["file"], ex)

    def _exchange(self, name: str, ex: Mapping[str, Any]) -> None:
        req, rec = ex["request"], ex["response"]
        method, path = req["method"], req["path"]
        body = rec.get("body")
        self._learn_ids(path + json.dumps(req.get("body")), body if isinstance(body, list)
                        else [])
        path = self.map(path)
        body = req.get("body")
        kw: dict[str, Any] = {"headers": {k: v for k, v in req["headers"]
                                          if k.lower().startswith("x-spinnaker")}}
        if isinstance(body, str):
            kw |= {"content": body, "headers": {"content-type": "application/json"}}
        elif body is not None:
            body = json.loads(self.map(json.dumps(body)))
            if path == "/pipelines" and isinstance(body, dict) and body.get("id") not in \
                    self.ids.values():
                body.pop("id", None)  # saved before in the capture, new here
            kw["json"] = body
        saves = method in ("POST", "DELETE") and not path.startswith(("/pipelines/",
                                                                      "/webhooks/"))
        if saves:
            with self.target.passing():
                resp = self.target.gate.request(method, path, **kw)
            self.target.advance(5, 0)  # the capture waited until it could read what it saved
        else:
            resp = self.target.gate.request(method, path, **kw)
        got = resp.json() if "json" in resp.headers.get("content-type", "") and resp.content \
            else (resp.text or None)
        if method == "GET" and isinstance(rec.get("body"), list):
            rec["body"] = [e for e in rec["body"] if not self._earlier(e, self.started)]
            if isinstance(got, list):
                got = [e for e in got if not self._earlier(e, self.target.began)]
            got = [reduced(a, r) for a, r in zip(got, rec["body"], strict=True)] \
                if len(got) == len(rec["body"]) else got
        if renamed := list(self._pair(rec.get("body"), got)):
            self.checks.append(Check("exchanges", f"{name} ids", 0, len(renamed), [], renamed))
        self._check_first_snapshot(rec.get("body"))
        headers = dict(rec["headers"])
        self.compare("exchanges", name, {
            "status": rec["status"], "headers": {h: headers.get(h) for h in HEADERS},
            "body": rec.get("body")}, {
            "status": resp.status_code, "headers": {h: resp.headers.get(h) for h in HEADERS},
            "body": got})

    def _earlier(self, item: Any, began: float) -> bool:
        """An execution of the capture's (or the target's) earlier cases, in a listing."""
        return isinstance(item, dict) and item.get("type") == "PIPELINE" and \
            item["id"] not in self.ids and ulid_time(item["id"]) < began

    def map(self, text: str) -> str:
        return str(self.target.rewrite(ID.sub(lambda m: self.ids.get(m[0], m[0]), text)))

    def _pair(self, rec: Any, act: Any) -> Iterator[str]:
        """Learn the target's ids from an answer (``id``, ``ref``); yields what it calls by
        another id than before: a listing in another order, another execution."""
        if isinstance(rec, dict) and isinstance(act, dict):
            for key in ("id", "ref"):
                if isinstance(rec.get(key), str) and isinstance(act.get(key), str):
                    theirs, mine = (x[key].rsplit("/", 1)[-1] for x in (rec, act))
                    if self.ids.setdefault(theirs, mine) != mine:
                        yield f"{key}: expected {self.ids[theirs]}, got {mine}"
            for k in rec.keys() & act.keys():
                yield from self._pair(rec[k], act[k])
        elif isinstance(rec, list) and isinstance(act, list) and len(rec) == len(act):
            for a, b in zip(rec, act, strict=True):
                yield from self._pair(a, b)

    def _learn_ids(self, text: str, listed: list[Any]) -> None:
        """Ids a request names that no answer has told yet: pipeline configs (by name) and
        stages (by refId), as a recorded execution shows them."""
        unknown = {i for i in ID.findall(text) if i not in self.ids}
        for ex in [*self.case.finals.values(), *(e for e in listed if isinstance(e, dict)
                                                 and "pipelineConfigId" in e)]:
            if ex["pipelineConfigId"] in unknown:
                configs = self.target.gate.get(
                    f"/applications/{ex['application']}/pipelineConfigs").json()
                self.ids.update((ex["pipelineConfigId"], c["id"]) for c in configs
                                if c["name"] == ex["name"])
            if ex["id"] in self.ids and unknown & {s["id"] for s in ex["stages"]}:
                mine = {s["refId"]: s["id"] for s in self.target.gate.get(
                    f"/pipelines/{self.ids[ex['id']]}").json()["stages"]}
                self.ids |= {s["id"]: mine[s["refId"]] for s in ex["stages"]
                             if s["refId"] in mine}

    def executions(self) -> dict[str, str]:
        """label -> the target's execution. A webhook's or a ``pipeline`` stage's execution is
        named by no answer: the new ones of the application, in order."""
        missing = {ex["id"]: ex["application"] for ex in self.case.finals.values()
                   if ex["id"] not in self.ids}
        for app in set(missing.values()):
            listed = self.target.gate.get(f"/applications/{app}/pipelines",
                                          params={"limit": 50, "expand": "false"}).json()
            fresh = sorted({e["id"] for e in listed if ulid_time(e["id"]) >= self.target.began}
                           - set(self.ids.values()))
            self.ids |= dict(zip(sorted(i for i, a in missing.items() if a == app), fresh,
                                 strict=False))
        return {label: self.ids[ex["id"]] for label, ex in self.case.finals.items()
                if ex["id"] in self.ids}

    # ------------------------------------------------------------------------- set-up

    def _deployer(self) -> dict[str, Any]:
        """The recording deployer at the start of the case: the objects the capture's cluster
        held (``before-objects*.yaml``, one cluster behind both accounts)."""
        first = [*self.case.extra.get("after", ()), self.case.name][0]
        objects = [o for p in sorted((FIX / first).glob("before-objects*.yaml"))
                   for o in documents(p.read_text())]
        return {"objects": {a: objects for a in ("target-a", "target-b")},
                **self.case.extra.get("deployer", {})}

    def _set_up(self) -> None:
        gate, extra = self.target.gate, self.case.extra
        saves = [e["request"]["body"] for e in map(self.case.exchange,
                                                   self.case.index["exchanges"])
                 if e["request"]["path"] == "/pipelines"]
        apps = {b["application"] for b in saves if isinstance(b, dict) and "application" in b}
        with self.target.passing():
            for app in extra.get("applications", sorted(apps)):
                if gate.get(f"/applications/{app}").status_code == 404:
                    gate.post(f"/applications/{app}/tasks", json={"job": [{
                        "type": "createApplication", "user": "golden", "application": {
                            "name": app, "email": "golden@example.invalid",
                            "cloudProviders": "kubernetes", "instancePort": 80}}],
                        "application": app, "description": f"Create Application: {app}"})
            for ref in extra.get("templates", [f"{self.case.name}/template.json"] if (
                    self.case.dir / "template.json").exists() else ()):
                template = {k: v for k, v in read(ref).items()
                            if k not in ("lastModifiedBy", "updateTs")}
                known = gate.get(f"/v2/pipelineTemplates/{template['id']}").status_code == 200
                gate.post("/v2/pipelineTemplates/" + (f"update/{template['id']}" if known else
                                                      "create"),
                          json=json.loads(self.target.rewrite(json.dumps(template))))
            for doc in [*map(read, extra.get("pipelines", ())), *extra.get("children", ())]:
                stages = [{**{k: s[k] for k in ("refId", "requisiteStageRefIds", "type",
                                                "name")}, **s.get("context", s)}
                          for s in doc["stages"]]
                config = {k: doc[k] for k in ("application", "name", "parameterConfig")
                          if k in doc}
                gate.post("/pipelines", json=json.loads(self.target.rewrite(json.dumps(
                    {**config, "stages": stages}))))
        self.target.advance(5, 0)
        for doc in extra.get("children", ()):
            self.ids[doc["configId"]] = gate.get(
                f"/applications/{doc['application']}/pipelineConfigs/{doc['name']}").json()["id"]
        if self.target.name == "emulator":
            self._serve_files()

    def _serve_files(self) -> None:
        """What Clouddriver and Rosco fetched in the capture: ``http/file`` manifests (as the
        recorded execution shows them, or named by the case), a git repository, GHES answers."""
        sink, extra = self.target.sink, self.case.extra
        for spec in extra.get("serve", ()):
            text = read(spec["file"])
            for old, new in spec.get("replace", {}).items():
                text = text.replace(old, new)
            sink.files[self._path(spec["url"])] = text
        for stage in (s for ex in self.case.finals.values() for s in ex["stages"]):
            art = stage["context"].get("manifestArtifact") or {}
            fetched = (stage.get("outputs") or {}).get("manifests") or \
                stage["context"].get("manifests")
            ref = str(art.get("reference") or "")
            if art.get("type") == "http/file" and ref.startswith(GITEA) and fetched:
                sink.files.setdefault(self._path(ref), yaml.safe_dump_all(fetched,
                                                                          sort_keys=False))
        if git := extra.get("git"):
            commit, files = git_repository(read(git["files"]))
            self.ids[git["commit"]] = commit
            sink.files |= {f"/harness/golden-kustomize.git/{k}": v for k, v in files.items()}
        if "recorded" in extra:
            sink.recorded += json.loads(json.dumps(read(extra["recorded"])["requests"])
                                        .replace(GHES, sink.url))

    @staticmethod
    def _path(url: str) -> str:
        return urlsplit(url).path

    # ------------------------------------------------------------------------- checks

    def compare(self, group: str, what: str, rec: Any, act: Any) -> Comparison:
        c = compare(rec, act, waivers=self.case.waivers(what))
        self.checks.append(Check(group, what, c.matched, c.leaves, c.waived,
                                 [str(d) for d in c.diffs]))
        return c

    def _check_first_snapshot(self, answer: Any) -> None:
        """After a trigger: the execution as created, where the capture's first look at it was
        early enough."""
        ref = str(answer.get("ref")) if isinstance(answer, dict) else ""
        for label, final in self.case.finals.items():
            for path in self.case.dir.glob(f"{label}-snapshots/001-*.json"):
                stages = json.loads(path.read_text())["stages"]
                if ref.endswith(final["id"]) and self.target.name == "emulator" and all(
                        s["status"] == "NOT_STARTED" for s in stages):
                    now = self.target.gate.get(f"/pipelines/{self.ids[final['id']]}").json()
                    self.compare("first snapshot", f"{label}-snapshots/{path.name}", stages,
                                 now["stages"])

    def check_finals(self) -> None:
        mine = self.executions()
        expected = self.case.index.get("newExecutions")
        if expected is not None:
            app = next(iter(self.case.extra.get("applications", ["artexpr"])))
            listed = self.target.gate.get(f"/applications/{app}/pipelines",
                                          params={"limit": 50, "expand": "false"}).json()
            if self.target.name == "emulator":
                self.compare("triggered executions", "count", len(expected), len(listed))
        sent = [(*echo_event(r), r) for r in self.target.requests()
                if r["path"].startswith("/echo/")]
        for label, rec in self.case.finals.items():
            if label not in mine:
                self.compare("executions", f"{label}-final.json", rec["id"], None)
                continue
            act = self.target.gate.get(f"/pipelines/{mine[label]}").json()
            self.compare("executions", f"{label}-final.json", rec, act)
            self.compare("key order", f"{label}-final.json trigger", list(rec["trigger"]),
                         list(act["trigger"]))
            self._check_polling(label, mine[label])
            self._check_echo(label, rec["id"], mine[label], sent)
        self._check_echo_examples(sent)

    def _check_polling(self, label: str, eid: str) -> None:
        """Every status the capture's 1 s polling saw of the execution and of each stage (with
        its tasks) occurs here, in the same order."""
        path = self.case.dir / f"{label}-polling.json"
        states = self.target.states(eid) if path.exists() else None
        if states is None:
            return
        polls = json.loads(path.read_text())["polls"]
        rec = [(p["status"], {s["refId"]: (s["status"], [list(t) for t in s["tasks"]])
                              for s in p["stages"]}) for p in polls]
        act = [(status, {s["refId"]: (s["status"], s["tasks"]) for s in stages})
               for status, stages in states]
        diffs = []
        if not in_order([s for s, _ in rec], [s for s, _ in act]):
            diffs.append(f"execution: polled {steps(s for s, _ in rec)}, went through "
                         f"{steps(s for s, _ in act)}")
        waivers = self.case.waivers(path.name)
        waived: list[str] = []
        for ref in dict.fromkeys(r for _, stages in rec for r in stages):
            want = [s[ref] for _, s in rec if ref in s]
            got = [s[ref] for _, s in act if ref in s]
            if not in_order(want, got):
                reason = next((r for p, r in waivers if re.search(p, f"[{ref}]")), None)
                if reason:
                    waived.append(f"[{ref}]: {reason}")
                else:
                    diffs.append(f"stage {ref}: polled {steps(want)}, went through "
                                 f"{steps(got)}")
        self.checks.append(Check("status sequences", path.name, len(rec) - len(diffs), len(rec),
                                 waived, diffs))

    def _check_echo(self, label: str, recorded: str, mine: str, sent: list[Any]) -> None:
        """Per endpoint the same events (type, stage, task), however often attempted."""
        path = next((p for p in (self.case.dir / f"{label}-echo-{kind}.json"
                                 for kind in ("events", "requests")) if p.exists()), None)
        if path is None:
            return
        rec = [(*echo_event(r), r) for r in json.loads(path.read_text())["requests"]
               if r["path"].startswith("/echo/")]
        waivers = self.case.waivers(path.name)
        for endpoint in ("plain", "wrap", "flatten", "toggle"):
            want, got = (Counter(name for e, name, r in events
                                 if e == eid and r["path"] == f"/echo/{endpoint}/")
                         for events, eid in ((rec, recorded), (sent, mine)))
            if not want:
                continue
            if not any(n.startswith(("orca:pipeline:complete", "orca:pipeline:failed"))
                       for n in want):
                got &= want  # the capture stopped listening before the end of the run
            waived: list[str] = []
            diffs: list[str] = []
            for name in sorted({*(want - got), *(got - want)}):
                text = f"{endpoint}: {name}: {got[name]} times, recorded {want[name]}"
                reason = next((r for p, r in waivers if re.search(p, name)), None)
                waived.append(f"{name}: {reason}") if reason else diffs.append(text)
            total = sum(want.values())
            self.checks.append(Check("echo events", path.name,
                                     sum((want & got).values()), total, waived, diffs))

    def _check_echo_examples(self, sent: list[Any]) -> None:
        """Complete recorded deliveries, one per endpoint and event type, field by field."""
        for path in sorted((FIX / "echo" / "examples").glob("*/*.json")):
            example = json.loads(path.read_text())
            if not example["source"].startswith(f"{self.case.name}/"):
                continue
            endpoint, what = path.parent.name, f"echo/examples/{path.parent.name}/{path.name}"
            act = next((r for _, name, r in sent if r["path"] == f"/echo/{endpoint}/"
                        and name.split(" ")[0].replace(":", "_") == path.stem), None)
            if act is None:
                self.compare("echo examples", what, "sent", None)
                continue
            rec = example["request"]
            bodies = [json.loads(r["bodyText"]) for r in (rec, act)]
            order = [list(b) for b in bodies]
            for body in bodies:
                body.update({k: json.loads(v) for k, v in body.items()
                             if k in ("details", "content") and isinstance(v, str)})
            self.compare("echo examples", what,
                         {"keys": order[0], "headers": sent_headers(rec), "body": bodies[0]},
                         {"keys": order[1], "headers": sent_headers(act), "body": bodies[1]})

    def check_webhooks(self) -> None:
        """Every request to the sink outside Echo's: method, headers in order, body."""
        files = sorted(self.case.dir.glob("*-webhook-requests.json"))
        rec = [r for p in files for r in json.loads(p.read_text())["requests"]]
        if "recorded" in self.case.extra:
            rec += read(self.case.extra["recorded"])["requests"]
        if not files and not rec:
            return
        known = {urlsplit(r["path"]).path for r in rec}
        act = [r for r in self.target.requests()
               if r["path"].startswith("/hook") or r["path"] in known]
        for path in sorted(known | {r["path"] for r in act}):
            # two artifact accounts read the same path at the same time: in any order
            want, got = (sorted((r for r in rs if urlsplit(r["path"]).path == path),
                                key=lambda r: [k for k, _ in sent_headers(r)])
                         for rs in (rec, act))
            if len(want) != len(got):
                self.compare("webhook requests", f"{path} count", len(want), len(got))
            for a, b in zip(want, got, strict=False):
                self.compare("webhook requests", path, *(
                    {"method": r["method"], "query": urlsplit(r["path"]).query or
                     r.get("query", ""), "headers": sent_headers(r),
                     "body": r.get("bodyJson"), "keys": list(r["bodyJson"])
                     if isinstance(r.get("bodyJson"), dict) else None} for r in (a, b)))

    def check_objects(self) -> None:
        """The recorded namespaces after the last run: what the executions applied is there
        with the recorded labels, annotations and references, and nothing else is."""
        label = list(self.case.finals)[-1] if self.case.finals else ""
        files = [p for p in sorted(self.case.dir.glob(f"{label}-objects*.yaml"))]
        have = self.target.objects() if files else None
        if have is None:
            return
        objects, ledger = have
        for path in files:
            recorded = {key(o): o for o in documents(path.read_text()) if applied(o)}
            before = {key(o) for p in self.case.dir.glob("before-objects*.yaml")
                      for o in documents(p.read_text())}
            spaces = {ns for _, ns, _ in recorded} or {
                path.stem.split("-objects-", 1)[-1]}
            own = {(r["kind"], r["namespace"], r["name"]): r["account"] for r in ledger
                   if r["namespace"] in spaces and r["kind"] != "Pod"}
            accounts = set(own.values()) or {"target-a"}
            mine = {key(o): o for a in accounts for o in objects.get(a, ())
                    if key(o)[1] in spaces and applied(o)}
            self.compare("applied objects", path.name, {
                "objects": sorted("/".join(k) for k in recorded if k in mine or k not in before),
                "applied": sorted("/".join(k) for k in recorded if k in own
                                  or k not in before)}, {
                "objects": sorted("/".join(k) for k in mine),
                "applied": sorted("/".join(k) for k in own)})
            for k in sorted(recorded.keys() & mine.keys()):
                self.compare("applied objects", f"{path.name} {k[0]}/{k[2]}",
                             marks(recorded[k]), marks(mine[k]))

    def check_expressions(self) -> None:
        """``GET /pipelines/{id}/evaluateExpression`` for every recorded expression."""
        spec = self.case.extra.get("evaluate_expression")
        if not spec:
            return
        eid = self.executions()[spec["execution"]]
        for e in read(spec["file"])["entries"]:
            if rec := e.get("gateEvaluateExpression"):
                resp = self.target.gate.get(
                    f"/pipelines/{eid}/evaluateExpression",
                    params={"expression": self.target.rewrite(e["expression"])})
                self.compare("evaluateExpression", e["id"],
                             {"status": rec["httpStatus"], "body": rec["body"]},
                             {"status": resp.status_code, "body": resp.json()})


# --------------------------------------------------------------------------- helpers


def documents(text: str) -> Iterator[dict[str, Any]]:
    for doc in yaml.safe_load_all(text):
        yield from (doc or {}).get("items", [doc] if doc else [])


def key(obj: Mapping[str, Any]) -> tuple[str, str, str]:
    meta = obj["metadata"]
    return str(obj["kind"]), str(meta.get("namespace") or ""), str(meta["name"])


def reduced(act: Any, rec: Any) -> Any:
    """The capture kept only an outline of long listings (marked by ``executionSha256``)."""
    if not isinstance(rec, dict) or not isinstance(act, dict):
        return act
    if "executionSha256" not in rec:
        return act

    def like(a: Any, r: Any) -> Any:
        if isinstance(r, dict) and isinstance(a, dict):
            return {k: like(a.get(k), v) for k, v in r.items()}
        if isinstance(r, list) and isinstance(a, list) and len(r) == len(a):
            return [like(x, y) for x, y in zip(a, r, strict=True)]
        return a

    return {**like(act, rec), "executionSha256": rec["executionSha256"]}


def applied(obj: Mapping[str, Any]) -> bool:
    return not CLUSTERS_OWN.match(f"{obj['kind']}/{obj['metadata']['name']}")


def ulid_time(ulid: str) -> float:
    """When an execution id was made (its first 10 characters are the time)."""
    return sum("0123456789ABCDEFGHJKMNPQRSTVWXYZ".index(c) << 5 * i
               for i, c in enumerate(reversed(ulid[:10]))) / 1000


def marks(obj: Mapping[str, Any]) -> dict[str, Any]:
    """What Spinnaker writes into an object: labels, annotations, versioned references."""
    def of(meta: Mapping[str, Any]) -> dict[str, Any]:
        return {"labels": meta.get("labels") or {}, "annotations": {
            k: v for k, v in (meta.get("annotations") or {}).items()
            if k != "deployment.kubernetes.io/revision"}}  # the Deployment controller's

    out = of(obj["metadata"])
    template = (obj.get("spec") or {}).get("template")
    if template and obj["kind"] != "Job":  # the Job controller labels its template
        spec = template["spec"]
        out["template"] = {
            **of(template.get("metadata") or {}),
            "env": [[e.get("valueFrom") for e in c.get("env") or ()]
                    for c in spec["containers"]],
            "envFrom": [c.get("envFrom") for c in spec["containers"]],
            "volumes": [(v.get("configMap") or v.get("secret") or {}).get("name")
                        for v in spec.get("volumes") or ()]}
    return out


def echo_event(req: Mapping[str, Any]) -> tuple[str | None, str]:
    """``(execution id, "type stage task")`` of a delivery, whatever the endpoint's shape."""
    body = req.get("bodyJson") or {}
    body = body.get("payload", body)
    details, content = (json.loads(v) if isinstance(v, str) else v or {}
                        for v in (body.get("details"), body.get("content")))
    eid = content.get("executionId") or (content.get("execution") or {}).get("id")
    return eid, " / ".join(str(v) for v in (details.get("type"), content.get("name"),
                                            content.get("taskName")) if v)


def sent_headers(req: Mapping[str, Any]) -> list[list[str]]:
    """In order, without ``Host`` (h11 always writes it first, OkHttp after the body headers)
    and ``Content-Length`` (it changes with the host names in the body)."""
    return [[k, v] for k, v in req["headers"] if k not in ("Host", "Content-Length")]


def in_order(needle: list[Any], hay: list[Any]) -> bool:
    it = iter(steps(hay))
    return all(any(x == y for y in it) for x in steps(needle))


def steps(seq: Any) -> list[Any]:
    """Without repetitions."""
    out: list[Any] = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    return out


def git_repository(files: Mapping[str, str]) -> tuple[str, dict[str, bytes]]:
    """A bare repository with ``files`` in one commit: ``(commit, its files)``, ready for a
    plain web server (git's dumb HTTP protocol)."""
    with tempfile.TemporaryDirectory() as tmp:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-c", "user.name=golden", "-c", "user.email=golden@example.invalid",
                 *args], cwd=tmp, check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-q", "-b", "main")
        for name, text in files.items():
            path = Path(tmp, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", "files")
        git("update-server-info")
        root = Path(tmp, ".git")
        return git("rev-parse", "HEAD"), {str(p.relative_to(root)): p.read_bytes()
                                          for p in root.rglob("*") if p.is_file()}
