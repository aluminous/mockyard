import { loadConfig } from "../config.js";
import { HttpClient, HttpError } from "../http/client.js";
import { acceptJsonInterceptor, authInterceptor, requestIdInterceptor } from "../http/interceptors.js";
import { CategoriesApi, ProductsApi, SystemApi } from "./api.js";
import { paginate } from "./pagination.js";

export function createCatalog(config = loadConfig()) {
  const http = new HttpClient({
    baseUrl: config.baseUrl,
    timeoutMs: config.timeoutMs,
    retries: config.retries,
    interceptors: [acceptJsonInterceptor(), requestIdInterceptor(), authInterceptor(config)],
  });
  return new CatalogService(new ProductsApi(http), new CategoriesApi(http), new SystemApi(http));
}

export class CatalogService {
  constructor(products, categories, system) {
    this.products = products;
    this.categories = categories;
    this.system = system;
  }

  health() {
    return this.system.health();
  }

  async listCategories() {
    return (await this.categories.listCategories()).categories;
  }

  async allProducts({ category } = {}) {
    const out = [];
    for await (const p of paginate((q) => this.products.listProducts({ ...q, category }))) {
      out.push(p);
    }
    return out;
  }

  /** Returns null for an unknown SKU (the service answers 404). */
  async product(sku) {
    try {
      return await this.products.getProduct(sku);
    } catch (err) {
      if (err instanceof HttpError && err.status === 404) return null;
      throw err;
    }
  }

  async lowStock(below) {
    return (await this.allProducts()).filter((p) => p.stock.available < below);
  }
}
