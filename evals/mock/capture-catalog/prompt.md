---
tags: [mock, capture, smoke]
max_turns: 60
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

storefront/ is our back-office CLI and it talks to the catalog service. A dev instance of the catalog service is running at http://127.0.0.1:18471 right now (the token is in storefront/.env). Please make a Mockyard mock of the catalog service by recording what the dev instance really answers, so we can run the CLI in CI without it. The dev instance will be gone afterwards, so the mock has to stand on its own.
