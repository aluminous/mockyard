#!/usr/bin/env node
import { createCatalog } from "../src/catalog/service.js";

const euro = (cents, currency) => `${(cents / 100).toFixed(2)} ${currency}`;

async function main([command, ...args]) {
  const catalog = createCatalog();
  switch (command) {
    case "health":
      console.log(await catalog.health());
      return 0;
    case "categories":
      for (const c of await catalog.listCategories()) console.log(`${c.name}\t${c.title}`);
      return 0;
    case "list": {
      const i = args.indexOf("--category");
      const category = i >= 0 ? args[i + 1] : undefined;
      for (const p of await catalog.allProducts({ category })) {
        console.log(`${p.sku}\t${p.name}\t${euro(p.priceCents, p.currency)}`);
      }
      return 0;
    }
    case "show": {
      const p = await catalog.product(args[0]);
      if (!p) {
        console.error(`no product ${args[0]}`);
        return 3;
      }
      console.log(JSON.stringify(p, null, 2));
      return 0;
    }
    case "low-stock": {
      const i = args.indexOf("--below");
      const below = i >= 0 ? Number(args[i + 1]) : 10;
      for (const p of await catalog.lowStock(below)) {
        console.log(`${p.sku}\t${p.stock.available} left at ${p.stock.warehouse}`);
      }
      return 0;
    }
    default:
      console.error("usage: catalog.js health|categories|list [--category C]|show SKU|low-stock [--below N]");
      return 2;
  }
}

main(process.argv.slice(2)).then(
  (code) => process.exit(code),
  (err) => {
    console.error(err.message);
    process.exit(1);
  },
);
