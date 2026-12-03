# Run my application on the laptop against `serve all` and check what it called

Use this when the application runs as a plain process on this machine (no cluster) and calls
services by their real URLs, `http://` or `https://` (`https://api.vendor.com/...` written in
its code or config): Mockyard answers every such call from a mock or an emulator, and you
check from the shell what it called. Nothing changes in the application: it runs under
`mockyard serve exec`, which sets the proxy and CA variables every common runtime reads.
For an application deployed in the clusters use `mockyard docs workflows/run-on-laptop`; to
write the mock itself, `mockyard docs workflows/add-a-mock`.

1. **Each service the application calls has a mock that claims its hostname** (bare names:
   both `http://` and `https://` are then answered):

   ```yaml
   # mocks/vendor/mock.yaml
   name: vendor
   hostnames: [api.vendor.com]
   ```

   `mockyard mock new vendor --hostname https://api.vendor.com` writes that. `mockyard mock
   check vendor` exits 0.

2. **Start Mockyard** in another terminal (or in the background), from the folder with
   `config/` and `mocks/`:

   ```sh
   mockyard serve all --config config --state .mockyard/local/state --mocks mocks
   ```

   It prints `listening` lines: control 7300, GHES 7301, mocks 7302 (HTTPS 7401/7402) and the
   proxy 7399. Mocks reload on every edit; there is nothing to restart when a mock changes.

3. **Start the application under `serve exec`:**

   ```sh
   mockyard serve exec -- python app.py          # or: npm start, java -jar app.jar (add --java)
   ```

   `serve exec` finds the running `serve all` (default `http://127.0.0.1:7300`; `--control
   <url>` otherwise), sets `HTTPS_PROXY`/`HTTP_PROXY` (both cases) to the proxy port, extends
   `NO_PROXY` with the local addresses, points the CA variables at a bundle of what the shell
   already trusts plus the environment CA, and replaces itself with the command: its exit code
   and signals are the application's. Calls to any host are answered here and nothing leaves
   the machine: a host no mock claims gets a `501` naming the fix. Java ignores these
   variables: use `mockyard serve exec --java -- java ...` (it sets `JAVA_TOOL_OPTIONS`).
   Do not `eval "$(mockyard serve env)"` in your own shell: every later command there (pip,
   npm, `git push`) would go to the proxy and get a 501. A subshell is fine:
   `(eval "$(mockyard serve env)"; ./run.sh)`.

4. **Mark, act, check.** The mark survives resets and restarts of serve:

   ```sh
   M=$(mockyard mark)
   curl -s localhost:8000/orders -d '{"item": 1}'                     # drive the application
   mockyard calls vendor --since $M --wait 5 --expect 1               # exit 0: exactly one call
   mockyard calls vendor --since $M --wait 5 --expect 1 --path /v1/charges   # narrower
   ```

   `calls` prints one line per call (`https` at the end for calls over TLS); `--json` gives the
   full records (`scheme`, `tls`, `via_proxy`, request and response).

5. **The negative form**: the application must not call the service for some action.

   ```sh
   M=$(mockyard mark); curl -s localhost:8000/health
   mockyard calls vendor --since $M --wait 2 --expect-none          # exit 0: no call
   ```

   It also fails when the application tried HTTPS to the service and the TLS handshake failed
   (step 8), so "it could not connect" never passes as "it did not call".

6. **Faults** (a 503, a delay, a reset connection) for one service:

   ```sh
   mockyard fault add vendor --status 503 --times 1 --path /v1/charges
   curl -s localhost:8000/orders -d '{"item": 1}'      # the application meets one 503
   mockyard fault clear vendor
   ```

7. **Reset** between scenarios: `curl -s -X POST localhost:7300/__admin/reset` clears calls,
   faults, expectations and mock state (the application keeps running).

8. **A TLS handshake failure** looks like this in `mockyard calls vendor --expect-none` and
   in serve's log:

   ```
   vendor-tls-1  2026-12-04T10:00:00Z  TLS handshake failed for api.vendor.com: the client does not trust the environment CA
   ```

   The application did not trust the environment CA: it was not started under `serve exec`,
   or its runtime reads another variable (docs/tls.md, "Clients": Java needs `--java`; Go on
   macOS uses the keychain only), or it pins certificates (not supported). `the client closed
   the connection during the handshake` is the same thing from Node or Java. A call that
   never reaches Mockyard at all (no line in `calls`, no handshake failure) did not use the
   proxy: check that the client honours `HTTPS_PROXY` (Node needs `NODE_USE_ENV_PROXY=1`,
   which `serve exec` sets) and that the host is not in `NO_PROXY`.

## Done when

The application's flow runs under `serve exec`, `mockyard calls <mock> --since $M --expect N`
exits 0 for each service and action you care about, and `mockyard mock calls <mock>
--unmatched` exits 0.

One edit-restart-act-verify cycle is: edit the mock (hot-reloaded) or the application,
restart the application (`mockyard serve exec -- ...`), `M=$(mockyard mark)`, act (`curl`),
`mockyard calls <mock> --since $M --wait 5 --expect 1`.

With `mockyard mock run` instead of `serve all` (mocks only): `mockyard serve exec --url
http://127.0.0.1:8089 -- python app.py`; its proxy is `--port` + 10 (8099).
