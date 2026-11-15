import { randomUUID } from "node:crypto";

/** Adds the bearer token and the client id to every catalog request. */
export function authInterceptor({ token, clientId }) {
  return (req) => {
    if (token) req.headers.set("Authorization", `Bearer ${token}`);
    req.headers.set("X-Client-Id", clientId);
    return req;
  };
}

/** Correlates requests across services. */
export function requestIdInterceptor() {
  return (req) => {
    if (!req.headers.has("X-Request-Id")) req.headers.set("X-Request-Id", randomUUID());
    return req;
  };
}

export function acceptJsonInterceptor() {
  return (req) => {
    req.headers.set("Accept", "application/json");
    return req;
  };
}
