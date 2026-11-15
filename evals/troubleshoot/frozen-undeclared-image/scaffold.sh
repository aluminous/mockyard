#!/usr/bin/env bash
# Builds the workspace (cwd): billing-platform with its topology and the frozen diagnostics.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/billing-platform" billing-platform
