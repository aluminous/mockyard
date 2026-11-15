// Generated from catalog-service openapi v2 by the storefront sdk generator. Do not edit.
// (Regenerate with `npm run sdk` in the storefront-sdk repository.)

export class ProductsApi {
  /** @param {import("../http/client.js").HttpClient} http */
  constructor(http) {
    this.http = http;
  }

  /** GET /v2/products — cursor pagination; `nextCursor` is null on the last page. */
  listProducts({ limit, cursor, category } = {}) {
    return this.http.get(ProductsApi.PATHS.list, { query: { limit, cursor, category } });
  }

  /** GET /v2/products/{sku} */
  getProduct(sku) {
    return this.http.get(ProductsApi.PATHS.get.replace("{sku}", encodeURIComponent(sku)));
  }
}
ProductsApi.PATHS = { list: "/v2/products", get: "/v2/products/{sku}" };

export class CategoriesApi {
  constructor(http) {
    this.http = http;
  }

  /** GET /v2/categories */
  listCategories() {
    return this.http.get("/v2/categories");
  }
}

export class SystemApi {
  constructor(http) {
    this.http = http;
  }

  /** GET /healthz */
  health() {
    return this.http.get("/healthz");
  }
}
