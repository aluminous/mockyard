"""Repository labels, labels on pull requests, `labeled`/`unlabeled` webhooks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from mockyard_emulators.core.app import ControlRuntime
from mockyard_emulators.ghes import GhesEmulator
from mockyard_emulators.ghes.config import parse_config
from mockyard_emulators.ghes.labels import DEFAULT_LABELS
from parity.openapi import validate, validate_error

from .conftest import BOB_TOKEN, Receiver, Server
from .test_pulls import branch_with_commits
from .test_webhooks import check

R = "/api/v3/repos/acme/app"


def open_pr(ghes: Server, tmp_path: Path, branch: str = "lab") -> int:
    branch_with_commits(ghes, tmp_path, branch, {f"{branch}.txt": "x\n"})
    with ghes.http() as http:
        r = http.post(f"{R}/pulls", json={"title": "Labels", "head": branch, "base": "main"})
        assert r.status_code == 201, r.text
        return r.json()["number"]


def test_repository_labels_crud(ghes: Server) -> None:
    with ghes.http() as http:
        listed = validate(http.get(f"{R}/labels", params={"per_page": 100}),
                          "issues/list-labels-for-repo")
        assert [lb["name"] for lb in listed] == [n for n, _, _ in DEFAULT_LABELS]
        assert all(lb["default"] for lb in listed)
        page = http.get(f"{R}/labels", params={"per_page": 4})
        assert len(validate(page, "issues/list-labels-for-repo")) == 4
        assert 'rel="next"' in page.headers["link"]
        bug = validate(http.get(f"{R}/labels/BUG"), "issues/get-label")  # case-insensitive
        assert (bug["name"], bug["color"]) == ("bug", "d73a4a")
        assert bug["url"].endswith("/labels/bug")
        spaced = validate(http.get(f"{R}/labels/good%20first%20issue"), "issues/get-label")
        assert spaced["url"].endswith("/labels/good%20first%20issue")
        made = http.post(f"{R}/labels", json={"name": "release:minor", "color": "0e8a16",
                                              "description": "Minor bump"})
        lab = validate(made, "issues/create-label")
        assert made.status_code == 201 and made.headers["location"] == lab["url"]
        assert (lab["default"], lab["description"]) == (False, "Minor bump")
        nocolor = validate(http.post(f"{R}/labels", json={"name": "plain"}),
                           "issues/create-label")
        assert nocolor["color"] == "ededed"
        dup = http.post(f"{R}/labels", json={"name": "Release:Minor", "color": "000000"})
        assert validate(dup, "issues/create-label")["errors"][0]["code"] == "already_exists"
        for bad in ({"name": "x", "color": "#ff0000"}, {"name": "x", "color": "fff"},
                    {"name": "x", "description": "d" * 101}, {"color": "ffffff"}):
            r = http.post(f"{R}/labels", json=bad)
            assert r.status_code == 422, bad
            validate(r, "issues/create-label")
        upd = http.patch(f"{R}/labels/release:minor",
                         json={"new_name": "release:major", "color": "B60205"})
        assert validate(upd, "issues/update-label")["name"] == "release:major"
        assert upd.json()["id"] == lab["id"] and upd.json()["color"] == "B60205"
        clash = http.patch(f"{R}/labels/release:major", json={"new_name": "BUG"})
        assert clash.status_code == 422
        validate_error(clash, "issues/update-label")
        gone = http.delete(f"{R}/labels/release:major")
        assert gone.status_code == 204
        validate(gone, "issues/delete-label")
        missing = http.get(f"{R}/labels/release:major")
        assert missing.status_code == 404
        validate(missing, "issues/get-label")
        with ghes.http(token=None) as anon:
            assert anon.post(f"{R}/labels", json={"name": "a"}).status_code == 401
    state = ghes.entity("ghes/repos/acme/app/labels")
    assert state is not None and "plain" in [lb["name"] for lb in state["labels"]]


def test_issue_labels_and_representations(ghes: Server, tmp_path: Path) -> None:
    n = open_pr(ghes, tmp_path)
    with ghes.http() as http:
        empty = validate(http.get(f"{R}/issues/{n}/labels"), "issues/list-labels-on-issue")
        assert empty == []
        added = validate(http.post(f"{R}/issues/{n}/labels",
                                   json={"labels": ["bug", "automerge"]}), "issues/add-labels")
        assert [lb["name"] for lb in added] == ["automerge", "bug"]
        auto = validate(http.get(f"{R}/labels/automerge"), "issues/get-label")
        assert (auto["color"], auto["default"]) == ("ededed", False)  # created by adding
        again = validate(http.post(f"{R}/issues/{n}/labels", json=["Bug", {"name": "x y"}]),
                         "issues/add-labels")
        assert [lb["name"] for lb in again] == ["automerge", "bug", "x y"]
        pr = validate(http.get(f"{R}/pulls/{n}"), "pulls/get")
        assert [lb["name"] for lb in pr["labels"]] == ["automerge", "bug", "x y"]
        listed = validate(http.get(f"{R}/pulls"), "pulls/list")
        assert [lb["name"] for lb in listed[0]["labels"]] == ["automerge", "bug", "x y"]
        issue = validate(http.get(f"{R}/issues/{n}"), "issues/get")
        assert [lb["name"] for lb in issue["labels"]] == ["automerge", "bug", "x y"]
        removed = http.delete(f"{R}/issues/{n}/labels/x%20y")
        assert [lb["name"] for lb in validate(removed, "issues/remove-label")] == [
            "automerge", "bug"]
        nolabel = http.delete(f"{R}/issues/{n}/labels/question")
        assert nolabel.status_code == 404
        validate(nolabel, "issues/remove-label")
        setl = validate(http.put(f"{R}/issues/{n}/labels", json={"labels": ["question"]}),
                        "issues/set-labels")
        assert [lb["name"] for lb in setl] == ["question"]
        one = validate(http.put(f"{R}/issues/{n}/labels", json="bug"), "issues/set-labels")
        assert [lb["name"] for lb in one] == ["bug"]
        http.patch(f"{R}/labels/bug", json={"new_name": "defect"})  # renames show on the PR
        assert [lb["name"] for lb in http.get(f"{R}/pulls/{n}").json()["labels"]] == ["defect"]
        cleared = http.delete(f"{R}/issues/{n}/labels")
        assert cleared.status_code == 204
        validate(cleared, "issues/remove-all-labels")
        assert http.get(f"{R}/issues/{n}/labels").json() == []
        nopr = http.post(f"{R}/issues/99/labels", json={"labels": ["bug"]})
        assert nopr.status_code == 404
        validate(nopr, "issues/add-labels")
        bad = http.post(f"{R}/issues/{n}/labels", json={"labels": []})
        assert bad.status_code == 422
        validate(bad, "issues/add-labels")
        http.post(f"{R}/issues/{n}/labels", json=["automerge"])
        http.delete(f"{R}/labels/automerge")  # deleting a label removes it from the PR
        assert http.get(f"{R}/issues/{n}/labels").json() == []
    with ghes.http(token=BOB_TOKEN) as bob:  # any authenticated reader may write (assumed)
        assert bob.post(f"{R}/issues/{n}/labels", json=["bug"]).status_code == 200
    pr_state = ghes.entity(f"ghes/repos/acme/app/pulls/{n}")
    assert pr_state is not None and pr_state["labels"] == ["bug"]
    events = [e["event"] for e in pr_state["timeline"]]
    assert events.count("labeled") >= 4 and "unlabeled" in events


def test_labeled_and_unlabeled_webhooks(hooked: Server, receiver: Receiver,
                                        tmp_path: Path) -> None:
    n = open_pr(hooked, tmp_path, "hook")
    with hooked.http() as http:
        http.post(f"{R}/issues/{n}/labels", json={"labels": ["automerge", "bug"]})
        http.delete(f"{R}/issues/{n}/labels/bug")
    labeled = receiver.wait("pull_request", "labeled", path="/ok/ci", count=2)
    for h in labeled:
        check(h, "pull-request-labeled")
    assert [h.payload["label"]["name"] for h in labeled] == ["automerge", "bug"]
    assert labeled[0].payload["number"] == n
    assert [lb["name"] for lb in labeled[1].payload["pull_request"]["labels"]] == [
        "automerge", "bug"]
    unlabeled = receiver.wait("pull_request", "unlabeled", path="/ok/ci")[0]
    p = check(unlabeled, "pull-request-unlabeled")
    assert p["label"]["name"] == "bug" and [lb["name"] for lb in
                                            p["pull_request"]["labels"]] == ["automerge"]
    # ent-auditor subscribes to pull_request too (no secret)
    ent = receiver.wait("pull_request", "labeled", path="/ok/ent", count=2)
    check(ent[0], "pull-request-labeled", signed=False)


def test_default_labels_can_be_turned_off(tmp_path: Path) -> None:
    raw = {"users": [{"login": "admin", "tokens": ["tok-admin"]}],
           "repositories": [{"owner": "admin", "name": "r"}], "labels": {"defaults": False}}

    async def run() -> None:
        runtime = ControlRuntime.create()
        emu = GhesEmulator(data_dir=tmp_path / "data", sink=runtime.sink("ghes"),
                           config=parse_config(raw))
        transport = httpx.ASGITransport(app=emu.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ghes") as c:
            r = await c.get("/api/v3/repos/admin/r/labels",
                            headers={"Authorization": "token tok-admin"})
            assert r.status_code == 200 and r.json() == []

    asyncio.run(run())
