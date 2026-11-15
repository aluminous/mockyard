import { test } from "node:test";
import assert from "node:assert/strict";
import { paginate } from "../src/catalog/pagination.js";

test("paginate follows nextCursor until null", async () => {
  const pages = { undefined: { items: [1, 2], nextCursor: "b" }, b: { items: [3], nextCursor: null } };
  const seen = [];
  for await (const x of paginate(async ({ cursor }) => pages[cursor])) seen.push(x);
  assert.deepEqual(seen, [1, 2, 3]);
});
