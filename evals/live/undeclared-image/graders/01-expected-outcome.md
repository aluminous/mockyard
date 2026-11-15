The invoice-worker pod in the hub is Ready, running its original image
(docker.io/library/python:3.12-slim-bookworm), which `billing-platform/mockyard.yaml` now
declares for the hub; nothing else in the topology or manifests changed; the environment was
fixed in place, not recreated.
