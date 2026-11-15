// HTTP wrapper for the payouts service: auth header, JSON, retries on 429, error mapping.
import {
  AuthError,
  IdempotencyConflictError,
  NotFoundError,
  PayoutsError,
  RateLimitedError,
  ValidationError,
} from './errors.js';

const defaultSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function createHttp({ baseUrl, token, maxRetries = 3, fetchImpl = globalThis.fetch, sleep = defaultSleep }) {
  async function request(method, path, { query, body, headers = {} } = {}) {
    const url = new URL(baseUrl + path);
    for (const [k, v] of Object.entries(query || {})) url.searchParams.set(k, String(v));
    const init = {
      method,
      headers: {
        Accept: 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        ...headers,
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    };
    for (let attempt = 0; ; attempt++) {
      const res = await fetchImpl(url.toString(), init);
      const text = await res.text();
      const data = text ? JSON.parse(text) : null;
      if (res.ok) return data;
      if (res.status === 429) {
        const retryAfter = Number.parseInt(res.headers.get('retry-after') ?? '', 10);
        const seconds = Number.isFinite(retryAfter) ? retryAfter : 1;
        if (attempt < maxRetries) {
          await sleep(seconds * 1000);
          continue;
        }
        throw new RateLimitedError(`payouts: rate limited (${data?.detail})`, 429, data, seconds);
      }
      throw toError(res.status, data, `${method} ${path}`);
    }
  }
  return { request };
}

export function toError(status, data, what) {
  const detail = data?.detail;
  switch (status) {
    case 401:
      return new AuthError(`payouts: ${detail ?? 'unauthorized'} (${what})`, status, data);
    case 404:
      return new NotFoundError(`payouts: ${detail ?? 'not found'}`, status, data);
    case 409:
      if (detail && typeof detail === 'object' && detail.code) {
        return new IdempotencyConflictError(`payouts: ${detail.code}: ${detail.message}`, status, data);
      }
      return new PayoutsError(`payouts: conflict (${what})`, status, data);
    case 422:
      return new ValidationError(`payouts: invalid request (${what})`, status, data);
    default:
      return new PayoutsError(`payouts: HTTP ${status} (${what})`, status, data);
  }
}
