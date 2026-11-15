---
type: llm
focus: trace
weight: 1
---

The result matches this description: a Mockyard mock of the catalog service under storefront/mocks/ made from a proxy capture of the running dev instance; `mockyard mock check --strict` passes; `proxy:` is removed from mock.yaml; the mock answers like the real service, including an unknown product (404); the bearer token from storefront/.env appears in no other file.
