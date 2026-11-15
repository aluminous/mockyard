# treasury-app

Settles approved supplier invoices. For each invoice it asks the **payouts service** for an FX
quote when the invoice is not in the paying account's currency, then creates a payout, and
later shows the payout's status.

* `src/payouts/client.js`: the payouts API (one function per endpoint).
* `src/payouts/http.js`: the HTTP wrapper: bearer token, retries after `429 Retry-After`, and
  the mapping of error responses to `src/payouts/errors.js`.
* `src/settlement.js`: the settlement flow (what happens on a duplicate, a validation error, an
  expired token).
* Configuration: `PAYOUTS_URL` (default `http://payouts.internal`), `PAYOUTS_TOKEN`.

```sh
node bin/treasury.js settle examples/invoice-2041.json
node bin/treasury.js status po_1001
node bin/treasury.js quote EUR USD
npm test
```

The payouts service's source is checked out next to this repository (`../payouts-service`).
