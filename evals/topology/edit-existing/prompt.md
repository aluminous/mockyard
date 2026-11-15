---
tags: [topology, edit, hard]
max_turns: 40
timeout_seconds: 600
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

orders-app/mockyard.yaml runs everything in one cluster. Please split it into a hub and a separate target cluster for prod EU, and the target has to run on the legacy profile because prod EU is still Kubernetes 1.21. Our deployer also expects the context prod-eu-1 to be called eu-central-prod now; leave everything else as it is, I'll recreate the environment myself.
