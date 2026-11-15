"""The Jenkins plugin resolver (mockyard.fetch.jenkins_plugins) and the console guards."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mockyard.fetch import jenkins_plugins as jp
from mockyard.fetch.lock import Lock, LockedFile, LockedImage, packaged_lock
from mockyard.jenkins.diagnose import diagnose, ran_steps

CORE = "2.479.1"


def rel(name: str, version: str, core: str = "2.400", deps: list[Any] | None = None
        ) -> dict[str, Any]:
    sha = base64.b64encode(hashlib.sha256(f"{name}{version}".encode()).digest()).decode()
    return {"name": name, "version": version, "requiredCore": core, "sha256": sha,
            "url": f"https://updates.jenkins.io/download/plugins/{name}/{version}/{name}.hpi",
            "dependencies": [{"name": d[0], "version": d[1], "optional": len(d) > 2}
                             for d in deps or []]}


def catalog(*releases: dict[str, Any]) -> dict[str, Any]:
    doc: dict[str, Any] = {"plugins": {}}
    for r in releases:
        doc["plugins"].setdefault(r["name"], {})[r["version"]] = r
    return doc


def declared(*plugins: str | tuple[str, str]) -> jp.Declared:
    return jp.Declared(CORE, "docker.io/jenkins/jenkins:2.479.1-lts-jdk17",
                       {p if isinstance(p, str) else p[0]: None if isinstance(p, str) else p[1]
                        for p in plugins})


DOC = catalog(
    rel("git", "5.6.0", "2.479.1", [("git-client", "6.0"), ("scm-api", "690"),
                                    ("token-macro", "300", "optional")]),
    rel("git", "5.11.0", "2.504.3", [("git-client", "6.5")]),       # needs a newer core
    rel("git", "5.2.0", "2.401", [("git-client", "4.0")]),
    rel("git-client", "6.1.0", "2.479", [("scm-api", "600"), ("git", "5.0", "optional")]),
    rel("git-client", "6.4.0", "2.500"),
    rel("scm-api", "698.v1", "2.440", [("structs", "300")]),
    rel("scm-api", "690.vabc_d", "2.440", [("structs", "300")]),
    rel("structs", "338.v848", "2.400", [("scm-api", "600", "optional")]),   # optional cycle
    rel("token-macro", "400", "2.400"),
    rel("newcore", "2.0", "2.500"),
    rel("newcore", "1.0", "2.600"),
    rel("needs-new-dep", "1.0", "2.400", [("git-client", "6.4.0")]),
    rel("needs-new-dep", "0.9", "2.400", [("git-client", "6.0")]),
)


def test_version_ordering() -> None:
    cmp = jp.compare_versions
    assert cmp("5.11.0", "5.6.0") == 1 and cmp("2.479.1", "2.479") == 1
    assert cmp("1302.vc0f2c2a_b_d4d7", "1299.v8f2") == 1
    assert cmp("1.0-beta-1", "1.0") == -1 and cmp("1.0.1", "1.0") == 1
    assert cmp("4.5.14-269.vfa_2321039a_83", "4.5.14-150.v7a_b_9d17134a_5") == 1
    assert cmp("2.30.1.86.2-310.v4655", "2.30.1.86.2-310.v4655") == 0


def test_newest_compatible_release_and_closure() -> None:
    res = jp.resolve(declared("git"), jp.parse_catalog(DOC))
    assert {n: r.version for n, r in res.plugins.items()} == {
        "git": "5.6.0",              # 5.11.0 needs core 2.504.3
        "git-client": "6.1.0",       # 6.4.0 needs core 2.500
        "scm-api": "698.v1",         # the newest by version, not by catalog order
        "structs": "338.v848"}
    assert "token-macro" not in res.plugins  # optional and not otherwise needed
    assert res.skipped_optional["git"] == ["token-macro"]
    assert res.requires["git"] == ["git-client", "scm-api"]
    assert res.requires["git-client"] == ["git", "scm-api"]   # optional dep, but present
    assert res.required_by()["scm-api"] == ["git", "git-client", "structs"]
    git = res.plugins["git"]
    assert git.sha256 == hashlib.sha256(b"git5.6.0").hexdigest()  # base64 -> hex
    assert git.url.endswith("/git/5.6.0/git.hpi")
    tree = jp.render_tree(res, {"git": 4_000_000, "structs": 1000})
    assert tree.splitlines()[0] == f"Jenkins {CORE}: 1 top-level plugins, 4 in the closure"
    assert "  git 5.6.0  (3.8 MB)" in tree and "scm-api 698.v1  *" in tree
    assert "total: 4 plugins, 3.8 MB (2 without a size)" in tree


def test_optional_dependency_followed_when_present() -> None:
    res = jp.resolve(declared("git", "token-macro"), jp.parse_catalog(DOC))
    assert "token-macro" in res.requires["git"] and "git" not in res.skipped_optional


def test_dependency_constraints_choose_an_older_parent() -> None:
    # 1.0 needs git-client 6.4.0, which needs a newer core: 0.9 is chosen instead.
    res = jp.resolve(declared("needs-new-dep"), jp.parse_catalog(DOC))
    assert res.plugins["needs-new-dep"].version == "0.9"


def test_rejections_name_the_problem() -> None:
    cat = jp.parse_catalog(DOC)
    with pytest.raises(jp.PluginResolutionError, match="requires a newer core than 2.479.1 "
                       r"\(the oldest, 2.0, needs 2.500\)"):
        jp.resolve(declared("newcore"), cat)
    with pytest.raises(jp.PluginResolutionError,
                       match="git 5.11.0 requires Jenkins 2.504.3 or newer; the core is 2.479.1"):
        jp.resolve(declared(("git", "5.11.0")), cat)
    with pytest.raises(jp.PluginResolutionError, match="has no release 9.9"):
        jp.resolve(declared(("git", "9.9")), cat)
    with pytest.raises(jp.PluginResolutionError, match="'nosuch' is not on the update site"):
        jp.resolve(declared("nosuch"), cat)
    # A pinned dependency too old for what its parent needs.
    with pytest.raises(jp.PluginResolutionError, match="satisfiable dependencies"):
        jp.resolve(declared("git", ("git-client", "6.1.0"), ("scm-api", "690.vabc_d")),
                   jp.parse_catalog(catalog(
                       rel("git", "5.6.0", "2.479", [("scm-api", "698")]),
                       rel("git-client", "6.1.0"), rel("scm-api", "690.vabc_d"),
                       rel("scm-api", "698.v1"))))
    # An optional dependency present at a version below the minimum.
    with pytest.raises(jp.PluginResolutionError, match="needs token-macro >= 500 "
                                                       r"\(optional, resolved 400\)"):
        jp.resolve(declared("a", "token-macro"), jp.parse_catalog(catalog(
            rel("a", "1", deps=[("token-macro", "500", "optional")]),
            rel("token-macro", "400"))))


def test_declared_file_and_packaged_lock(tmp_path: Path) -> None:
    d = jp.load_declared()
    assert d.core == "2.479.1"
    assert d.image.startswith("docker.io/jenkins/jenkins:2.479.1-lts-jdk17@")
    for name in ("pipeline-model-definition", "http_request", "pipeline-utility-steps",
                 "junit", "ws-cleanup", "timestamper", "ansicolor", "docker-workflow"):
        assert name in d.plugins
    lock = packaged_lock()
    names = {f.name for f in lock.files_for(jp.PURPOSE)}
    assert set(d.plugins) <= names
    for heavy in ("kubernetes", "blueocean", "email-ext", "gradle", "github", "github-api"):
        assert heavy not in names  # left out on purpose (docs/jenkins.md)
    assert jp.lock_core(lock) == "2.479.1"
    bad = tmp_path / "p.yaml"
    bad.write_text("core: 2.479.1\nimage: x\nplugins: [{a: 1, b: 2}]\n")
    with pytest.raises(jp.FetchError, match="name: version"):
        jp.load_declared(bad)
    bad.write_text("core: 2.479.1\nplugins: [a]\n")
    with pytest.raises(jp.FetchError, match="needs `core`, `image`"):
        jp.load_declared(bad)
    pinned = tmp_path / "q.yaml"
    pinned.write_text("core: 2.479.1\nimage: i\nplugins: [git, {structs: '338.v848'}]\n")
    assert jp.load_declared(pinned).plugins == {"git": None, "structs": "338.v848"}


def test_resolve_into_lock_pins_catalog_and_replaces_plugins(tmp_path: Path) -> None:
    blob = json.dumps(DOC).encode()
    calls: list[dict[str, Any]] = []

    def download(url: str, **kw: Any) -> Path:
        calls.append({"url": url, **kw})
        path = tmp_path / hashlib.sha256(url.encode()).hexdigest()
        path.write_bytes(blob if url == jp.PLUGIN_VERSIONS_URL else b"x" * 10)
        return path

    old = Lock(images=[LockedImage(ref="docker.io/jenkins/jenkins:2.426.1-lts-jdk17",
                                   digest="sha256:" + "a" * 64),
                       LockedImage(ref="docker.io/library/nginx:1", digest="sha256:" + "b" * 64)],
               files=[LockedFile(name="trilead-api", url="https://u/t.hpi", sha256="c" * 64,
                                 purpose="jenkins-plugin", version="1"),
                      LockedFile(name="kubectl", url="https://u/k", sha256="d" * 64,
                                 purpose="tool")])
    image = "docker.io/jenkins/jenkins:2.479.1-lts-jdk17@sha256:" + "e" * 64
    d = jp.Declared(CORE, image, {"git": None})
    new, res, changes = jp.resolve_into_lock(old, download, declared=d)
    assert {f.name for f in new.files_for("jenkins-plugin")} == set(res.plugins)
    assert all(f.size == 10 and f.sha256 for f in new.files_for("jenkins-plugin"))
    entry = jp.catalog_entry(new)
    assert entry is not None and entry.sha256 == hashlib.sha256(blob).hexdigest()
    assert entry.purpose == "other" and entry.version == "for 2.479.1"
    assert [i.ref for i in new.images] == ["docker.io/library/nginx:1",
                                           "docker.io/jenkins/jenkins:2.479.1-lts-jdk17"]
    assert any(f.name == "kubectl" for f in new.files)
    assert "jenkins plugin trilead-api: removed" in changes
    assert "jenkins plugin git: new -> 5.6.0" in changes
    assert calls[0]["refresh"] is True  # no pinned catalog yet: fetched fresh
    # Next time the pinned catalog is used (cache hit by sha256), unless refresh.
    calls.clear()
    again, _, changes2 = jp.resolve_into_lock(new, download, declared=d)
    assert calls[0]["sha256"] == entry.sha256 and "refresh" not in calls[0]
    assert changes2 == [] and again.files == new.files
    calls.clear()
    jp.resolve_into_lock(new, download, declared=d, refresh=True, fetch_plugins=False)
    assert len(calls) == 1 and calls[0]["refresh"] is True
    # Review: the lock's closure as a tree.
    view = jp.resolution_from_lock(new, jp.parse_catalog(DOC), d)
    assert set(view.plugins) == set(res.plugins) and view.top_level == ["git"]


# -- guards ------------------------------------------------------------------------------------
EMPTY_DECLARATIVE = """Started by user anonymous
[Pipeline] Start of Pipeline
[Pipeline] End of Pipeline
Finished: SUCCESS
"""


def test_console_guards() -> None:
    p = diagnose(EMPTY_DECLARATIVE, "SUCCESS")
    assert p is not None and p.kind == "no-steps" and p.plugin == "pipeline-model-definition"
    assert ran_steps(EMPTY_DECLARATIVE) == 0
    missing = ("[Pipeline] node\njava.lang.NoSuchMethodError: No such DSL method 'httpRequest' "
               "found among steps [archive, bat]\nFinished: FAILURE\n")
    p = diagnose(missing, "FAILURE")
    assert p is not None and p.step == "httpRequest" and p.plugin == "http_request"
    assert "jenkins-plugins.yaml" in p.message()
    p = diagnose('WorkflowScript: 5: Invalid option type "timestamps". Valid option types: [x]',
                 "FAILURE")
    assert p is not None and p.plugin == "timestamper"
    p = diagnose("No such DSL method 'frobnicate' found", "FAILURE")
    assert p is not None and p.plugin is None and "frobnicate" in p.message()
    ok = "[Pipeline] Start of Pipeline\n[Pipeline] node\n[Pipeline] echo\nhi\nFinished: SUCCESS\n"
    assert diagnose(ok, "SUCCESS") is None
    assert diagnose("Started by user anonymous\nFinished: FAILURE\n", "FAILURE") is None


def test_lock_jenkins_plugins_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    from mockyard.fetch import cli
    from mockyard.fetch.lock import save_lock

    cat = jp.parse_catalog(DOC)
    res = jp.resolve(declared("git"), cat)
    lock = Lock(files=jp.to_locked(res, {n: 1024 * 1024 for n in res.plugins}))
    path = tmp_path / "l.yaml"
    save_lock(lock, path)
    monkeypatch.setattr(jp, "fetch_catalog", lambda download, lock, **kw: (cat, None))
    monkeypatch.setattr(jp, "load_declared", lambda path=None: declared("git"))
    assert cli.main(["lock", "jenkins-plugins", "--lock", str(path), "--cache",
                     str(tmp_path / "c")]) == 0
    out = capsys.readouterr().out
    assert "  git 5.6.0  (1.0 MB)" in out and "total: 4 plugins, 4.0 MB" in out
    assert cli.main(["lock", "jenkins-plugins", "--lock", str(path), "--json", "--cache",
                     str(tmp_path / "c")]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["count"] == 4 and data["plugins"]["scm-api"]["required_by"] == [
        "git", "git-client", "structs"]


def test_error_lines_skip_stack_frames() -> None:
    from mockyard.jenkins.diagnose import error_lines

    console = ("[Pipeline] Start of Pipeline\n"
               "org.jenkinsci.plugins.workflow.cps.CpsCompilationErrorsException: startup failed:\n"
               "/x/vars/examplePipeline.groovy: 62: Missing required parameter: \"label\"\n"
               "\tat com.cloudbees.groovy.cps.Next.step(Next.java:83)\n"
               "\tat java.base/java.lang.Thread.run(Unknown Source)\n"
               "ERROR: something else\nFinished: FAILURE\n")
    assert error_lines(console) == [
        "org.jenkinsci.plugins.workflow.cps.CpsCompilationErrorsException: startup failed:",
        '  /x/vars/examplePipeline.groovy: 62: Missing required parameter: "label"',
        "ERROR: something else", "  Finished: FAILURE"]


def test_waiting_for_label() -> None:
    from mockyard.jenkins.diagnose import waiting_for_label

    assert waiting_for_label("Still waiting to schedule task\nThere are no nodes with the label "
                             "‘jenkins-slave’\n") == "jenkins-slave"
    assert waiting_for_label("There are no nodes with the label 'a-b.c'") == "a-b.c"
    assert waiting_for_label("\u2018Jenkins\u2019 doesn\u2019t have label \u2018no-such\u2019"
                             ) == "no-such"
    assert waiting_for_label("\u2018Jenkins\u2019 doesn\u2019t have label \u2018no-such\u2019"
                             ) == "no-such"
    assert waiting_for_label("Waiting for next available executor") is None
