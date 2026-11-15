import os
import urllib.request

import httpx
import requests

BASE = os.environ.get("ORDERS_URL", "http://orders.internal")
client = httpx.Client(base_url=BASE)
session = requests.Session()


def get_user(user):
    return requests.get(f"{BASE}/v1/users/{user['id']}", timeout=5).json()


def create_order(sku):
    return client.post("/v1/orders", json={"sku": sku}).json()


def delete_order(order_id):
    return session.request("DELETE", BASE + "/v1/orders/" + order_id)


def set_status(oid, status):
    return client.put(
        f"/v1/orders/{oid}/status?notify=1",
        json={"status": status},
    )


def ping():
    req = urllib.request.Request(BASE + "/v1/ping", method="POST")
    return urllib.request.urlopen(req)


def follow(url):
    return requests.get(url)


def lookup(config):
    return config.get("timeout", 5)
