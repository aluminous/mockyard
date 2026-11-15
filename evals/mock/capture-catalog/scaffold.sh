#!/usr/bin/env bash
# Builds the workspace (cwd): the storefront CLI only. The catalog service stays opaque.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/catalog-app" storefront
