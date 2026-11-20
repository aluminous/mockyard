"""Self-tests of the analysis-verdict mock (run by `mockyard mock check`)."""


def test_default_is_pass(client):
    assert client.get("/verdict/any").json() == {"key": "any", "verdict": "pass", "value": 1.0}


def test_verdicts_per_key(client):
    for verdict, value in (("fail", 0.0), ("inconclusive", 0.5), ("pass", 1.0)):
        assert client.put("/control/a", json={"verdict": verdict}).status_code == 200
        assert client.get("/verdict/a").json()["value"] == value
    assert client.get("/verdict/b").json()["verdict"] == "pass"


def test_hang_is_a_measurement_error(client):
    client.put("/control/a", json={"verdict": "hang"})
    assert client.get("/verdict/a").status_code == 503


def test_prometheus_post_and_get(client):
    client.put("/control/checkout", json={"value": 0.25})
    body = client.post("/api/v1/query", content="query=error_rate%7Bapp%3D%22checkout%22%7D",
                       headers={"content-type": "application/x-www-form-urlencoded"}).json()
    assert body["status"] == "success"
    assert body["data"]["result"][0]["value"][1] == "0.25"
    other = client.get("/api/v1/query", params={"query": "up"}).json()
    assert other["data"]["result"][0]["value"][1] == "1.0"


def test_bad_verdict(client):
    assert client.put("/control/a", json={"verdict": "maybe"}).status_code == 400


def test_values_for_your_own_conditions(client):
    # an error-rate template: `successCondition: result[0] < 0.02`, no failureCondition
    assert client.put("/values/default", json={"pass": 0.0, "fail": 1.0}).status_code == 200
    q = {"query": 'rate(errors{app="checkout"}[1m])'}
    first = client.get("/api/v1/query", params=q).json()["data"]["result"][0]
    assert first["value"][1] == "0.0"
    client.put("/control/checkout", json={"verdict": "fail"})
    assert client.get("/api/v1/query", params=q).json()["data"]["result"][0]["value"][1] == "1.0"
    # no value is inconclusive without a failureCondition
    assert client.put("/control/checkout", json={"verdict": "inconclusive"}).status_code == 400
    client.put("/values/checkout", json={"pass": 5, "fail": 50, "inconclusive": 20})
    assert client.get("/verdict/checkout").json()["value"] == 50.0
    assert client.get("/verdict/other").json()["value"] == 0.0
