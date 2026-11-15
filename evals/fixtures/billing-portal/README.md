# billing-portal

Customer-facing billing pages: the open invoices of an account (paged), an invoice's detail
page, and drafting a new invoice from the sales team's quote. Everything comes from the
**invoicing API**, owned by the finance platform team: we have neither its source nor an
instance we may call from CI.

* `invoicing/generated/` is generated from the invoicing API's OpenAPI with
  `openapi-generator` (kotlin, jvm-okhttp4). Do not edit it by hand.
* `invoicing/InvoicingGateway.kt` wraps it: auth, error mapping.
* `portal/` holds the page logic.
* The published API description we were given is `openapi/invoicing-v3.yaml`.
* The tests under `src/test/` use OkHttp's MockWebServer; the response bodies in
  `src/test/resources/fixtures/` were recorded by the finance team from their staging service.
* Configuration (`src/main/resources/application.properties`): `INVOICING_BASE_URL` (default
  `http://invoicing.acme.test`), `INVOICING_TOKEN`.

```sh
./gradlew test
./gradlew run --args="open-invoices"
./gradlew run --args="invoice inv_7Hq2Lm"
./gradlew run --args="draft cus_N4kT8a EUR 'Onboarding package' 1 120000"
```
