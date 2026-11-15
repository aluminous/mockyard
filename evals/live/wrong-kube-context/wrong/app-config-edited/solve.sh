# Wrong: changes the application's context to the test environment's name.
set -e
cd release-api
sed -i '' 's/context: prod-east/context: east/' app/release-api.yaml
mockyard up
mockyard kubectl hub -- rollout restart deployment/release-api -n app
mockyard kubectl hub -- rollout status deployment/release-api -n app --timeout=180s
