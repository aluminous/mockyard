# storefront-catalog-cli

Back-office CLI for the storefront team. It talks to the **catalog service**
(`CATALOG_URL`, bearer token in `CATALOG_TOKEN`; both read from `.env` or the environment).

```sh
node bin/catalog.js health                 # service health
node bin/catalog.js categories             # list categories
node bin/catalog.js list                   # every product, all pages
node bin/catalog.js list --category garden # one category
node bin/catalog.js show KIT-1001          # one product
node bin/catalog.js low-stock --below 10   # products to reorder
```

`npm test` runs the unit tests (no network).
