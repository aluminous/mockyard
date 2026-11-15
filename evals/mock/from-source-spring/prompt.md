---
tags: [mock, source, smoke]
max_turns: 60
timeout_seconds: 900
allowed_tools: [Bash, Read, Write, Edit, Glob, Grep, Skill]
---

shipping-app/ is our Kotlin service and it calls the fulfillment service, whose Spring source is checked out next to it in fulfillment-service/. We can't run fulfillment anywhere, so please add a Mockyard mock of it that the shipping app's flows (create a shipment, show it, list an order's shipments, cancel) work against, including the error cases the app handles.
