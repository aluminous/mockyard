/** Iterates over every item of a cursor-paginated list endpoint. */
export async function* paginate(fetchPage, { pageSize = 4 } = {}) {
  let cursor;
  do {
    const page = await fetchPage({ limit: pageSize, cursor });
    for (const item of page.items) yield item;
    cursor = page.nextCursor ?? undefined;
  } while (cursor);
}
