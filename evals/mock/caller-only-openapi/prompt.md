---
tags: [mock, spec, hard]
max_turns: 60
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

billing-portal/ is our Kotlin app and it talks to the finance team's invoicing API through the generated client. All we have is the API description they gave us in billing-portal/openapi/ and our own tests: no source and no instance we can call. Please add a Mockyard mock of the invoicing API that the portal's flows work against, so we can run it in CI.
