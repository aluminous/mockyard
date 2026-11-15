from .mock import mock


def test_answers():
    assert mock.test_client().get("/api/v2/components/acme/release-app").status_code == 200
