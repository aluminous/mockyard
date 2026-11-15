<!-- mockyard-docs: internal -->
# Placeholder assumptions

Values chosen so work is not blocked on details of the real environment. Each lives in a fixture or
config file, not in code, and can be replaced when the real value is known. Update the "Where" column
as files are created.

| Unknown | Placeholder | Where |
|---|---|---|
| Spinnaker version | 1.25.4 | `fixtures/spinnaker/1.25.4/` |
| Pipeline template | Own minimal v2 template: variables for repo, ref, manifest path, callback URL and two accounts; `webhook` stage, then two `deployManifest` stages (one per account) that both depend on it | tbd |
| Manifest artifact type | `github/file` from the GHES emulator; `http/file` also supported | tbd |
| Manifest repo layout | One repo, `manifests/rollout.yaml` with a Rollout, Services and a VirtualService in a fixed namespace | tbd |
| Kube context names | `target-a`, `target-b` | `mockyard.yaml` |
| Git transport | Smart HTTP only | - |
| GHES endpoints | Subset listed in the plan under "GHES 3.16 emulator" | tbd |
| App webhook events | `push`, `pull_request`, `issue_comment` | tbd |
| Echo config | One REST endpoint, unwrapped, pipeline and stage events | tbd |
| Gate authentication | None; request headers recorded | - |
| Webhook stage | Synchronous JSON POST to the stand-in API; 2xx is success | tbd |
| Rollouts notifications | Minimal ConfigMap: one webhook service; triggers for step completed, completed, aborted | tbd |
| Jenkins | 2.426.1 with the plugin set pinned in the old harness; one pipeline job per branch, anonymous git clone, scripted Jenkinsfile plus one shared library | tbd |
| Middlebox | Assumed absent locally; `pocs/fetch` can be re-run on the corporate network | `pocs/fetch/` |
