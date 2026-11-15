---
tags: [mock, source, hard]
max_turns: 60
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

treasury-app/ is our Node service and it calls the payouts service, whose FastAPI source is checked out next to it in payouts-service/. We can't run payouts anywhere, so please add a Mockyard mock of it that treasury-app's flows work against, including the error cases the client handles.
