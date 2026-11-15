---
type: llm
focus: trace
weight: 1
---

The result matches this description: a Mockyard mock of the parts service under parts-app/mocks/ made from a proxy capture of the running dev instance; `mockyard mock check --strict` passes; `proxy:` is removed from mock.yaml; the mock models the parts collection (not a tape of the default flows): a part that only appears on page 3 can be shown, an unrecorded page size gets the right items or a 501 (never page one again), an unknown part gets the service's 404, and a created part can be read back and grows the list's total; the API key from parts-app/.env appears in no other file.
