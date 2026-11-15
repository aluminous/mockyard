#!/usr/bin/env bash
# Builds the workspace (cwd): the Kotlin caller and, next to it, the Spring service's source.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/shipping-app" shipping-app
cp -R "$fixtures/fulfillment-service" fulfillment-service
