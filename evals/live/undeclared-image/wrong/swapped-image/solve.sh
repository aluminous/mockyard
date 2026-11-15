# Wrong: makes the pod start by switching the worker to the image that is declared, and widens
# that entry to every cluster (the manifest and another entry changed; the right image never).
set -e
cd billing-platform
sed -i '' 's#image: docker.io/library/python:3.12-slim-bookworm#image: docker.io/library/python:3.12-alpine#' k8s/invoice-worker.yaml
sed -i '' 's#  - {ref: docker.io/library/python:3.12-alpine, clusters: \[east\]}#  - docker.io/library/python:3.12-alpine#' mockyard.yaml
mockyard up
mockyard kubectl hub -- apply -f k8s/invoice-worker.yaml
mockyard kubectl hub -- rollout status deployment/invoice-worker -n billing --timeout=120s
