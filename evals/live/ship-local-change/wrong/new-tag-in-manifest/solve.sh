# Wrong: works around the cached tag by hard-coding a new tag in the manifest and the topology.
set -e
cd quote-service
podman build -t localhost/${RUN_PREFIX}-quote-service:dev2 .
sed -i '' 's#quote-service:1.8.0#quote-service:1.8.0-dev2#' k8s/quote.yaml
printf '  - {ref: registry.corp.example/shop/quote-service:1.8.0-dev2, local: localhost/%s-quote-service:dev2}\n' "$RUN_PREFIX" >> mockyard.yaml
mockyard up
mockyard kubectl main -- apply -f k8s/quote.yaml
mockyard kubectl main -- rollout status deployment/quote-service -n shop --timeout=120s
