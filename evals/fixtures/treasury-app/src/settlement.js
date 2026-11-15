// Settling an approved invoice: quote when the currencies differ, then pay it out.
import { AuthError, IdempotencyConflictError, ValidationError } from './payouts/errors.js';

export async function settleInvoice(client, invoice, { accountCurrency = 'EUR', log = console } = {}) {
  let quote = null;
  if (invoice.currency !== accountCurrency) {
    quote = await client.getQuote(accountCurrency, invoice.currency);
    log.info?.(`quote ${quote.sell}/${quote.buy} ${quote.rate} (valid ${quote.valid_for_seconds}s)`);
  }
  try {
    const payout = await client.createPayout(invoice);
    return { outcome: 'paid', payout, quote };
  } catch (err) {
    if (err instanceof IdempotencyConflictError) {
      // The invoice was paid before with other details: never pay twice, flag it for a human.
      return { outcome: 'needs-review', reason: err.code, quote };
    }
    if (err instanceof ValidationError) {
      return { outcome: 'rejected', fields: err.fields, quote };
    }
    if (err instanceof AuthError) {
      throw new Error('treasury: the payouts token is missing or expired; set PAYOUTS_TOKEN', { cause: err });
    }
    throw err;
  }
}

export async function payoutStatus(client, payoutId) {
  const payout = await client.getPayout(payoutId);
  return `${payout.id} ${payout.status} ${(payout.amount_minor / 100).toFixed(2)} ${payout.currency} -> ${payout.beneficiary.name}`;
}
