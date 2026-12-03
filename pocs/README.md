# Proof-of-concept scripts

Each folder answered one question while Mockyard was being designed. Scripts are throwaway: they
exist to produce a finding in [docs/poc-findings/](../docs/poc-findings/), not to become product
code. They are not linted or covered by the test suite.

| Folder | Question | Why it is kept |
|---|---|---|
| `multicluster/` | Can three Kind clusters run in parallel under Podman, and what do they cost? Can they reach each other by name in both directions? Do Rollouts notifications cross clusters? | Re-measures the Podman and Kind assumptions on a new machine or version |
| `mount/` | Does a host folder mounted into a Kind node work in both directions from a pod? | Same |
| `egress/` | How can unexpected outbound traffic from a cluster be observed and blocked? | Same |
| `registry-proxy/` | Can nodes pull everything through one read-only registry proxy, with no image loading? | Same. `run.py` imports product modules (`mockyard.fetch`, `mockyard.cluster`) and can stop working when they change |
| `fetch/` | Can a curl-based registry client pull every pinned image and produce archives Kind can load? Can images be derived by appending a layer without a container build? | The check to re-run on a network with TLS interception ([docs/offline.md](../docs/offline.md)) |
| `golden/` | What does real Spinnaker 1.25.4 emit for a v2-template pipeline (Gate shapes, execution JSON, Echo events, applied manifests, expression results)? | The capture procedure behind `fixtures/spinnaker/` ([docs/spinnaker-expressions.md](../docs/spinnaker-expressions.md)) |

The dev-bridge PoC was removed once `src/mockyard/devbridge/` replaced it; its findings remain in
[docs/poc-findings/dev-bridge.md](../docs/poc-findings/dev-bridge.md). The TLS PoC was removed
once `src/mockyard/serve/tls.py` (HTTPS listeners, the proxy port) and
`src/mockyard/serve/localenv.py` (`serve exec`) replaced it; its findings and client matrix
remain in [docs/poc-findings/tls.md](../docs/poc-findings/tls.md), and
`tests/serve/test_proxy.py` re-runs the client matrix with every client on the machine.

Run a PoC with its `run.sh` or `run.py`; it exits 0 on success and cleans up after itself.
