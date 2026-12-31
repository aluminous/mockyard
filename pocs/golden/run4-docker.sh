#!/usr/bin/env bash
# Golden capture session 4 without the old harness: the same steps as run4.sh on docker_stack.py.
# Stack up, record, check for OOM kills, slim, index, stack down (also on failure; KEEP=1 leaves
# it up). See "Capture without Kubernetes" in README.md.
set -euo pipefail
cd "$(dirname "$0")/../.."

cleanup() {
  if [[ "${KEEP:-0}" != "1" ]]; then
    uv run python pocs/golden/docker_stack.py down || true
  fi
}
trap cleanup EXIT

export GOLDEN_GATE_URL=http://127.0.0.1:28084 GOLDEN_SINK_URL=http://127.0.0.1:28090
mkdir -p pocs/golden/out
uv run python pocs/golden/docker_stack.py up
uv run python pocs/golden/za_artifact_expressions.py | tee pocs/golden/out/za_artifact_expressions.log
uv run python pocs/golden/docker_stack.py check
if grep -qE "^!! (case|timed out)" pocs/golden/out/za_artifact_expressions.log; then exit 1; fi
uv run python pocs/golden/slim.py --only features/artifact-expressions/
uv run python pocs/golden/index.py
