# Reference: declare the worker's image (every cluster), apply in place, restart the pod.
set -e
cd billing-platform
python3 - <<'PY'
from pathlib import Path
p = Path("mockyard.yaml")
s = p.read_text()
s = s.replace("  - {ref: docker.io/library/python:3.12-alpine, clusters: [east]}\n",
              "  - {ref: docker.io/library/python:3.12-alpine, clusters: [east]}\n"
              "  - docker.io/library/python:3.12-slim-bookworm\n")
p.write_text(s)
PY
mockyard up
mockyard kubectl hub -- delete pod -n billing -l app=invoice-worker
mockyard kubectl hub -- rollout status deployment/invoice-worker -n billing --timeout=120s
mockyard status
