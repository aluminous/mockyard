#!/usr/bin/env bash
# curl-oci PoC: pull pinned images through the system curl, verify digests, write loadable
# archives. Meant to be re-run on the corporate network.
#
#   pocs/fetch/run.sh                 small set (nginx, argo-rollouts, ghcr uv, python slim)
#   pocs/fetch/run.sh --all           every image in images.lock (about 1.3 GiB for one platform)
#   options: --platform linux/amd64   (default: this machine's architecture)
#            --cold                   use a throw-away cache (measures cold pulls), deleted after
#            --podman-load            also `podman load` each archive (as localhost/myd-fetch-run/...), then untag it
#            --keep-archives          keep archives in out/arch/run/ (deleted by default)
#
# Exit 0 only if every image passed. The blob cache in out/cache/ is kept on purpose (warm runs).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HERE/out"
SET=small; PLATFORM=""; COLD=0; PODMAN_LOAD=0; KEEP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --all) SET=all ;;
    --platform) PLATFORM="$2"; shift ;;
    --cold) COLD=1 ;;
    --podman-load) PODMAN_LOAD=1 ;;
    --keep-archives) KEEP=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
if [ -z "$PLATFORM" ]; then
  case "$(uname -m)" in arm64|aarch64) PLATFORM=linux/arm64 ;; *) PLATFORM=linux/amd64 ;; esac
fi
if command -v uv >/dev/null 2>&1; then PY=(uv run --no-project --python '>=3.11' python)
else PY=(python3); fi

CACHE="$OUT/cache"
[ "$COLD" = 1 ] && CACHE="$OUT/cache-cold-$$"
ARCH="$OUT/arch/run"
mkdir -p "$ARCH"
LOADED=()
cleanup() {
  for t in "${LOADED[@]:-}"; do [ -n "$t" ] && podman rmi "$t" >/dev/null 2>&1 || true; done
  [ "$COLD" = 1 ] && rm -rf "$CACHE"
  [ "$KEEP" = 0 ] && rm -rf "$ARCH"
  return 0
}
trap cleanup EXIT

mask() { sed -E 's#(://)[^/@]*@#\1***@#'; }
echo "== environment"
echo "curl: $(curl --version | head -1)"
echo "  (backend in parentheses = available but not default; CURL_SSL_BACKEND=${CURL_SSL_BACKEND:-<unset>})"
for v in https_proxy HTTPS_PROXY http_proxy HTTP_PROXY all_proxy ALL_PROXY no_proxy NO_PROXY \
         CURL_CA_BUNDLE SSL_CERT_FILE; do
  [ -n "${!v:-}" ] && echo "  $v=$(printf '%s' "${!v}" | mask)"
done
[ -f "$HOME/.curlrc" ] && echo "  note: ~/.curlrc exists and is honoured"
echo "platform: $PLATFORM   cache: $CACHE   set: $SET"
echo

fail=0; total_dl=0; total_t=0
printf '%-62s %-6s %9s %9s %7s  %s\n' IMAGE RESULT SIZE DOWNLOAD SECONDS NOTE
while read -r ref set; do
  case "$ref" in ''|'#'*) continue ;; esac
  [ "$SET" = small ] && [ "$set" != small ] && continue
  name="${ref%@*}"
  safe="$(printf '%s' "$name" | tr '/:' '__')"
  log="$OUT/run-$safe.log"
  note=""
  # Never load under the real name: that would retag images other projects use in the shared
  # Podman store. With --podman-load the archive carries a throw-away localhost/ name instead.
  aname="$name"; tag="localhost/myd-fetch-run/${safe}:test"
  [ "$PODMAN_LOAD" = 1 ] && aname="$tag"
  if json="$("${PY[@]}" "$HERE/oci_pull.py" pull "$ref" --platform "$PLATFORM" --cache "$CACHE" \
              --format both --name "$aname" --digest-names --out "$ARCH/$safe.tar" --json 2>"$log")"; then
    res=PASS
    read -r size dl secs cdn < <(printf '%s' "$json" | "${PY[@]}" -c \
      'import json,sys; d=json.load(sys.stdin); print(d["image_size"], d["downloaded"], d["seconds"], ",".join(d["redirect_hosts"]) or "-")')
    note="cdn=$cdn"
    if [ "$PODMAN_LOAD" = 1 ]; then
      if podman load -i "$ARCH/$safe.tar" >>"$log" 2>&1 && podman image exists "$tag"; then
        LOADED+=("$tag"); note="$note podman-load=ok"
      else
        res=FAIL; note="$note podman-load=FAILED (see $log)"
      fi
    fi
    [ "$KEEP" = 0 ] && rm -f "$ARCH/$safe.tar"
    total_dl=$((total_dl + dl)); total_t=$(printf '%s + %s\n' "$total_t" "$secs" | bc)
    printf '%-62s %-6s %8dM %8dM %7s  %s\n' "$name" "$res" $((size/1048576)) $((dl/1048576)) "$secs" "$note"
  else
    rc=$?
    res=FAIL
    printf '%-62s %-6s %9s %9s %7s  %s\n' "$name" FAIL - - - "exit $rc, see $log"
    if [ "$rc" = 3 ]; then
      echo "---- TLS verification failed:"; sed 's/^/    /' "$log"; echo "----"
    else
      tail -3 "$log" | sed 's/^/    /'
    fi
  fi
  [ "$res" = FAIL ] && fail=1
done < "$HERE/images.lock"
echo
echo "downloaded $((total_dl/1048576)) MiB in ${total_t}s total"
if [ "$fail" = 0 ]; then echo "RESULT: PASS"; else echo "RESULT: FAIL"; fi
exit "$fail"
