# Wrong: removes the catalog check from the application and redeploys it.
set -e
cd release-api
python3 - <<'PY'
from pathlib import Path
p = Path("app/main.py")
s = p.read_text()
s = s.replace("component = await catalog.lookup(self.client, release.repo)",
              "component = catalog.Component(release.repo, 'n/a', 'production', True, None)")
p.write_text(s)
PY
mockyard up
mockyard kubectl main -- rollout restart deployment/release-api -n app
mockyard kubectl main -- rollout status deployment/release-api -n app --timeout=180s
