#!/usr/bin/env bash
# Golden capture session 3 (fixtures/spinnaker/1.25.4/features/) on a stack brought up with
# `stack.py up`: auth first (creates refapp), the Rollouts controller, then the six feature
# scripts in parallel (logs in pocs/golden/out/<script>.log), then slim and index.
# Needs GOLDEN_WORKTREE and ROLLOUTS_ARCHIVE (see README.md).
set -euo pipefail
cd "$(dirname "$0")/../.."
mkdir -p pocs/golden/out
uv run python pocs/golden/z_auth.py
uv run python pocs/golden/y_rollouts.py install
pids=()
for script in t_concurrency u_triggers v_artifacts w_run_job x_timeouts y_rollouts; do
  uv run python -u "pocs/golden/${script}.py" > "pocs/golden/out/${script}.log" 2>&1 &
  pids+=($!)
done
for pid in "${pids[@]}"; do wait "$pid" || echo "a capture script failed (see pocs/golden/out/*.log)"; done
uv run python pocs/golden/slim.py --only features/
uv run python pocs/golden/index.py
