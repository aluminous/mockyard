#!/usr/bin/env bash
# Golden capture session 4 (fixtures/spinnaker/1.25.4/features/artifact-expressions/): stack up,
# za_artifact_expressions.py, slim and index, stack down (also on failure; KEEP=1 leaves it up).
# Needs GOLDEN_WORKTREE, GOLDEN_BUNDLE and the Echo archive (see README.md).
set -euo pipefail
cd "$(dirname "$0")/../.."

cleanup() {
  if [[ "${KEEP:-0}" != "1" ]]; then
    uv run python pocs/golden/stack.py down || true
  fi
}
trap cleanup EXIT

uv run python pocs/golden/stack.py up
uv run python pocs/golden/za_artifact_expressions.py
uv run python pocs/golden/slim.py --only features/artifact-expressions/
uv run python pocs/golden/index.py
