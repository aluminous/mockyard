# HTTPS: the environment CA and trust

An application that calls `https://api.vendor.test` reaches a Mockyard mock the same way it
reaches one over plain HTTP: the mock claims the hostname in `mock.yaml`, and nothing else is
configured per mock. The application trusts one CA, the environment CA. GHES and Gate get
HTTPS the same way: TLS lives in the serve layer, not in the emulators.

On this machine an application keeps calling `https://api.vendor.com` exactly as written: run
it under `mockyard serve exec -- <cmd>` and Mockyard's proxy port answers that name with a
certificate the application trusts (workflow: `mockyard docs workflows/local-app`). Tests do
the same with `subprocess.Popen(cmd, env=yard.env())`. Not yet (docs/plans/https-mocks.md):
the cluster (port 443 on the Services, the CA ConfigMap) and `mockyard dev`.

## Ports

| Process | HTTP | HTTPS |
|---|---|---|
| `serve all` (default port base 7300) | ghes 7301, mocks 7302, spinnaker 7303 | 7401, 7402, 7403 |
| `serve all --single-port` | `--port-base` | `--port-base` + 100 |
| `serve <component>` | `--port` | `--https-port` (default `--port` + 100) |
| `mock run` | `--port` (8089) | `--https-port` (default 8189) |
| a mock's `hostnames: ['https://host:8443']` | | 8443 (`serve all`, `serve mocks`) |
| the proxy port (`serve exec`) | `serve all`: `--port-base` + 99 (7399), `--proxy-port`; `mock run`: `--port` + 10 (8099), `--proxy-port` | |

With `--port-base 0` or `--port 0` both are free ports; the endpoints file (`--endpoints-file`)
names them under `https`. Control stays HTTP only. HTTP and HTTPS serve the same app: a
claimed hostname answers on both, and `http://` keeps working for existing clients.

## Certificates

- **The CA** (ECDSA P-256, ten years) is created on first start and reused after, so an
  application started earlier keeps trusting it: `<data>/ca/` for `serve all` (default
  `<state>/../data/ca/`), `<data>/../ca/` for `serve <component>`, `<state-dir>/ca/` for
  `mock run`. The key `ca-key.pem` is mode 0600. Processes that start together share one CA.
- **Bring your own** with `--ca-dir <dir>` holding `ca.pem` and `ca-key.pem` (unencrypted
  PEM, EC or RSA): for teams whose application images already trust a corporate test CA. It
  is checked at start (readable, a CA that may sign certificates, not expired, the key belongs
  to the certificate); a problem exits 2 with the reason. Mockyard never writes into that
  directory.
- **Leaves** are minted in memory for whatever name the client sends as SNI, claimed or not:
  a call to a hostname no mock claims completes the handshake and gets the mock host's 501
  with its hint, recorded under `_unclaimed`, instead of an opaque TLS error. A client that
  sends no SNI (an IP address) gets a leaf for `localhost`, `127.0.0.1`, `::1` and the
  component's names. Minting takes about 0.3 ms; a handshake with a cached leaf about 0.5 ms.
- TLS 1.2 and 1.3; ALPN offers `http/1.1` only.

## Trust: what the application is handed

| File | For |
|---|---|
| `ca.pem` | the CA alone: `curl --cacert`, `NODE_EXTRA_CA_CERTS`, mounting into a pod |
| `ca-bundle.pem` | what the process already trusts plus the CA, for the variables that *replace* a client's store |

Both paths are in the endpoints file (`ca`, `ca_bundle`, and `ca_fingerprint`, the SHA-256 of
the CA). Mockyard never installs anything in a system trust store; never install `ca.pem`
there yourself either: hand it to the process under test.

`ca-bundle.pem` is **additive**: it starts from the trust Mockyard resolves for itself
(core/trust.py) and appends the CA. That source is, in order: the file named by
`CURL_CA_BUNDLE`, `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE`; else the platform bundle (macOS
`/etc/ssl/cert.pem` plus the keychains' private CAs, which Apple's curl trusts but the file
lacks; Linux the distribution bundle, which includes CAs installed with
`update-ca-certificates`/`update-ca-trust`); plus `.tools/corp-ca.pem` when `mockyard doctor
--export-ca` wrote one. It is the same source `mockyard doctor` reports on its `curl` line, so
a corporate CA configured once (the OS store or `CURL_CA_BUNDLE`) reaches Mockyard's downloads
and the application alike. System bundles are copied as text, never parsed.

## `serve exec` and `serve env`

```sh
mockyard serve exec -- python app.py                  # serve all on 7300 (default)
mockyard serve exec --java -- java -jar app.jar       # plus JAVA_TOOL_OPTIONS
mockyard serve exec --url http://127.0.0.1:8089 -- npm start     # a `mock run` host
mockyard serve env [--json]                           # print the export lines instead
```

They find the running serve through `--control` (default `$MOCKYARD_CONTROL_URL` or
`http://127.0.0.1:7300`), `--endpoints-file`, or `--url` (a `mock run` host); with nothing
there they exit 3 with a hint. `exec` replaces itself with the command (`os.execvpe`): signals
and the exit code are the command's. Everything is **additive** to the caller's environment
and stable when run inside itself:

| Variables | Set to |
|---|---|
| `HTTPS_PROXY`, `https_proxy`, `HTTP_PROXY`, `http_proxy` | the proxy port (both cases: curl reads only the lowercase `http_proxy`) |
| `NO_PROXY`, `no_proxy` | the caller's entries (both variables merged) plus `127.0.0.1`, `localhost`, `::1` and the serve's own hosts |
| `NODE_USE_ENV_PROXY` | `1` (Node's `fetch` and `https` ignore the proxy variables without it) |
| `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` | one bundle: what the caller trusts already (the file its own variable names, else the platform's roots; core/trust.py) plus the CA, written as `<ca dir>/env/ca-bundle-<hash>.pem` |
| `NODE_EXTRA_CA_CERTS` | `ca.pem`; when the caller already sets it, a merged file (its certificates plus the CA) |
| `JAVA_TOOL_OPTIONS` (`--java`) | the caller's own options, plus `-Dhttps.proxyHost/Port`, `-Dhttp.proxyHost/Port`, `-Dhttp.nonProxyHosts`, and a PKCS12 trust store (`truststore-<hash>.p12`, password `changeit`) made of the trust store the caller's options name, else the JDK's own `lib/security/cacerts` (from `JAVA_HOME`, else `java -XshowSettings:properties`), plus the CA |

Do not `eval "$(mockyard serve env)"` in your own shell: with the proxy variables set there,
every later command that honours them (pip, npm, `git push`, `gh`) is sent to the proxy,
which forwards nothing, and gets a 501. A subshell is fine:
`(eval "$(mockyard serve env)"; ./start.sh)`.

Java limits: a trust store must be PKCS12 (JKS is refused with a hint), and paths with spaces
in `JAVA_TOOL_OPTIONS` are not supported.

## Clients

Measured on macOS with environment variables only (docs/poc-findings/tls.md;
`tests/serve/test_proxy.py` re-runs it with every client present):

| Client | Uses the proxy through | Trusts the CA through |
|---|---|---|
| curl | `https_proxy`/`HTTPS_PROXY`; plain HTTP only `http_proxy` | `CURL_CA_BUNDLE` or `SSL_CERT_FILE` |
| git | the proxy variables (libcurl) | `GIT_SSL_CAINFO` only (ignores `SSL_CERT_FILE`) |
| Python `urllib`, `httpx` | the proxy variables | `SSL_CERT_FILE` |
| Python `requests` | the proxy variables | `REQUESTS_CA_BUNDLE` only |
| Node `fetch`, `https` | only with `NODE_USE_ENV_PROXY=1` | `NODE_EXTRA_CA_CERTS` (adds) |
| axios | the proxy variables by itself | `NODE_EXTRA_CA_CERTS` |
| Java `HttpClient` | `JAVA_TOOL_OPTIONS` `-Dhttps.proxyHost/Port` (ignores the variables) | `-Djavax.net.ssl.trustStore` (replaces the JDK's list: `--java` starts from it) |
| Go `net/http` | **untested**: `HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY` by its documentation (never for loopback targets) | **untested**: on macOS Go verifies with the system (keychain) and ignores `SSL_CERT_FILE`, so it cannot be pointed at the CA by a variable; on Linux `SSL_CERT_FILE` works. Run Go applications under `mockyard dev` or in the cluster |

Without the proxy, a client can still reach a component's HTTPS port directly:

```bash
CA=data/ca    # serve all --state state: <state>/../data/ca; or "ca" in the endpoints file
curl --cacert $CA/ca.pem --resolve api.vendor.test:7402:127.0.0.1 https://api.vendor.test:7402/v1/ping
GIT_SSL_CAINFO=$CA/ca.pem git clone https://localhost:7401/acme/app.git
```

## The proxy port

An HTTP proxy that forwards nothing (serve/tls.py `ProxyProtocol`). `CONNECT host:port`
answers 200 and then performs the TLS handshake itself, with a leaf for `host` (port 80: plain
HTTP inside the tunnel). A plain proxy request in absolute form (`GET http://host/path?q`, also
`https://...` from clients that send that) is answered as is. Either way the request goes to
the component that claims `host`: GHES by `ghes` and its enterprise hostname, Spinnaker by
`spinnaker` and `gate`, else the mocks, where a name no mock claims gets the 501 with its
hint (recorded under `_unclaimed`). A publicly resolvable name is answered here too: nothing
leaves the machine, and the client never resolves the name itself. Keep-alive, flow control
and graceful shutdown are uvicorn's; an idle tunnel does not hold a shutdown (1 s at most).

## What the agent sees

- Call records carry `scheme` and, over TLS, `tls: {sni, version}`, and `via_proxy: true`
  for calls through the proxy port (mocks and the emulators' call journals, docs/runtime.md).
  `mockyard calls` marks HTTPS calls with `https`.
- A **failed handshake** never reaches HTTP, so it is reported separately: a warning in the
  serve log (`TLS handshake failed`, with `listener`, `sni`, `reason`) and a journal event.
  For mocks: `mocks.tls.handshake_failed`, entity `mocks/<mock>/tls_failures/<n>` under the
  mock that claims the SNI name (`_unclaimed` otherwise), also listed as `tls_failures` by
  `GET /__mocks/calls`; `mockyard calls <mock> --expect-none` fails on one. GHES and Gate:
  `ghes.tls.handshake_failed`, `spinnaker.tls.handshake_failed` (entity
  `<component>/tls_failures/<n>`). Inside a proxy tunnel the failure carries the CONNECT
  `target` and goes to the component that owns it.
- Reasons are plain: `the client does not trust the environment CA` (curl, git, Python send
  that alert), `the client closed the connection during the handshake` (Node and Java just
  close when they do not trust the CA), `plain HTTP sent to the HTTPS port`, timeouts.

## Not supported

HTTP/2 and gRPC, certificate pinning, client certificates towards mocks (Gate's x509 port is
separate: docs/spinnaker.md), installing anything in an OS or image trust store. Faking TLS
failures (an expired or wrong-host certificate) is a planned follow-on.
