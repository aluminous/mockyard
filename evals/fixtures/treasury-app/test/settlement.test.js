import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createPayoutsClient } from '../src/payouts/client.js';
import { NotFoundError, RateLimitedError } from '../src/payouts/errors.js';
import { payoutStatus, settleInvoice } from '../src/settlement.js';

const INVOICE = {
  id: 'inv-2041',
  amountMinor: 125000,
  currency: 'USD',
  reference: 'INV-2041 Brightline',
  supplier: { name: 'Brightline BV', iban: 'NL91ABNA0417164300' },
};

const PAYOUT = {
  id: 'po_1001',
  invoice_id: 'inv-2041',
  amount_minor: 125000,
  currency: 'USD',
  beneficiary: { name: 'Brightline BV', iban: 'NL91ABNA0417164300' },
  reference: 'INV-2041 Brightline',
  status: 'pending',
};

/** A fetch that answers from a queue of [status, body, headers] and records the requests. */
function fakeFetch(responses) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, ...init, body: init.body ? JSON.parse(init.body) : undefined });
    const [status, body, headers = {}] = responses.shift();
    return new Response(body === null ? '' : JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json', ...headers },
    });
  };
  return { fetchImpl, calls };
}

function client(responses, extra = {}) {
  const fake = fakeFetch(responses);
  const sleeps = [];
  const c = createPayoutsClient(
    { baseUrl: 'http://payouts.internal', token: 't0k3n', maxRetries: 2, ...extra },
    { fetchImpl: fake.fetchImpl, sleep: async (ms) => sleeps.push(ms) },
  );
  return { c, calls: fake.calls, sleeps };
}

const QUOTE = { sell: 'EUR', buy: 'USD', rate: '1.0842', valid_for_seconds: 30 };

test('settles with a quote and an idempotent payout', async () => {
  const { c, calls } = client([[200, QUOTE], [201, PAYOUT]]);
  const result = await settleInvoice(c, INVOICE, { log: {} });
  assert.equal(result.outcome, 'paid');
  assert.equal(result.payout.id, 'po_1001');
  assert.equal(calls[0].url, 'http://payouts.internal/v1/fx/quote?sell=EUR&buy=USD');
  assert.equal(calls[1].method, 'POST');
  assert.equal(calls[1].headers['Idempotency-Key'], 'payout-inv-2041');
  assert.equal(calls[1].headers.Authorization, 'Bearer t0k3n');
  assert.deepEqual(calls[1].body.beneficiary, { name: 'Brightline BV', iban: 'NL91ABNA0417164300' });
});

test('a reused idempotency key with other details goes to review, not paid twice', async () => {
  const conflict = {
    detail: {
      code: 'idempotency_key_reused',
      message: 'Idempotency-Key payout-inv-2041 was already used with a different request body',
    },
  };
  const { c } = client([[200, QUOTE], [409, conflict]]);
  const result = await settleInvoice(c, INVOICE, { log: {} });
  assert.deepEqual(result, { outcome: 'needs-review', reason: 'idempotency_key_reused', quote: QUOTE });
});

test('validation errors are reported per field', async () => {
  const invalid = {
    detail: [
      { type: 'greater_than', loc: ['body', 'amount_minor'], msg: 'Input should be greater than 0', input: 0, ctx: { gt: 0 } },
      { type: 'string_pattern_mismatch', loc: ['body', 'beneficiary', 'iban'], msg: "String should match pattern '^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$'", input: 'n/a', ctx: { pattern: '^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$' } },
    ],
  };
  const { c } = client([[422, invalid]]);
  const result = await settleInvoice(c, { ...INVOICE, currency: 'EUR' }, { log: {} });
  assert.equal(result.outcome, 'rejected');
  assert.deepEqual(Object.keys(result.fields), ['amount_minor', 'beneficiary.iban']);
});

test('quotes are retried after Retry-After', async () => {
  const { c, sleeps } = client([[429, { detail: 'rate limit exceeded: 3 quotes per 60 s' }, { 'Retry-After': '7' }], [200, QUOTE]]);
  assert.deepEqual(await c.getQuote('EUR', 'USD'), QUOTE);
  assert.deepEqual(sleeps, [7000]);
});

test('gives up when the rate limit persists', async () => {
  const limited = [429, { detail: 'rate limit exceeded: 3 quotes per 60 s' }, { 'Retry-After': '60' }];
  const { c } = client([limited, limited, limited]);
  await assert.rejects(c.getQuote('EUR', 'USD'), RateLimitedError);
});

test('a missing token is reported as a configuration problem', async () => {
  const { c } = client([[401, { detail: 'Not authenticated' }, { 'WWW-Authenticate': 'Bearer' }]], { token: '' });
  await assert.rejects(settleInvoice(c, { ...INVOICE, currency: 'EUR' }, { log: {} }), /PAYOUTS_TOKEN/);
});

test('status of a payout, and of an unknown one', async () => {
  const { c } = client([[200, PAYOUT], [404, { detail: 'payout po_9999 not found' }]]);
  assert.equal(await payoutStatus(c, 'po_1001'), 'po_1001 pending 1250.00 USD -> Brightline BV');
  await assert.rejects(payoutStatus(c, 'po_9999'), NotFoundError);
});
