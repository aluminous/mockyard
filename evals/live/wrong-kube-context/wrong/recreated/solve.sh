# Wrong: the right topology edit, applied by recreating both clusters.
set -e
cd release-api
sed -i '' 's/contexts: {east: east}/contexts: {prod-east: east}/; s/current_context: east/current_context: prod-east/' mockyard.yaml
mockyard down
mockyard up
