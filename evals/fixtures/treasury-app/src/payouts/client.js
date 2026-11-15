// The payouts service API, one function per endpoint.
import { createHttp } from './http.js';

export function createPayoutsClient(config, deps = {}) {
  const http = createHttp({ ...config, ...deps });

  return {
    /** A payout for one invoice; the key makes a retried settlement safe. */
    createPayout(invoice) {
      return http.request('POST', '/v1/payouts', {
        headers: { 'Idempotency-Key': `payout-${invoice.id}` },
        body: {
          invoice_id: invoice.id,
          amount_minor: invoice.amountMinor,
          currency: invoice.currency,
          beneficiary: { name: invoice.supplier.name, iban: invoice.supplier.iban },
          reference: invoice.reference,
        },
      });
    },

    getPayout(payoutId) {
      return http.request('GET', `/v1/payouts/${encodeURIComponent(payoutId)}`);
    },

    getQuote(sell, buy) {
      return http.request('GET', '/v1/fx/quote', { query: { sell, buy } });
    },
  };
}
