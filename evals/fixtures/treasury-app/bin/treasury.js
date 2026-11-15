#!/usr/bin/env node
import { readFileSync } from 'node:fs';

import { loadConfig } from '../src/config.js';
import { createPayoutsClient } from '../src/payouts/client.js';
import { NotFoundError } from '../src/payouts/errors.js';
import { payoutStatus, settleInvoice } from '../src/settlement.js';

const [command, ...args] = process.argv.slice(2);
const config = loadConfig();
const client = createPayoutsClient(config);

try {
  switch (command) {
    case 'settle': {
      const invoice = JSON.parse(readFileSync(args[0], 'utf8'));
      const result = await settleInvoice(client, invoice, { accountCurrency: config.accountCurrency });
      console.log(JSON.stringify(result, null, 2));
      process.exitCode = result.outcome === 'paid' ? 0 : 2;
      break;
    }
    case 'status':
      console.log(await payoutStatus(client, args[0]));
      break;
    case 'quote': {
      const q = await client.getQuote(args[0], args[1]);
      console.log(`${q.sell}/${q.buy} ${q.rate}`);
      break;
    }
    default:
      console.error('usage: treasury settle <invoice.json> | status <payout id> | quote <sell> <buy>');
      process.exitCode = 64;
  }
} catch (err) {
  console.error(err.message);
  process.exitCode = err instanceof NotFoundError ? 3 : 1;
}
