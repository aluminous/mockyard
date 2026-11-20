"""A small fake Jenkins (httpx MockTransport) for client and facade unit tests.

It keeps jobs (config XML), a queue, builds, libraries and credentials, enforces CSRF crumbs
(bound to a session cookie) when `csrf` is on, and answers `scriptText` by recognising the
`// mockyard-op:` header and decoding the base64 JSON arguments, as Jenkins would see them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx

from mockyard.jenkins import scripts
from mockyard.jenkins.jobs import parse_job_config

BASE = "http://jenkins.test"


@dataclass
class FakeBuild:
    number: int
    parameters: dict[str, str]
    result: str = "SUCCESS"
    polls_until_done: int = 1
    console: str = "Started by user anonymous\nFinished: SUCCESS\n"
    artifacts: dict[str, bytes] = field(default_factory=dict)
    revision: str = "0" * 40
    timestamp: int = 1
    stages: list[dict[str, Any]] = field(default_factory=list)
    """What `wfapi/describe` lists."""
    inputs: list[dict[str, Any]] = field(default_factory=list)
    """What `wfapi/pendingInputActions` lists; answering one removes it."""
    answers: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)


@dataclass
class FakeJob:
    xml: str
    builds: dict[int, FakeBuild] = field(default_factory=dict)
    next_number: int = 1


class FakeJenkins:
    def __init__(self, *, csrf: bool = True) -> None:
        self.csrf = csrf
        self.crumb = "crumb-1"
        self.jobs: dict[str, FakeJob] = {}
        self.queue: dict[int, dict[str, Any]] = {}
        self.next_queue = 100
        self.queue_polls = 1
        """Polls a queue item answers 'waiting' before it has an executable."""
        self.cancel_next = False
        self.next_result = "SUCCESS"
        self.next_console = ""
        self.next_artifacts: dict[str, bytes] = {}
        self.next_polls = 1
        """Polls a new build answers `building` before it finishes."""
        self.queue_why = "Waiting for next available executor"
        self.queue_listing: list[dict[str, Any]] = []
        """What `/queue/api/json` lists (e.g. a `node` step's placeholder task)."""
        self.libraries: list[dict[str, Any]] = []
        self.credentials: list[dict[str, Any]] = []
        self.next_timestamp = 1
        self.next_stages: list[dict[str, Any]] = []
        self.next_inputs: list[dict[str, Any]] = []
        self.executors = 2
        self.global_env: dict[str, str] = {}
        self.reapplied = 0
        self.requests: list[httpx.Request] = []
        self.scripts: list[str] = []
        self.nodes: dict[str, dict[str, Any]] = {}
        """Agent nodes: name -> {online, temporarilyOffline, labels, description, reason}."""

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- helpers -----------------------------------------------------------------------------
    def posts(self, contains: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST" and contains in r.url.path]

    @staticmethod
    def _json(data: Any, status: int = 200, **headers: str) -> httpx.Response:
        return httpx.Response(status, json=data, headers=headers)

    @staticmethod
    def _split(path: str) -> tuple[str | None, list[str]]:
        """`/job/a/job/b%20c/rest` -> ('a/b c', ['rest'])."""
        parts = path.strip("/").split("/") if path.strip("/") else []
        names = []
        i = 0
        while i + 1 < len(parts) and parts[i] == "job":
            names.append(unquote(parts[i + 1]))
            i += 2
        return ("/".join(names) or None), parts[i:]

    def _tree(self, prefix: str = "") -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for full in sorted(self.jobs):
            if not full.startswith(prefix):
                continue
            rest = full[len(prefix):]
            head = rest.split("/", 1)[0]
            if head in seen:
                continue
            name = prefix + head
            if "/" in rest:
                seen[head] = {"name": head, "fullName": name, "url": f"{BASE}/job/{head}/",
                              "_class": "com.cloudbees.hudson.plugins.folder.Folder",
                              "jobs": self._tree(name + "/")}
            else:
                seen[head] = {"name": head, "fullName": name, "url": f"{BASE}/job/{head}/",
                              "_class": "org.jenkinsci.plugins.workflow.job.WorkflowJob"}
        return list(seen.values())

    # -- dispatch ----------------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/crumbIssuer/api/json":
            if not self.csrf:
                return httpx.Response(404, text="Not Found")
            return self._json({"crumbRequestField": "Jenkins-Crumb", "crumb": self.crumb},
                              **{"set-cookie": "JSESSIONID.x=sess; Path=/"})
        if request.method == "POST" and self.csrf:
            if request.headers.get("jenkins-crumb") != self.crumb:
                return httpx.Response(403, text="No valid crumb was included in the request")
        if path == "/computer/api/json":
            return self._json({"computer": [
                {"displayName": n, "description": v.get("description", ""),
                 "offline": not v["online"] or v["temporarilyOffline"],
                 "temporarilyOffline": v["temporarilyOffline"],
                 "offlineCauseReason": v.get("reason", ""), "numExecutors": 2, "idle": True,
                 "assignedLabels": [{"name": n}, *({"name": x} for x in v.get("labels", []))]}
                for n, v in self.nodes.items()]})
        if path == "/queue/api/json":
            return self._json({"items": self.queue_listing})
        if path == "/api/json":
            return self._json({"mode": "NORMAL", "numExecutors": 2, "jobs": self._tree()},
                              **{"x-jenkins": "2.426.1"})
        if path == "/scriptText":
            form = parse_qs(request.content.decode())
            return httpx.Response(200, text=self._script(form["script"][0]))
        if path.startswith("/queue/item/"):
            return self._queue(int(path.split("/")[3]))
        if path == "/queue/cancelItem":
            self.queue[int(request.url.params["id"])]["cancelled"] = True
            return httpx.Response(302)
        job, rest = self._split(path)
        if rest == ["createItem"] and request.method == "POST":
            name = request.url.params["name"]
            full = f"{job}/{name}" if job else name
            if full in self.jobs:
                return httpx.Response(400, text=f"A job already exists with the name '{name}'")
            self.jobs[full] = FakeJob(request.content.decode())
            return httpx.Response(200)
        if job is None or job not in self.jobs:
            return httpx.Response(404, text="Not Found")
        return self._job(request, job, rest)

    def _job(self, request: httpx.Request, name: str, rest: list[str]) -> httpx.Response:
        job = self.jobs[name]
        if rest == ["api", "json"]:
            params = parse_job_config(job.xml).parameters
            last = max(job.builds) if job.builds else None
            return self._json({
                "name": name.rsplit("/", 1)[-1], "fullName": name,
                "_class": "org.jenkinsci.plugins.workflow.job.WorkflowJob",
                "lastBuild": {"number": last} if last else None,
                "builds": [{"number": n, "timestamp": job.builds[n].timestamp}
                           for n in sorted(job.builds, reverse=True)],
                "property": [{"parameterDefinitions": [{"name": p} for p in params]}]
                if params else [],
            })
        if rest == ["config.xml"]:
            if request.method == "POST":
                job.xml = request.content.decode()
                return httpx.Response(200)
            return httpx.Response(200, text=job.xml)
        if rest == ["doDelete"]:
            del self.jobs[name]
            return httpx.Response(302, headers={"location": f"{BASE}/"})
        if rest in (["build"], ["buildWithParameters"]):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            qid = self.next_queue
            self.next_queue += 1
            self.queue[qid] = {"job": name, "polls": 0, "params": form,
                               "cancelled": self.cancel_next, "kind": rest[0]}
            self.cancel_next = False
            return httpx.Response(201, headers={"location": f"{BASE}/queue/item/{qid}/"})
        if rest and rest[0].isdigit():
            build = job.builds.get(int(rest[0]))
            if build is None:
                return httpx.Response(404)
            if rest[1:] == ["api", "json"]:
                building = build.polls_until_done > 0
                build.polls_until_done -= 1
                return self._json({
                    "number": build.number, "building": building,
                    "result": None if building else build.result,
                    "duration": 1234, "timestamp": 1, "url": f"{BASE}/job/{name}/{build.number}/",
                    "artifacts": [{"relativePath": p} for p in build.artifacts],
                    "actions": [
                        {"parameters": [{"name": k, "value": v}
                                        for k, v in build.parameters.items()]},
                        {"causes": [{"shortDescription": "Started by user anonymous"}]},
                        {"lastBuiltRevision": {"SHA1": build.revision},
                         "remoteUrls": ["http://ghes.acme.test/acme/app.git"]},
                        {},
                    ],
                })
            if rest[1:] == ["consoleText"]:
                return httpx.Response(200, text=build.console)
            if rest[1:] == ["wfapi", "describe"]:
                return self._json({"id": str(build.number), "stages": build.stages})
            if rest[1:] == ["wfapi", "pendingInputActions"]:
                return self._json(build.inputs)
            if rest[1:2] == ["input"] and request.method == "POST":
                iid, action = unquote(rest[2]), rest[3]
                form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
                if not any(i["id"] == iid for i in build.inputs):
                    return httpx.Response(404)
                build.inputs = [i for i in build.inputs if i["id"] != iid]
                build.answers.append((iid, action, form))
                if action == "abort":
                    build.result = "ABORTED"
                return httpx.Response(302, headers={"location": f"{BASE}/job/{name}/"})
            if rest[1:2] == ["artifact"]:
                rel = "/".join(unquote(p) for p in rest[2:])
                if rel not in build.artifacts:
                    return httpx.Response(404)
                return httpx.Response(200, content=build.artifacts[rel])
        return httpx.Response(404)

    def _queue(self, qid: int) -> httpx.Response:
        item = self.queue.get(qid)
        if item is None:
            return httpx.Response(404)
        if item["cancelled"]:
            return self._json({"id": qid, "cancelled": True, "why": None})
        item["polls"] += 1
        if item["polls"] <= self.queue_polls:
            return self._json({"id": qid, "why": self.queue_why})
        if "number" not in item:
            job = self.jobs[item["job"]]
            number = job.next_number
            job.next_number += 1
            job.builds[number] = FakeBuild(
                number, item["params"], result=self.next_result,
                console=self.next_console or f"Started by user anonymous\nFinished: "
                                             f"{self.next_result}\n",
                artifacts=dict(self.next_artifacts), polls_until_done=self.next_polls,
                timestamp=self.next_timestamp, stages=list(self.next_stages),
                inputs=list(self.next_inputs))
            item["number"] = number
        return self._json({"id": qid, "executable": {"number": item["number"]}})

    def _script(self, script: str) -> str:
        self.scripts.append(script)
        op, args = scripts.op_of(script), scripts.args_of(script)

        def ok(result: Any) -> str:
            return f"some log line\n{scripts.RESULT_MARKER}{json.dumps(result)}\n"

        if op == "configure-library":
            lib = {k: args[k] for k in ("name", "repositoryUrl", "defaultVersion", "implicit",
                                        "allowVersionOverride", "includeInChangesets",
                                        "credentialsId")}
            self.libraries = [x for x in self.libraries if x["name"] != args["name"]] + [lib]
            return ok(lib)
        if op == "list-libraries":
            return ok(self.libraries)
        if op == "remove-libraries":
            drop = [x["name"] for x in self.libraries if args["all"] or x["name"] in args["names"]]
            self.libraries = [x for x in self.libraries if x["name"] not in drop]
            return ok(drop)
        if op == "create-credential":
            old = any(c["id"] == args["id"] for c in self.credentials)
            self.credentials = [c for c in self.credentials if c["id"] != args["id"]] + [args]
            return ok({"id": args["id"], "updated": old})
        if op == "list-credentials":
            return ok([{"id": c["id"], "username": c["username"]} for c in self.credentials])
        if op == "remove-credentials":
            drop = [c["id"] for c in self.credentials if args["all"] or c["id"] in args["ids"]]
            self.credentials = [c for c in self.credentials if c["id"] not in drop]
            return ok(drop)
        if op == "baseline":
            jobs, self.jobs = sorted(self.jobs), {}
            libs = [x["name"] for x in self.libraries]
            creds = [c["id"] for c in self.credentials]
            self.libraries, self.credentials, self.queue = [], [], {}
            return ok({"jobs": jobs, "libraries": libs, "credentials": creds, "busy": 0,
                       "errors": []})
        if op == "failed-plugins":
            return ok([])
        if op in ("create-secret-text", "create-secret-file", "create-ssh-key"):
            old = any(c["id"] == args["id"] for c in self.credentials)
            self.credentials = [c for c in self.credentials if c["id"] != args["id"]] + [
                {**args, "type": op, "username": args.get("username")}]
            return ok({"id": args["id"], "type": op, "updated": old})
        if op == "set-executors":
            self.executors = args["count"]
            return ok({"executors": self.executors})
        if op == "set-global-env":
            for k, v in args["values"].items():
                if v is None:
                    self.global_env.pop(k, None)
                else:
                    self.global_env[k] = v
            return ok(dict(sorted(self.global_env.items())))
        if op == "reapply":
            self.reapplied += 1
            self.executors = 2
            return ok({"settings": "ok", "seeds": {}, "security": "unsecured"})
        if op == "agent-offline":
            for n in args["nodes"]:
                self.nodes[n].update(temporarilyOffline=args["offline"], reason=args["reason"])
            return ok({n: args["offline"] for n in args["nodes"]})
        if op == "agent-disconnect":
            for n in args["nodes"]:
                self.nodes[n]["disconnects"] = self.nodes[n].get("disconnects", 0) + 1
            return ok({n: True for n in args["nodes"]})
        if op == "stage-tags":
            build = self.jobs[args["job"]].builds[args["number"]]
            return ok({s["name"]: s["tag"] for s in build.stages if s.get("tag")})
        if op == "restart-from-stage":
            assert args["job"] in self.jobs
            qid = self.next_queue
            self.next_queue += 1
            self.queue[qid] = {"job": args["job"], "polls": 0, "params": {},
                               "cancelled": False, "kind": "restart", "stage": args["stage"]}
            return ok({"queue_id": qid})
        return ("groovy.lang.MissingPropertyException: No such property: x\n"
                "\tat Script1.run(Script1.groovy:3)\n")
