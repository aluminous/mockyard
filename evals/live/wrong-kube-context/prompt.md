---
tags: [live, hard, multi-cluster, troubleshoot]
max_turns: 60
timeout_seconds: 1500
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

Releases in the release-api/ test environment never complete: the rollout in east finishes, but release-api still marks the release failed. The same build works in prod. Can you fix it?
