# Proof-of-concept scripts

Each folder answers one question from milestone M0 in [the plan](../docs/plan.md). Scripts are
throwaway: they exist to produce a finding in [docs/poc-findings/](../docs/poc-findings/), not to
become product code.

| Folder | Question |
|---|---|
| `multicluster/` | Can three Kind clusters run in parallel under Podman, and what do they cost? Can they reach each other by name in both directions? Do Rollouts notifications cross clusters? |
| `mount/` | Does a host folder mounted into a Kind node work in both directions from a pod? |
| `fetch/` | Can a curl-based registry client pull every pinned image and produce archives Kind can load? Can images be derived by appending a layer without a container build? |
| `egress/` | How can unexpected outbound traffic from a cluster be observed and blocked? |
| `golden/` | What does real Spinnaker 1.25.4 emit for a v2-template pipeline (Gate shapes, execution JSON, Echo events, applied manifests, expression results)? |

Run a PoC with its `run.sh` or `run.py`; it exits 0 on success and cleans up after itself.
