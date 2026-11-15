#!/usr/bin/env bash
# The workspace (cwd): release-api with its test environment; names carry the run prefix.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/release-live/release-api" release-api
sed -i.bak "s/@PREFIX@/${RUN_PREFIX:?}/" release-api/mockyard.yaml && rm release-api/mockyard.yaml.bak
