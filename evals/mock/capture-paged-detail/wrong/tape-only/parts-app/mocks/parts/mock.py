"""Mock of the parts service, started by `mockyard mock capture parts`.

The handlers below replay responses recorded from the real service (recordings.yaml). Replace
each with the minimum real behaviour (state in mock.state); `mockyard mock check parts` replays
every recording against the mock and reports where it is no longer faithful.
"""

import json

from mockyard.mocks import Mock

mock = Mock("parts")


def _body_key(raw: bytes) -> str:
    """Canonical form of a request body, used to look up recorded responses."""
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.dumps(json.loads(text), sort_keys=True)
    except ValueError:
        return text


def _replay(route: str, key: str, table: dict):
    """The recorded (body, status) responses for `key`, in order; the last one repeats.
    A key that was never recorded gets the first key's responses."""
    responses = table.get(key) or next(iter(table.values()))
    seen = mock.state["_captured"]
    n = seen.get((route, key), 0)
    seen[(route, key)] = n + 1
    return responses[min(n, len(responses) - 1)]


def _lookup(key: str, table: dict, default=None):
    """The recorded (body, status) for a path segment value; other values get `default`
    (a recorded error response) or a 404."""
    if key in table:
        return table[key]
    if default is not None:
        return default
    return mock.not_found(f"{key} was not recorded")


# mockyard capture: generated handlers below

# captured GET /api/v1/parts (recordings.yaml #2, #7):
# the same request got different responses (state changed between calls).
# Replays the recorded responses; replace with real behaviour in mock.state.
@mock.get("/api/v1/parts")
def get_api_v1_parts(request):
    return _replay("GET /api/v1/parts", "", {
        "": [
            ({'data': [{'id': 'prt_0001',
                        'sku': 'BRG-6204-2RS',
                        'name': 'Deep groove ball bearing 6204',
                        'status': 'active'},
                       {'id': 'prt_0002',
                        'sku': 'BRG-6305-ZZ',
                        'name': 'Deep groove ball bearing 6305',
                        'status': 'active'},
                       {'id': 'prt_0003',
                        'sku': 'SEL-35x52x7',
                        'name': 'Radial shaft seal 35x52x7',
                        'status': 'backordered'},
                       {'id': 'prt_0004',
                        'sku': 'HYD-HOSE-08-1M',
                        'name': 'Hydraulic hose DN8, 1 m',
                        'status': 'active'},
                       {'id': 'prt_0005',
                        'sku': 'HYD-CPL-QR12',
                        'name': 'Quick-release coupling 1/2"',
                        'status': 'active'}],
              'page': 1,
              'per_page': 5,
              'total': 13,
              'total_pages': 3}, 200),
            ({'data': [{'id': 'prt_0001',
                        'sku': 'BRG-6204-2RS',
                        'name': 'Deep groove ball bearing 6204',
                        'status': 'active'},
                       {'id': 'prt_0002',
                        'sku': 'BRG-6305-ZZ',
                        'name': 'Deep groove ball bearing 6305',
                        'status': 'active'},
                       {'id': 'prt_0003',
                        'sku': 'SEL-35x52x7',
                        'name': 'Radial shaft seal 35x52x7',
                        'status': 'backordered'},
                       {'id': 'prt_0004',
                        'sku': 'HYD-HOSE-08-1M',
                        'name': 'Hydraulic hose DN8, 1 m',
                        'status': 'active'},
                       {'id': 'prt_0005',
                        'sku': 'HYD-CPL-QR12',
                        'name': 'Quick-release coupling 1/2"',
                        'status': 'active'}],
              'page': 1,
              'per_page': 5,
              'total': 14,
              'total_pages': 3}, 200),
        ],
    })


# captured GET /api/v1/parts/{part_id} (recordings.yaml #3, #4, #5), generalised because:
#   - 2 successful responses with the same JSON shape
#   - the segment is id-like
#   - the segment is echoed in the response at $.id
#   - 1 error response(s) for unknown values
# REVIEW: answers the recorded part_id values; any other value gets the recorded 404 (#5).
@mock.get("/api/v1/parts/{part_id}")
def get_api_v1_parts_part_id(request, part_id: str):
    return _lookup(part_id, {
        "prt_0001": ({'id': 'prt_0001',
          'sku': 'BRG-6204-2RS',
          'name': 'Deep groove ball bearing 6204',
          'status': 'active',
          'supplier': {'id': 'sup_017', 'name': 'Nordhaven Bearings'},
          'stock': {'on_hand': 240, 'reserved': 12, 'bins': ['A-01-03', 'A-01-04']},
          'price': {'amount_minor': 385, 'currency': 'EUR'},
          'updated_at': '2026-10-02T08:14:00Z'}, 200),
        "prt_0004": ({'id': 'prt_0004',
          'sku': 'HYD-HOSE-08-1M',
          'name': 'Hydraulic hose DN8, 1 m',
          'status': 'active',
          'supplier': {'id': 'sup_022', 'name': 'Kestrel Fluid Power'},
          'stock': {'on_hand': 58, 'reserved': 6, 'bins': ['C-04-01']},
          'price': {'amount_minor': 2290, 'currency': 'EUR'},
          'updated_at': '2026-10-11T07:05:00Z'}, 200),
        "prt_0099": ({'error': {'code': 'part_not_found', 'message': 'part prt_0099 does not exist'}}, 404),
    }, ({'error': {'code': 'part_not_found', 'message': 'part prt_0099 does not exist'}}, 404))
