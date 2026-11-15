#!/usr/bin/env bash
# Builds the workspace (cwd): the Kotlin caller with its tests and the published API
# description. The invoicing service itself (fixtures/invoicing-truth) stays hidden.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/billing-portal" billing-portal
