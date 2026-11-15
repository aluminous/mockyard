# shipping-app

Checkout-side shipping logic. When an order is paid it asks the **fulfillment service** for a
shipment, shows its status on the order page, and lets customer service cancel it before it
leaves the warehouse.

* The fulfillment client in `fulfillment/generated/` is generated from the service's OpenAPI
  (`openapi-generator`, kotlin/okhttp). Do not edit it by hand.
* `fulfillment/FulfillmentGateway.kt` wraps it: auth, retries, error mapping.
* Configuration: `FULFILLMENT_BASE_URL` (default `http://fulfillment.internal:8080`),
  `FULFILLMENT_TOKEN`.

The service's source is checked out next to this repository (`../fulfillment-service`).
