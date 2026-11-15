#!/usr/bin/env bash
# Builds the workspace (cwd): the parts-app CLI only. The parts service stays opaque.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/parts-app" parts-app
