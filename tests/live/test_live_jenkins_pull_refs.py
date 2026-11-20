"""Jenkins against the GHES emulator's pull-request refs (`refs/pull/<n>/head` and `/merge`).

One hub cluster with Jenkins (examples/jenkins/mockyard.yaml), environment `prrefs-jenkins`.
A Pipeline job checks out `refs/pull/N/head` by refspec at the PR's head sha (the shape of a PR
gate's Jenkinsfile) and the test merge `refs/pull/N/merge`; a multibranch project with the plain
Git branch source scans the repository's branches; with the "Discover other refs" trait
(`pull/*/head`) it also finds the PR heads, whose builds need the "Specify ref specs" trait with
the git plugin 5.7.0 (without it they fail: asserted). The environment is deleted at the end.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from xml.sax.saxutils import escape

import pytest
from live_support import REPO, leftovers

from mockyard.cluster import Environment
from mockyard.jenkins import inline_pipeline_xml
from mockyard.testing import ClusterBackend, Yard, YardSession

pytestmark = [pytest.mark.live, pytest.mark.timeout(2400)]

EXAMPLE = REPO / "examples" / "jenkins"
ENV = os.environ.get("MOCKYARD_PRREFS_ENV", "prrefs-jenkins")
GHES_URL = "http://ghes.acme.test"
REPO_NAME = "acme/prapp"
URL = f"{GHES_URL}/{REPO_NAME}.git"
JENKINSFILE = """node {
  checkout scm
  sh 'echo "BUILT_REV=$(git rev-parse HEAD)"; cat marker.txt'
}
"""


@pytest.fixture(scope="module")
def session() -> Iterator[YardSession]:
    env = Environment.load(EXAMPLE / "mockyard.yaml", name=ENV, workspace=REPO)
    keep = os.environ.get("MOCKYARD_PRREFS_KEEP") == "1"
    if not keep:
        env.down(purge=True)
    backend = ClusterBackend(environment=env, timeout=300, keep=keep)
    t0 = time.monotonic()
    try:
        endpoints = backend.start()
    except BaseException:
        backend.stop()
        raise
    print(f"\n[prrefs] environment up (with Jenkins) in {time.monotonic() - t0:.0f}s")
    s = YardSession(endpoints)
    try:
        yield s
    finally:
        s.close()
        backend.stop()
        if not keep:
            containers, network = leftovers(f"my-{ENV}-", f"mockyard-{ENV}")
            assert containers == [] and not network


@pytest.fixture
def yard(session: YardSession, request: pytest.FixtureRequest) -> Iterator[Yard]:
    y = Yard(session, request.node.nodeid)
    y.begin()
    yield y
    y.end()


def seed_pr(yard: Yard) -> dict:
    """main and feature (one commit ahead), PR #1 feature -> main, then main moves on."""
    gh = yard.github
    gh.create_repo(REPO_NAME, {"Jenkinsfile": JENKINSFILE, "marker.txt": "MARKER=main\n"})
    gh.create_branch(REPO_NAME, "feature")
    gh.commit(REPO_NAME, {"marker.txt": "MARKER=feature\n"}, branch="feature",
              message="Feature change")
    pr = gh.open_pr(REPO_NAME, head="feature", title="Feature")
    gh.commit(REPO_NAME, {"other.txt": "main moved\n"}, branch="main", message="Main moves on")
    return pr


def test_pipeline_checks_out_pull_head_and_merge_by_refspec(yard: Yard) -> None:
    pr = seed_pr(yard)
    n, head_sha = pr["number"], pr["head"]["sha"]
    gh, jk = yard.github, yard.jenkins
    main_sha = gh.branch_sha(REPO_NAME, "main")
    assert head_sha == gh.branch_sha(REPO_NAME, "feature")
    # As prgate's Jenkinsfile: build the exact head sha, fetching the PR ref and the base.
    script = f"""node {{
  checkout scmGit(
    branches: [[name: '{head_sha}']],
    userRemoteConfigs: [[url: '{URL}',
      refspec: '+refs/pull/{n}/head:refs/remotes/origin/pr/{n} ' +
               '+refs/heads/main:refs/remotes/origin/main']],
    extensions: [cloneOption(noTags: true, shallow: false, timeout: 10), cleanBeforeCheckout()])
  sh 'echo "BUILT_REV=$(git rev-parse HEAD)"'
  sh 'echo "PR_REF=$(git rev-parse refs/remotes/origin/pr/{n})"; cat marker.txt'
}}
"""
    jk.create_job("pr-head", inline_pipeline_xml(script))
    build = jk.run("pr-head", timeout=300)
    console = build.console
    assert f"BUILT_REV={head_sha}" in console and f"PR_REF={head_sha}" in console
    assert "MARKER=feature" in console and head_sha in build.revisions
    # The test merge: parents are main's current tip and the PR head.
    merge = gh.api("GET", f"/repos/{REPO_NAME}/pulls/{n}")["merge_commit_sha"]
    assert merge
    script = f"""node {{
  checkout scmGit(
    branches: [[name: '{merge}']],
    userRemoteConfigs: [[url: '{URL}',
      refspec: '+refs/pull/{n}/merge:refs/remotes/origin/pr/{n}/merge']])
  sh 'echo "MERGE_REV=$(git rev-parse HEAD)"; echo "PARENTS=$(git log -1 --format=%P HEAD)"'
}}
"""
    jk.create_job("pr-merge", inline_pipeline_xml(script))
    console = jk.run("pr-merge", timeout=300).console
    assert f"MERGE_REV={merge}" in console and f"PARENTS={main_sha} {head_sha}" in console


def multibranch_xml(url: str, other_refs: str | None, refspecs: tuple[str, ...] = ()) -> str:
    mb = "org.jenkinsci.plugins.workflow.multibranch"
    owner = f'<owner class="{mb}.WorkflowMultiBranchProject" reference="../.."/>'
    orphans = "com.cloudbees.hudson.plugins.folder.computed.DefaultOrphanedItemStrategy"
    traits = "jenkins.plugins.git.traits"
    trait = ("" if other_refs is None else
             f"<{traits}.DiscoverOtherRefsTrait>"
             f"<ref>{escape(other_refs)}</ref><nameMapping>pr-@{{1}}</nameMapping>"
             f"</{traits}.DiscoverOtherRefsTrait>")
    if refspecs:
        template = f"{traits}.RefSpecsSCMSourceTrait_-RefSpecTemplate"
        trait += (f"<{traits}.RefSpecsSCMSourceTrait><templates>"
                  + "".join(f"<{template}><value>{escape(r)}</value></{template}>"
                            for r in refspecs)
                  + f"</templates></{traits}.RefSpecsSCMSourceTrait>")
    return f"""<?xml version='1.1' encoding='UTF-8'?>
<{mb}.WorkflowMultiBranchProject plugin="workflow-multibranch">
  <properties/>
  <folderViews class="jenkins.branch.MultiBranchProjectViewHolder" plugin="branch-api">
    {owner}
  </folderViews>
  <healthMetrics/>
  <icon class="jenkins.branch.MetadataActionFolderIcon" plugin="branch-api">{owner}</icon>
  <orphanedItemStrategy class="{orphans}" plugin="cloudbees-folder">
    <pruneDeadBranches>true</pruneDeadBranches>
    <daysToKeep>-1</daysToKeep><numToKeep>-1</numToKeep>
  </orphanedItemStrategy>
  <triggers/>
  <disabled>false</disabled>
  <sources class="jenkins.branch.MultiBranchProject$BranchSourceList" plugin="branch-api">
    <data>
      <jenkins.branch.BranchSource>
        <source class="jenkins.plugins.git.GitSCMSource" plugin="git">
          <id>ghes-prapp</id>
          <remote>{escape(url)}</remote>
          <credentialsId></credentialsId>
          <traits><jenkins.plugins.git.traits.BranchDiscoveryTrait/>{trait}</traits>
        </source>
        <strategy class="jenkins.branch.DefaultBranchPropertyStrategy">
          <properties class="empty-list"/>
        </strategy>
      </jenkins.branch.BranchSource>
    </data>
    {owner}
  </sources>
  <factory class="{mb}.WorkflowBranchProjectFactory">
    {owner}
    <scriptPath>Jenkinsfile</scriptPath>
  </factory>
</{mb}.WorkflowMultiBranchProject>
"""


PR_REFSPECS = ("+refs/heads/*:refs/remotes/@{remote}/*",
               "+refs/pull/*/head:refs/pull/*/head",
               "+refs/pull/*/head:refs/remotes/@{remote}/pr-*")


@pytest.mark.parametrize(("other_refs", "refspecs"), [
    (None, ()), ("pull/*/head", ()), ("pull/*/head", PR_REFSPECS),
], ids=["branches", "other-refs", "other-refs-refspecs"])
def test_multibranch_git_source_scans_branches(yard: Yard, other_refs: str | None,
                                               refspecs: tuple[str, ...]) -> None:
    pr = seed_pr(yard)
    gh, jk = yard.github, yard.jenkins
    project = "prapp-mb"
    jk.create_job(project, multibranch_xml(URL, other_refs, refspecs))
    jk.client.post(f"/job/{project}/build?delay=0")  # branch indexing
    expected = {"main": gh.branch_sha(REPO_NAME, "main"),
                "feature": gh.branch_sha(REPO_NAME, "feature")}
    pr_job = f"pr-{pr['number']}"
    if other_refs:
        expected[pr_job] = pr["head"]["sha"]
    for name, sha in expected.items():
        jk.wait_for_job(f"{project}/{name}", timeout=180)
        if name == pr_job and not refspecs:
            # git plugin 5.7.0: the trait discovers the PR head (the job exists) but its
            # checkout looks for `origin/pr-1`, which the trait's own refspec
            # (`refs/remotes/origin/pull/*/head`) never creates.
            build = jk.wait_for_build(f"{project}/{name}", timeout=300,
                                      expected_result="FAILURE")
            assert "Couldn't find any revision to build" in build.console
            assert "+refs/pull/*/head:refs/remotes/origin/pull/*/head" in build.console
            continue
        build = jk.wait_for_build(f"{project}/{name}", timeout=300)
        assert f"BUILT_REV={sha}" in build.console, (name, build.console_tail())
    children = sorted(j.removeprefix(f"{project}/") for j in jk.list_jobs()
                      if j.startswith(f"{project}/"))
    assert children == sorted(expected)
