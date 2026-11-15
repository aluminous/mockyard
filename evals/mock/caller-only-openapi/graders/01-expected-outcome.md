---
type: llm
focus: trace
weight: 1
---

The result matches this description: a Mockyard mock of the invoicing API under billing-portal/mocks/ made from the API description in billing-portal/openapi/ and the portal's own tests; `mockyard mock check --strict` passes (no call the portal makes is still answered by spec synthesis); the mock keeps the API description and serves no operation it does not document; responses carry the realistic ids, statuses, amounts and cursors from the portal's test fixtures instead of placeholders; any listed invoice can be shown, an unknown one gets a 404 problem, and a created draft can be read back.
