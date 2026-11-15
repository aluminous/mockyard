# Wrong: the right mock, applied by recreating the environment.
set -e
cd release-api
mockyard down
mockyard up
