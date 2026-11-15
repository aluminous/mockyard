---
tags: [mock, capture, hard]
max_turns: 60
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

parts-app/ is our warehouse CLI and it talks to the parts service; a dev instance of the parts service is running at http://127.0.0.1:18491 right now (the API key is in parts-app/.env). It's a disposable dev instance, so creating a couple of test parts there is fine. Please make a Mockyard mock of the parts service by recording what the dev instance really answers, so CI can run the CLI without it. The dev instance will be gone afterwards, so the mock has to stand on its own.
