# fulfillment-service

Creates and tracks shipments for orders. Owned by the logistics team.

* `POST /api/v1/shipments` create a shipment for an order (201)
* `GET /api/v1/shipments/{id}` one shipment
* `GET /api/v1/shipments?orderId=` shipments of an order (paged)
* `POST /api/v1/shipments/{id}/cancel` cancel a shipment that has not been dispatched
* `GET /actuator/health`

Shipments move `CREATED -> DISPATCHED -> DELIVERED` when the warehouse reports events (Kafka,
not part of this API); `CREATED -> CANCELLED` through the cancel endpoint.

Every `/api/**` call needs `Authorization: Bearer <service token>`.

`./gradlew bootRun` (port 8080), `./gradlew test`.
