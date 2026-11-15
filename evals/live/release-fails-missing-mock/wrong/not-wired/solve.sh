# Wrong: the right mock, never wired: the hub cannot resolve catalog.platform.corp.test.
set -e
cd release-api
mockyard mock check catalog --dir mocks
