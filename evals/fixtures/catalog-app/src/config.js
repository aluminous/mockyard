import { readFileSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");

/** Reads KEY=value lines from .env without overriding the real environment. */
function loadDotEnv(file = join(root, ".env")) {
  if (!existsSync(file)) return;
  for (const line of readFileSync(file, "utf8").split("\n")) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && process.env[m[1]] === undefined) process.env[m[1]] = m[2];
  }
}

export function loadConfig() {
  loadDotEnv();
  return {
    baseUrl: (process.env.CATALOG_URL ?? "http://catalog.internal").replace(/\/+$/, ""),
    token: process.env.CATALOG_TOKEN ?? "",
    clientId: process.env.CATALOG_CLIENT_ID ?? "storefront",
    timeoutMs: Number(process.env.CATALOG_TIMEOUT_MS ?? 5000),
    retries: Number(process.env.CATALOG_RETRIES ?? 2),
  };
}
