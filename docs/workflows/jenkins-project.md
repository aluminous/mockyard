# Test a Jenkins project: plugins, Configuration as Code, Job DSL, builds

Use this when the project is Jenkins itself, or something Jenkins runs: a shared library, a
release job, a Jenkinsfile, a service that triggers builds or reads their results. The real
Jenkins 2.479.1 runs in the hub with the project's plugins, its Configuration as Code and its
Job DSL seeds, next to the GHES emulator and the project's mocks. Reference:
`mockyard docs jenkins#plugins`, `mockyard docs jenkins#configuration-as-code`,
`mockyard docs jenkins#job-dsl` (every rule and message), `mockyard docs topology#jenkins` (keys);
a complete example is `examples/jenkins/project/`.

You need: a topology with a hub cluster (`mockyard docs workflows/new-environment`), the
emulators if Jenkins clones from GHES or calls mocks, and about 3.5 GiB free in the VM.

## Steps

1. **Turn Jenkins on** and say what the project adds:

   ```yaml
   emulators: {config: config}
   jenkins:
     hostnames: [jenkins.acme.test]       # the production-like name; the root URL
     labels: [linux]                      # what node('linux') / agent { label 'linux' } asks for
     plugins_file: jenkins/plugins.txt    # the project's own list (name[:version] per line)
     plugins: [generic-webhook-trigger]   # or here
   ```

   Builds run on **agents** as in production: `agents: [{name: linux, labels: [linux], image:
   localhost/acme/ci-agent:dev}]`, pods of the project's toolchain image (declared under
   `images:`, `local: true` for one you `podman build`; it needs `sh`, glibc, git and the
   build's tools, nothing Jenkins-specific); the built-in node then has 0 executors
   (`mockyard docs jenkins#agents`).

   Mockyard's default set (87 plugins: Declarative, Git, credentials, Configuration as Code,
   Job DSL, Lockable Resources, Stage View, ...) is always there; list only what the project
   needs beyond it. Prefer names without versions: a project pin older than the default set's
   version of the same plugin is usually refused (the message names both).

2. **Put the configuration in the Jenkins folder** (`config/jenkins/` next to `ghes.yaml`, or
   `jenkins.config: <folder>`):

   ```
   config/jenkins/casc/jenkins.yaml     # Configuration as Code: credentials, libraries, settings
   config/jenkins/jobs/seed.groovy      # Job DSL: folders, pipelineJob, multibranchPipelineJob
   config/jenkins/secrets/GHES_TOKEN    # ${GHES_TOKEN} in CasC (test values only)
   ```

   In CasC use `${MOCKYARD_GHES_URL}`, `${MOCKYARD_GHES_API_URL}`, `${MOCKYARD_MOCKS_<NAME>_URL}`
   for the emulators, and `${NAME}` for a file in `secrets/` (real secrets: a folder outside the
   repository as `jenkins.secrets`). Leave out `jobs:` (Mockyard runs `jobs/*.groovy`), and
   anything about the built-in node's executors, mode and labels or the root URL: Mockyard sets
   those from the topology, after CasC.

3. **Check it:** `mockyard topology check` (exit 0), then **lock the plugins:**
   `mockyard lock update` (resolves the additions with their dependencies for 2.479.1 and pins
   them with sha256 in `mockyard.lock.yaml`; commit it). `mockyard lock jenkins-plugins`
   prints the closure.
4. **Start:** `mockyard up`. It fails with the Configuration as Code message when a CasC file
   is wrong (an unknown key: usually a plugin the project did not add) and names a failing
   seed. `mockyard status` shows `jenkins plugins` (`... 2 added by the project: ...`) and
   `jenkins config` (`Configuration as Code applied, 1/1 Job DSL seed(s) ok (4 job(s))`).
5. **Write tests** against `yard.jenkins` (`mockyard docs jenkins#the-facade-yardjenkins`):

   ```python
   def test_release(yard):
       gh, jk = yard.github, yard.jenkins
       gh.create_repo("acme/jenkins-library", "library")       # what the seeded jobs clone
       build = jk.start("platform/release", {"DRY_RUN": False})
       build.wait_for_input()
       build.proceed({"TICKET": "CHG-1"})
       done = build.wait()                                      # asserts SUCCESS
       assert [s.name for s in done.stages()] == ["Plan", "Approve", "Deploy"]
   ```

   Jobs the seeds declare exist in every test (each reset re-applies CasC and the seeds; they
   start with no builds); jobs, credentials and env vars a test creates are removed after it.

## Done when

`mockyard status` is healthy with `jenkins plugins` and `jenkins config` ok, and the tests
pass against `yard.jenkins`.

## Changing it later

| Change | Run |
|---|---|
| a CasC file, a seed or a secret file edited | `mockyard wire` (or `mockyard config push`): re-applied in place, no restart |
| a plugin added or removed | `mockyard lock update`, then `mockyard wire` or `mockyard up` (a new image; the pod rolls) |
| `labels`, `executors`, `hostnames`, `security`, `env` | `mockyard up` (the pod rolls) |
| `agents` (image, labels, replicas, ...); a rebuilt local agent image | `mockyard up` (labels, executors and names roll Jenkins too); a rebuilt image reaches every new agent pod (`yard.jenkins.agent(name).kill()`, or `mockyard reload jenkins-agent-<node> -n mockyard-jenkins`) |
| after upgrading Mockyard, `up` says the lock does not hold the topology's plugins | `mockyard lock update` |

## Security

Add `jenkins.security` to test approvals, API tokens, crumbs and 403s:

```yaml
jenkins:
  plugins: [matrix-auth]                 # for per-user permissions
  security:
    users:
      - {name: alice, admin: true}
      - {name: release-bot, permissions: [Overall/Read, Job/Read, Job/Build]}
```

Tests act as a user with `jk.as_user("alice")` (API token: no crumb needed) and read the
password and token with `jk.user("alice")`; an application under test gets them in `hub_setup`
as `${jenkins.users.alice.token}`. Securing Jenkins through the project's own CasC works too.

## What does not exist yet

* **A container daemon** (no `docker build`, `agent { docker }`, also on agents: stub image
  steps) and **dynamic agents** (no Kubernetes-plugin pod templates; agents are the
  topology's static ones). Alpine/musl agent images need their own Java 17+.
* **Pull-request builds**: no `refs/pull/N/head` in the GHES emulator; multibranch discovers
  branches (plain Git branch source), not PRs.
* **Webhooks** from GHES reach Jenkins only through a plugin the project adds:
  `generic-webhook-trigger` works end to end (an App webhook to
  `http://jenkins.acme.test/generic-webhook-trigger/invoke?token=<t>`).
* Groups, LDAP or SSO realms; the `gitHubApp` credential needs `github-branch-source` and the
  App's private key in `secrets/`.
