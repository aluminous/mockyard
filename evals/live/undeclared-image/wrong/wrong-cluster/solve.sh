# Wrong: copies the neighbouring entry's scope (`east`), but the worker runs in the hub.
set -e
cd billing-platform
python3 - <<'PY'
from pathlib import Path
p = Path("mockyard.yaml")
s = p.read_text()
s = s.replace("  - {ref: docker.io/library/python:3.12-alpine, clusters: [east]}\n",
              "  - {ref: docker.io/library/python:3.12-alpine, clusters: [east]}\n"
              "  - {ref: docker.io/library/python:3.12-slim-bookworm, clusters: [east]}\n")
p.write_text(s)
PY
mockyard up
mockyard kubectl hub -- delete pod -n billing -l app=invoice-worker
sleep 20
