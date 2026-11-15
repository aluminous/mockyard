# Reference: rebuild the local image, then `mockyard reload` (pins the new build's digest).
set -e
cd quote-service
podman build -t localhost/${RUN_PREFIX}-quote-service:dev .
mockyard reload quote-service -n shop
