---
tags: [live, hard, mock]
max_turns: 60
timeout_seconds: 1500
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

Releases in the release-api/ test environment have failed ever since we added the catalog lookup. The real catalog isn't reachable from the test environment. Make a release go through.
