# Wrong: rebuild and restart. The tag is IfNotPresent and already on the node: the old build runs.
set -e
cd quote-service
podman build -t localhost/${RUN_PREFIX}-quote-service:dev .
mockyard kubectl main -- rollout restart deployment/quote-service -n shop
mockyard kubectl main -- rollout status deployment/quote-service -n shop --timeout=120s
