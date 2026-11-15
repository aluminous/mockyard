export function loadConfig(env = process.env) {
  return {
    baseUrl: (env.PAYOUTS_URL || 'http://payouts.internal').replace(/\/+$/, ''),
    token: env.PAYOUTS_TOKEN || '',
    accountCurrency: env.TREASURY_ACCOUNT_CURRENCY || 'EUR',
    maxRetries: Number(env.PAYOUTS_MAX_RETRIES || 3),
  };
}
