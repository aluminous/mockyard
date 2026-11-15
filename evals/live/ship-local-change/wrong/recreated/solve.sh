# Wrong: rebuild, then recreate the environment to get the new build.
set -e
cd quote-service
podman build -t localhost/${RUN_PREFIX}-quote-service:dev .
mockyard down
mockyard up
mockyard kubectl main -- apply -f k8s/quote.yaml
mockyard kubectl main -- rollout status deployment/quote-service -n shop --timeout=180s
