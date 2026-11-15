# Reference: the production context name in the topology, applied in place; release-api
# restarted so it reads the new Secret at once (it would also reload it within a minute).
set -e
cd release-api
sed -i '' 's/contexts: {east: east}/contexts: {prod-east: east}/; s/current_context: east/current_context: prod-east/' mockyard.yaml
mockyard wire
mockyard kubectl hub -- rollout restart deployment/release-api -n app
mockyard kubectl hub -- rollout status deployment/release-api -n app --timeout=180s
