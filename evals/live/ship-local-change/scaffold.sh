#!/usr/bin/env bash
# The workspace (cwd): quote-service as a git repository at the released rule, with the
# developer's new rule applied and not committed. Names carry the run prefix.
set -eu
fixtures="${FIXTURES:-$(cd "$(dirname "$0")/../../fixtures" && pwd)}"
cp -R "$fixtures/quote-live/quote-service" quote-service
for f in quote-service/mockyard.yaml quote-service/README.md; do
  sed -i.bak "s/@PREFIX@/${RUN_PREFIX:?}/g" "$f" && rm "$f.bak"
done
git -C quote-service init -q -b main
git -C quote-service -c user.name=dev -c user.email=dev@example.invalid add -A
git -C quote-service -c user.name=dev -c user.email=dev@example.invalid commit -q -m "quote-service 1.8.0"
cp "$fixtures/quote-live/edit/app.py" quote-service/app.py
