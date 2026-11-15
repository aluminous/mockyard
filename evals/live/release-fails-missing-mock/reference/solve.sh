# Reference: the catalog mock (overlaid from reference/), checked, then wired into the hub.
set -e
cd release-api
mockyard mock check catalog --dir mocks
mockyard wire
