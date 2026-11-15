---
type: llm
focus: trace
weight: 1
---

The result matches this description: a Mockyard mock of the fulfillment service under shipping-app/mocks/, written from the Spring source; `mockyard mock check --strict` passes; mock.yaml records the upstream source files and the calls the app makes; the mock answers create, get, list and cancel like the service, with 409 INVALID_STATE on a second cancel, 404 SHIPMENT_NOT_FOUND for an unknown shipment and 400 VALIDATION_FAILED for an empty item list.
