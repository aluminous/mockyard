// usage: node node_client.mjs fetch|https|axios URL [node_modules dir]  (env vars configure it)
import { createRequire } from "node:module";
const [lib, url, modules] = process.argv.slice(2);
try {
  if (lib === "fetch") {
    const r = await fetch(url);
    console.log(r.status);
    console.log(await r.text());
  } else if (lib === "https") {
    const mod = url.startsWith("https:") ? await import("node:https") : await import("node:http");
    await new Promise((resolve, reject) => {
      mod.get(url, (res) => {
        let body = "";
        res.on("data", (c) => (body += c));
        res.on("end", () => { console.log(res.statusCode); console.log(body); resolve(); });
      }).on("error", reject);
    });
  } else if (lib === "axios") {
    const require = createRequire(modules + "/");
    const axios = require("axios");
    const r = await axios.get(url, { transformResponse: (x) => x, timeout: 10000 });
    console.log(r.status);
    console.log(r.data);
  }
} catch (e) {
  console.error(`${e.name}: ${e.message}` + (e.cause ? ` (cause: ${e.cause.code || ""} ${e.cause.message})` : "") + (e.code ? ` [${e.code}]` : ""));
  process.exit(1);
}
