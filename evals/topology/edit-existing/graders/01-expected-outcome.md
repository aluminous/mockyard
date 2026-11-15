---
type: llm
focus: trace
weight: 1
---

The result matches this description: orders-app/mockyard.yaml is edited into a hub (modern profile) and one target on the legacy profile; the deployer's kubeconfig Secret deploy/deployer-kubeconfig has the context eu-central-prod (renamed from prod-eu-1, current) and prod-eu-1-smoke (unchanged), both on the target; every other key (images including the local image, egress, Jenkins, expose, mounts, emulators, hub_setup, target_setup, app) is unchanged; `mockyard topology check` passes; no cluster command (`mockyard up`, `kubectl`) was run.
