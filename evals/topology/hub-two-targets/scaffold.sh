#!/usr/bin/env bash
# Builds the workspace (cwd): the payments-app repository without a topology.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/payments-app" payments-app
