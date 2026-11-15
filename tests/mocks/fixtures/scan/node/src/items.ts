import axios from "axios";

const BASE = process.env.ITEMS_URL ?? "http://items.internal";

export async function getItem(id: string) {
  return (await fetch(`${BASE}/api/items/${id}`)).json();
}

export async function createItem(item: object) {
  const r = await fetch(`${BASE}/api/items`, {
    method: "POST",
    body: JSON.stringify(item),
  });
  return r.json();
}

export function removeItem(item: { id: string }) {
  return axios.delete(`/api/items/${item.id}`);
}

export function renameItem(api: any, id: string, name: string) {
  return api.patch("api/items/" + id, { name });
}
