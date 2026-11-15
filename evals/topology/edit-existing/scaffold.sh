#!/usr/bin/env bash
# Builds the workspace (cwd): orders-app with its working single-cluster topology.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/orders-app" orders-app
