"""Unit tests of the client against a fake transport (no network)."""

import unittest

import httpx

from partsctl.client import PartNotFound, PartsClient
from partsctl.config import Settings

SETTINGS = Settings(base_url="http://parts.test", api_key="pk_dev_test")


def client_with(handler):
    return PartsClient(SETTINGS, transport=httpx.MockTransport(handler))


class ClientTest(unittest.TestCase):
    def test_list_sends_page_and_key(self):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["key"] = request.headers.get("x-api-key")
            return httpx.Response(200, json={"data": [], "page": 2, "per_page": 5,
                                             "total": 0, "total_pages": 1})

        with client_with(handler) as c:
            c.list_parts(page=2)
        self.assertEqual(seen["url"], "http://parts.test/api/v1/parts?page=2&per_page=5")
        self.assertEqual(seen["key"], "pk_dev_test")

    def test_unknown_part_raises_not_found(self):
        def handler(request):
            return httpx.Response(404, json={"error": {"code": "part_not_found",
                                                       "message": "part prt_9 does not exist"}})

        with client_with(handler) as c, self.assertRaises(PartNotFound) as ctx:
            c.get_part("prt_9")
        self.assertEqual(ctx.exception.message, "part prt_9 does not exist")


if __name__ == "__main__":
    unittest.main()
