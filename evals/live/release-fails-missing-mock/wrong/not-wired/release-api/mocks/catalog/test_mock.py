from .mock import mock


def test_registered_component_is_open_for_deploys():
    c = mock.test_client()
    r = c.get("/api/v2/components/acme/release-app", params={"include": "owner,deploy"},
              headers={"Authorization": "Bearer t", "X-Catalog-Client": "release-api"})
    assert r.status_code == 200
    comp = r.json()["component"]
    assert comp["owner"]["team"] and comp["deploy"]["open"] is True


def test_unknown_component_is_404():
    c = mock.test_client()
    r = c.get("/api/v2/components/acme/nope", headers={"Authorization": "Bearer t"})
    assert r.status_code == 404
