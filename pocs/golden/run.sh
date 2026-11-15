#!/usr/bin/env bash
# Golden capture of real Spinnaker 1.25.4: bring the stack up, run every scenario, index the
# fixtures, tear everything down (also on failure). Run from anywhere; takes about 1.5 hours
# on an arm64 Mac (amd64 images under emulation).
#
#   pocs/golden/run.sh            # full capture into fixtures/spinnaker/1.25.4/
#   KEEP=1 pocs/golden/run.sh     # leave the cluster running afterwards
#
# Prerequisites: see pocs/golden/README.md (GOLDEN_WORKTREE: a worktree of the old harness;
# GOLDEN_BUNDLE: checksum-verified image archives).
set -euo pipefail
cd "$(dirname "$0")/../.."

cleanup() {
  if [[ "${KEEP:-0}" != "1" ]]; then
    uv run python pocs/golden/stack.py down || true
  fi
}
trap cleanup EXIT

mkdir -p pocs/golden/out
uv run python pocs/golden/stack.py up
# a_gate_api records the initial (empty) Gate state, so it runs first on a fresh stack.
for script in a_gate_api b_reference c_variants d_failures f_expressions e_echo h_github_artifact g_versions \
    j_preconditions k_wait_judgment m_manifests p_bake q_child_pipeline r_composite s_expressions2; do
  echo "=== ${script}"
  uv run python "pocs/golden/${script}.py"
done
GOLDEN_VERSIONS_DIR=stages/versions uv run python pocs/golden/g_versions.py
uv run python pocs/golden/slim.py
uv run python pocs/golden/index.py
echo "golden capture complete: fixtures/spinnaker/1.25.4/"
