---
tags: [topology, smoke]
max_turns: 40
timeout_seconds: 600
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

Please write the Mockyard topology for payments-app/ (environment name payments-e2e): a hub plus two target clusters standing in for our prod east and west clusters, and west has to run on the legacy profile because prod west is still Kubernetes 1.21. Our deployer in the hub expects its kubeconfig in the secret deployer-kubeconfig in namespace deploy, with contexts prod-east and prod-west (prod-east the default). The release-api service from k8s/release-api.yaml has to be reachable from the targets as releases.payments.test on node port 30080, and the ledger mock in mocks/ledger must be reachable from the target clusters too. I'll bring the environment up myself later.
