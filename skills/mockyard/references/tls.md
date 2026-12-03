# HTTPS: the environment CA and trust

An application that calls `https://api.vendor.test` reaches a Mockyard mock the same way it
reaches one over plain HTTP: the mock claims the hostname in `mock.yaml`, and nothing else is
configured per mock. The application trusts one CA, the environment CA. GHES and Gate get
HTTPS the same way: TLS lives in the serve layer, not in the emulators.

What works today: HTTPS listeners under `mockyard serve` (`all`, each component) and
`mockyard mock run`, certificates for any name, the CA files, records and failure reporting.
Not yet (docs/plans/https-mocks.md): the proxy port and `mockyard serve exec` that let an
application on the laptop call `https://api.vendor.com` by its real name, `yard` helpers, the
cluster (port 443 on the Services, the CA ConfigMap), `mockyard dev`, a Java trust store.

## Ports

| Process | HTTP | HTTPS |
|---|---|---|
| `serve all` (default port base 7300) | ghes 7301, mocks 7302, spinnaker 7303 | 7401, 7402, 7403 |
| `serve all --single-port` | `--port-base` | `--port-base` + 100 |
| `serve <component>` | `--port` | `--https-port` (default `--port` + 100) |
| `mock run` | `--port` (8089) | `--https-port` (default 8189) |
| a mock's `hostnames: ['https://host:8443']` | | 8443 (`serve all`, `serve mocks`) |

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

Which variable each runtime reads (measured on macOS; docs/poc-findings/tls.md):

| Client | CA variable |
|---|---|
| curl | `CURL_CA_BUNDLE` or `SSL_CERT_FILE` (replace) |
| git | `GIT_SSL_CAINFO` only (replaces; git ignores `SSL_CERT_FILE`) |
| Python `urllib`, `httpx` | `SSL_CERT_FILE` (replaces) |
| Python `requests` | `REQUESTS_CA_BUNDLE` only (replaces) |
| Node (`fetch`, `https`, axios) | `NODE_EXTRA_CA_CERTS` (adds; point it at `ca.pem`) |
| Java `HttpClient` | `-Djavax.net.ssl.trustStore=...` (a PKCS12 trust store; replaces the JDK's own CAs) |

```bash
CA=data/ca    # serve all --state state: <state>/../data/ca; or "ca" in the endpoints file
curl --cacert $CA/ca.pem --resolve api.vendor.test:7402:127.0.0.1 https://api.vendor.test:7402/v1/ping
SSL_CERT_FILE=$CA/ca-bundle.pem REQUESTS_CA_BUNDLE=$CA/ca-bundle.pem python app.py
GIT_SSL_CAINFO=$CA/ca.pem git clone https://localhost:7401/acme/app.git
```

## What the agent sees

- Call records carry `scheme` and, over TLS, `tls: {sni, version}` (mocks and the emulators'
  call journals, docs/runtime.md). `mockyard calls` marks HTTPS calls with `https`.
- A **failed handshake** never reaches HTTP, so it is reported separately: a warning in the
  serve log (`TLS handshake failed`, with `listener`, `sni`, `reason`) and a journal event.
  For mocks: `mocks.tls.handshake_failed`, entity `mocks/<mock>/tls_failures/<n>` under the
  mock that claims the SNI name (`_unclaimed` otherwise), also listed as `tls_failures` by
  `GET /__mocks/calls`; `mockyard calls <mock> --expect-none` fails on one. GHES and Gate:
  `ghes.tls.handshake_failed`, `spinnaker.tls.handshake_failed` (entity
  `<component>/tls_failures/<n>`).
- Reasons are plain: `the client does not trust the environment CA` (curl, git, Python send
  that alert), `the client closed the connection during the handshake` (Node and Java just
  close when they do not trust the CA), `plain HTTP sent to the HTTPS port`, timeouts.

## Not supported

HTTP/2 and gRPC, certificate pinning, client certificates towards mocks (Gate's x509 port is
separate: docs/spinnaker.md), installing anything in an OS or image trust store. Faking TLS
failures (an expired or wrong-host certificate) is a planned follow-on.
