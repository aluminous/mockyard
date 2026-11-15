/**
 * Small fetch wrapper: request interceptors, timeouts, retries on 429/502/503/504 with
 * Retry-After support, and JSON errors turned into HttpError.
 */
export class HttpError extends Error {
  constructor(status, body, url) {
    super(`HTTP ${status} from ${url}: ${body?.message ?? JSON.stringify(body)}`);
    this.status = status;
    this.body = body;
    this.url = url;
  }
}

const RETRYABLE = new Set([429, 502, 503, 504]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export class HttpClient {
  constructor({ baseUrl, timeoutMs = 5000, retries = 2, interceptors = [] }) {
    this.baseUrl = baseUrl;
    this.timeoutMs = timeoutMs;
    this.retries = retries;
    this.interceptors = interceptors;
  }

  buildUrl(path, query = {}) {
    const url = new URL(this.baseUrl + path);
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
    }
    return url;
  }

  async request(method, path, { query, body } = {}) {
    const url = this.buildUrl(path, query);
    for (let attempt = 0; ; attempt++) {
      let req = { method, url, headers: new Headers() };
      if (body !== undefined) req.headers.set("Content-Type", "application/json");
      for (const intercept of this.interceptors) req = intercept(req);
      const res = await fetch(req.url, {
        method: req.method,
        headers: req.headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
      if (RETRYABLE.has(res.status) && attempt < this.retries) {
        const after = Number(res.headers.get("Retry-After") ?? 0);
        await sleep(after > 0 ? after * 1000 : 200 * 2 ** attempt);
        continue;
      }
      const text = await res.text();
      const data = text ? JSON.parse(text) : null;
      if (!res.ok) throw new HttpError(res.status, data, url.toString());
      return data;
    }
  }

  get(path, opts) {
    return this.request("GET", path, opts);
  }
}
