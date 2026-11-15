#!/usr/bin/env bash
# The workspace (cwd): billing-platform with its topology; names carry the run prefix.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/billing-live" billing-platform
sed -i.bak "s/@PREFIX@/${RUN_PREFIX:?}/" billing-platform/mockyard.yaml
rm billing-platform/mockyard.yaml.bak
