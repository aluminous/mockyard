<!-- mockyard-docs: internal -->
# Placeholder assumptions

Values chosen so work was not blocked on details of a real environment. Each lives in a fixture,
example or config file, not in code, and is replaced by pointing Mockyard at your own files.

| Unknown | Placeholder | Where |
|---|---|---|
| Spinnaker version | 1.25.4 | `fixtures/spinnaker/1.25.4/` |
| Pipeline template | Own minimal v2 template: variables for repo, ref, manifest path, callback URL and two accounts; a `webhook` stage, a `checkPreconditions` stage, then two `deployManifest` stages (one per account) | `examples/reference/standin/template.json` |
| Manifest artifact type | `http/file` from the GHES emulator's raw URL in the reference scenario; `github/file` is also supported | `examples/reference/standin/template.json`, `docs/spinnaker.md` |
| Manifest repo layout | One repo, `manifests/rollout.yaml` with a Rollout, Services and a VirtualService in a fixed namespace | `examples/reference/config/ghes/repos/acme/release-app/` |
| Kube context names | `target-a`, `target-b` | `examples/reference/mockyard.yaml` (`kubeconfigs`) |
| Git transport | Smart HTTP only | - |
| GHES endpoints | The routes listed in `docs/ghes.md`; anything else answers 501 | `docs/ghes.md` |
| App webhook events | `push`, `pull_request` | `examples/reference/config/ghes.yaml` |
| Echo config | One REST endpoint, unwrapped, pipeline and stage events | `examples/reference/config/spinnaker/echo.yaml` |
| Gate authentication | None; request headers recorded | - |
| Webhook stage | Synchronous JSON POST to the stand-in API; 2xx is success | `examples/reference/standin/template.json` |
| Rollouts notifications | Minimal ConfigMap: one webhook service; triggers for step completed, completed, aborted | `examples/reference/setup/rollouts-notifications.yaml` |
| Jenkins | 2.426.1 with a pinned plugin set; one pipeline job per branch, anonymous git clone, scripted Jenkinsfile plus one shared library | `src/mockyard/fetch/data/jenkins-plugins.yaml`, `examples/jenkins/` |
| Middlebox | Assumed absent on the development machine; `pocs/fetch` can be re-run on a network with TLS interception | `pocs/fetch/` |
