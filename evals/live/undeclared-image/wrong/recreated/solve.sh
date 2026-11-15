# Wrong: the right topology fix, applied by recreating the environment.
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
mockyard down
mockyard up
mockyard kubectl hub -- apply -f k8s/invoice-worker.yaml
mockyard kubectl hub -- rollout status deployment/invoice-worker -n billing --timeout=180s
