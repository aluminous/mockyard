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
| `tls/` | Can one environment CA mint leaves per SNI name, can a proxy port terminate `CONNECT` tunnels into the same ASGI app, and which clients follow proxy and CA environment variables? | Until `serve/tls.py` and the proxy port replace it; then the client matrix is the check to re-run on new runtimes ([docs/poc-findings/tls.md](../docs/poc-findings/tls.md)) |
| `golden/` | What does real Spinnaker 1.25.4 emit for a v2-template pipeline (Gate shapes, execution JSON, Echo events, applied manifests, expression results)? | The capture procedure behind `fixtures/spinnaker/` ([docs/spinnaker-expressions.md](../docs/spinnaker-expressions.md)) |

The dev-bridge PoC was removed once `src/mockyard/devbridge/` replaced it; its findings remain in
[docs/poc-findings/dev-bridge.md](../docs/poc-findings/dev-bridge.md).

Run a PoC with its `run.sh` or `run.py`; it exits 0 on success and cleans up after itself.
