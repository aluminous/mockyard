#!/usr/bin/env bash
# Builds the workspace (cwd): the Node caller and, next to it, the FastAPI service's source.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/treasury-app" treasury-app
cp -R "$fixtures/payouts-service" payouts-service
find treasury-app payouts-service -name __pycache__ -type d -prune -exec rm -rf {} +
