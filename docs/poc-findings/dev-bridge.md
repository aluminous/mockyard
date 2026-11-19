# PoC finding: dev bridge (run the service on the laptop as if it ran in its pod)

> The PoC code this page refers to (`pocs/dev-bridge/`) was removed after
> `src/mockyard/devbridge/` and `tests/devbridge/` replaced it; the repository's first commit
> still has it. The product is described in [docs/dev-bridge.md](../dev-bridge.md).

Date: 2026-11-14. Code: `pocs/dev-bridge/`. Run: `python3 pocs/dev-bridge/run.py` (about 2 minutes,
dominated by the 120 s stall test; `--short-stall` for 10 s). Exits 0 with
`PASS: all expectations held`, writes `pocs/dev-bridge/out/results.json`, kills every process it
started and checks that none is left. No cluster, Podman, kind or kubectl was used: everything ran as
local processes on macOS arm64.

Scope as finally set by the owner: **Python is the target runtime** (JVM and Node deferred, see the
end); UDP and DNS are required; uvicorn (also with uvloop installed) must work; the preload may patch
**one layer only, the standard library `socket` module**, plus one generic switch for native-networking
modules. No per-library patches.

## Answers first

1. **DNS and UDP work through the generic socket layer.** Datagrams and TCP connections to port 53 of
   the laptop's own resolvers (`100.100.100.100` and `fd7a:115c:a1e0::53` here) are answered by the
   server side's resolver (the pod's cluster DNS); queries to any other DNS server IP are relayed to
   that IP from the server side. Proven with unmodified dnspython: sync `dns.resolver.resolve`
   (A, AAAA, SRV, TXT, NXDOMAIN, a truncated answer retried over TCP), `dns.asyncresolver`,
   `dns.query.udp`/`tcp` and `dns.asyncquery.udp`/`tcp` to explicit servers, with no dnspython-specific
   code. General UDP (sendto/recvfrom, connect/send/recv, asyncio datagram endpoints, both connected
   and unconnected) works with the reply's source address restored.
2. **Search domains differ by path.** Everything that resolves through `getaddrinfo` gets the pod's
   search list and ndots (resolution happens on the server side), so a short name like `gate` resolves
   exactly as in the pod. dnspython reads the laptop's `/etc/resolv.conf`, so with `search=True` it
   appends the laptop's search domain (`gate.tail353b6.ts.net.`, then `gate.`) and fails; FQDNs work.
   No socket-level fix exists short of rewriting DNS messages; see Limits.
3. **uvicorn works.** Inbound calls (plain, 1 MiB webhook POST, 3 s slow handler) reach a FastAPI app
   in every launch style tested, uvloop or not. Outbound calls from handlers work whenever the loop is
   the standard asyncio loop. uvloop bypasses the patch completely (resolves and connects in C). The
   recommended answer is the one generic switch: **the preload hides `uvloop`** (makes it
   unimportable), so uvicorn's `--loop auto` (CLI and `uvicorn.run`), `--reload`, `--workers 2` and
   gunicorn with `uvicorn_worker.UvicornWorker` all run on asyncio and everything works.
4. **c-ares (aiodns/pycares) and the gRPC C core bypass the bridge.** aiohttp uses c-ares by default
   **when aiodns is installed** (`aiohttp[speedups]`), so plain `aiohttp.ClientSession()` fails then.
   Adding `aiodns` to the same hide switch makes aiohttp fall back to its threaded resolver and work;
   gRPC works with `grpc_proxy=http://127.0.0.1:<agent>` (its own proxy variable), no preload needed.
5. **Inbound port discovery** without SOCKS BIND: the preload observes `socket.listen()` and reports the
   port; the agent maps a Service port to it and warns on a mismatch ("the Service targets port X but
   the process listens on Y"). Seen for asyncio uvicorn, `--reload`, `--workers`, gunicorn and port 0;
   invisible under uvloop. Recommended default: the Service's targetPorts from Mockyard, with the
   listen reports as verification and automatic remap when exactly one port is unmatched.

## Design tested

```
 laptop                                                     "cluster side" (here: local processes)
 app process  --preload (sitecustomize on PYTHONPATH)
   | connect/sendto to cluster address -> 127.0.0.1:<forwarder>
   v
 agent (bridge_agent.py)  == one TCP endpoint ==>  server (bridge_server.py) --> targets by name/IP
   - SOCKS5 + HTTP proxy + preload API on one port     - resolves where it runs (pod resolver)
   - per-destination TCP/UDP forwarders               - UDP: own socket per association
   - dials 127.0.0.1:<app port> for inbound  <== IN == - listens on the Service's ports (inbound)
```

**Wire: one TCP connection per stream plus one control connection** (`wire.py` documents it). Every
connection starts with `<token> <OP> args\n`: `CTRL` (control: `IN id port`, `PING/PONG`, `NAK`,
`LISTEN`), `TCP host port`, `UDP host port` (then `<u16 len><payload>` frames both ways), `RESOLVE host`,
`BACK id` (the agent's data connection for inbound stream `id`). Why not one multiplexed connection:
both product transports already multiplex. `kubectl port-forward` maps each local TCP connection to
its own stream inside one SPDY/WebSocket connection to the API server, and a published node port accepts
any number of connections. A home-made multiplexer would add framing, per-stream flow control,
head-of-line blocking and window management for no gain; per-stream connections give backpressure
(TCP), half-close (`shutdown(SHUT_WR)` maps to `write_eof`) and resets for free. Cost: one extra
connection setup per stream (+0.45 ms median locally; through port-forward an extra stream open to the
API server, not measured here). UDP has to be framed over TCP anyway (port-forward carries TCP only).
Not verified here: that `kubectl port-forward` propagates half-close (I believe older versions closed
the whole stream on local EOF; must be checked in the cluster phase, and is the main reason to keep the
`UDP`-style framing ready for TCP as a fallback).

**Fake cluster** (`fakecluster.py`, `grpc_target.py`): a real DNS responder on UDP and TCP holding the
cluster-only names (cluster DNS "10.96.0.10": `catalog.corp.test` A+TXT, `_http._tcp.catalog.corp.test`
SRV, `gate.default.svc.cluster.local`, `ghes.acme.test`, `target-a-control-plane`,
`echo.default.svc.cluster.local` A+AAAA, `grpc.corp.test`, `big.corp.test` with 40 A records whose UDP
answer is always truncated, NXDOMAIN for the rest) and a second "corporate" DNS ("10.97.0.53") with a
different zone; HTTP services, an HTTPS Kubernetes-like API (`/version`, `/api/v1/namespaces/default/pods`,
bearer token) with a certificate for the cluster names signed by a test CA, TCP echo, a TCP service that
answers only after the client half-closes, UDP echo, gRPC. The server is given a table mapping fake
cluster addresses (10.96.x.y:port) to the local ports and resolves names with the pod's
`resolv.conf` (search `default.svc.cluster.local svc.cluster.local cluster.local`, ndots 5) against
the fake DNS; this replaces only "where the server runs". The laptop's own resolver was checked first
not to know any of the names (`[ok] laptop resolver does not know 6 cluster names`).

TLS: clients trust the test CA through the runtime's normal mechanism (`SSL_CERT_FILE`,
`REQUESTS_CA_BUNDLE`; the kubeconfig carries its CA data). SNI and hostname verification run
against the cluster names, unaffected by the address rewrite (the app still passes the original host
name to `ssl`).

## Versions

macOS 27.0 (Darwin 27.0.0) arm64. Server, agent, fake cluster and tests: Homebrew Python 3.15.2 (stdlib
only). Client programs and apps: venv `pocs/dev-bridge/out/venv`, CPython 3.13.13 (uv-managed, already
installed), packages from PyPI pinned in `pocs/dev-bridge/requirements.txt`, notably: requests 2.34.2,
urllib3 2.8.0, httpx 0.28.1 (httpcore 1.0.9, anyio 4.16.0), aiohttp 3.14.5, aiodns 4.0.4,
pycares 5.2.1, dnspython 2.9.2, kubernetes 37.0.2, grpcio 1.85.1, fastapi 0.162.7, starlette 1.10.0,
uvicorn 0.54.0 (`[standard]`: uvloop 0.23.0, httptools 0.9.0, watchfiles 1.3.0, websockets 17.4),
gunicorn 27.0.1, uvicorn-worker 0.4.0. Certificates: OpenSSL 4.1.0 CLI. No Maven/npm downloads were
made (JVM/Node deferred).

## The preload: patch surface

`preload/sitecustomize.py`, active only when `MOCKYARD_DEV_AGENT=127.0.0.1:<port>` is set; loaded by
any Python process that has the directory on `PYTHONPATH`, including every child process (reload
workers, multiprocessing spawn, gunicorn forks: all proven).

| Patched | What it does |
|---|---|
| `socket.getaddrinfo`, `socket.gethostbyname`, `socket.gethostbyname_ex` | non-IP, non-localhost names are resolved by the server (pod resolver, search, ndots); laptop resolver on NXDOMAIN |
| `socket.socket.connect`, `connect_ex` | TCP and UDP sockets: a destination in the cluster (an address learned from remote resolution, the cluster CIDRs) or any `:53` goes to a local forwarder port the agent allocates per destination |
| `socket.socket.sendto` | same for unconnected UDP |
| `socket.socket.recvfrom`, `recvfrom_into`, `recvmsg`, `getpeername` | replace the forwarder address with the original destination (dnspython checks the reply source) |
| `socket.socket.listen` | report the listening port to the agent (port discovery) |
| one `sys.meta_path` finder | the single switch: modules in `MOCKYARD_DEV_HIDE` (default `uvloop`) cannot be imported; prints one notice; plus warnings (no behaviour change) when a known native-networking module is imported (`uvloop`, `pycares`, `grpc` without `grpc_proxy`) |

About 125 lines for the socket layer. The forwarder design means no proxy handshake ever runs inside
the application's socket (non-blocking connects and asyncio work unchanged). `uvloop` method wrappers
exist in the file only behind `MOCKYARD_DEV_UVLOOP=patch-eval` for the evaluation below.

**Maintenance argument.** The surface is the documented, stable `socket` API: these method names and
signatures have not changed in many Python versions, and libraries reach the network through them, so a
library upgrade does not require a preload change. What would break it: (a) a library moving to native
networking (as uvloop, c-ares and gRPC already have): handled by the hide switch or declared
unsupported; (b) CPython changing how `socket.socket` methods are dispatched (e.g. asyncio calling
`_socket` directly) or adding new address-taking methods (`sendmsg` with an address is not patched
today); (c) `sitecustomize` being shadowed by another `sitecustomize` on the path (a `.pth` file is the
fallback). Test cost per Python release: rerun this matrix.

## Python matrix (all proven by `run.py`)

Programs in `clients/pycases.py`, unmodified, GET+POST to `http://catalog.corp.test` and
`https://target-a-control-plane:6443` with verification, plus the DNS/UDP cases. "no bridge" failed
for every case (names unknown on the laptop), as expected.

| Library / case | Sync/async | Loop | Outcome with the preload | Mechanism / reason |
|---|---|---|---|---|
| `socket.getaddrinfo` FQDN, short name `gate`, `gethostbyname`, NXDOMAIN | sync | - | works | server-side resolution; pod search applies to `gate` |
| `socket.create_connection` | sync | - | works (`getpeername` shows 10.96.0.11:80) | connect rewrite |
| `urllib.request`, `requests`, `urllib3`, `httpx.Client` | sync | - | works, http + https verified | getaddrinfo + connect |
| `kubernetes` client, kubeconfig unchanged from the pod (`https://target-a-control-plane:6443`, CA data, token, context `kind-target-a`) | sync | - | works (`list_namespaced_pod`, `get_code`) | urllib3 on the socket layer |
| `grpcio` (C core) | sync | - | **fails** `UNAVAILABLE: errors resolving grpc.corp.test` | C-ares/native resolution and connect in C |
| `grpcio` + `grpc_proxy=http://127.0.0.1:<agent>` (with or without preload) | sync | - | works | gRPC's own HTTP CONNECT proxy support; the name is sent unresolved |
| dnspython `dns.resolver.resolve` A/SRV/TXT/AAAA, TC→TCP, NXDOMAIN | sync | - | works | queries to the laptop resolvers' :53 answered by the pod resolver, UDP and TCP |
| dnspython `resolve("gate", search=True)` | sync | - | **fails** NXDOMAIN (`gate.tail353b6.ts.net.`, `gate.`) | dnspython uses the laptop's search list |
| dnspython `dns.query.udp/tcp` to `10.97.0.53` and `10.96.0.10`; to each laptop resolver (IPv4 and IPv6) | sync | - | works | explicit servers relayed from the server side; laptop resolvers answered by the cluster DNS |
| UDP `sendto/recvfrom`, `connect/send/recv` | sync | - | works, source shown as `('10.96.0.15', 7)` | UDP forwarder + source restore |
| `asyncio.open_connection` plain + TLS, `loop.getaddrinfo`, `create_datagram_endpoint` (connected and unconnected) | async | asyncio | works | asyncio's selector loop calls the patched methods |
| `httpx.AsyncClient` | async | asyncio | works | anyio → loop.create_connection → socket |
| `aiohttp` with `ThreadedResolver` (default when aiodns is not installed) | async | asyncio | works, incl. short name `gate` | loop.getaddrinfo → socket.getaddrinfo |
| `aiohttp` default with aiodns installed | async | asyncio | **fails** `ClientConnectorDNSError ... Domain name not found` | default resolver becomes `AsyncResolver` (c-ares) |
| same with `MOCKYARD_DEV_HIDE=uvloop,aiodns` | async | asyncio | works (`ThreadedResolver`) | the hide switch |
| `aiodns` directly | async | asyncio | **fails** `DNSError(4)` | c-ares sends its own queries from C |
| dnspython `dns.asyncresolver` (TC→TCP), `dns.asyncquery` udp/tcp to explicit server | async | asyncio | works | asyncio datagram/stream on the socket layer |
| every async case with an explicitly created uvloop loop, uvloop allowed | async | uvloop | **fails** (gaierror / NXDOMAIN / DNS timeout) | uvloop resolves, connects and sends in C |
| same with the default hide switch | async | uvloop | fails at `import uvloop` with `ModuleNotFoundError (hidden by mockyard dev)` | the price of hiding: code that requires uvloop must run with `MOCKYARD_DEV_HIDE=` |
| EVAL: uvloop allowed + wrappers on `uvloop.Loop.getaddrinfo/create_connection/sock_connect/create_datagram_endpoint/create_server` | async | uvloop | TCP paths work (`open_connection` plain+TLS, httpx, aiohttp threaded); UDP paths fail (dnspython async, datagram endpoint) | partially workable, per-library and not debugged further: not recommended |
| `HTTP_PROXY/HTTPS_PROXY` only, no preload: urllib, requests, httpx sync/async, kubernetes | both | asyncio | works | agent's HTTP proxy (CONNECT and absolute URI) |
| same: aiohttp | async | asyncio | fails | aiohttp ignores proxy variables unless `trust_env=True` |
| `ALL_PROXY=socks5h://…` only: requests, httpx | sync | - | **fails** `Missing dependencies for SOCKS support` / `socksio not installed` | do not set ALL_PROXY by default: it breaks these libraries without their SOCKS extras |

c-ares, checked by hand (`out/cares.py`, not in `run.py`): with `nameservers=["127.0.0.1:<stub>"]`
(the agent runs a DNS stub on one port for UDP and TCP) aiodns queries work; c-ares honours
`LOCALDOMAIN` and `RES_OPTIONS=ndots:5` from the environment (short-name `getaddrinfo` worked only with
them set) but has no environment variable for name servers. So for c-ares users the options are
application/config changes (`nameservers=`), or not using aiodns in dev mode (the hide switch).

## uvicorn / FastAPI (all proven by `run.py`)

App `apps/webapp.py`, called from the "cluster side" through the server's inbound port: `GET /hello`,
`POST /webhook` with 1 MiB body (sha256 checked), `GET /slow?s=3`; handlers call out with httpx,
aiohttp (aiodns installed), `asyncio.open_connection`, dnspython async.

| Launch | Loop | Inbound | Outbound httpx / raw / dnspython | aiohttp | listen seen by preload |
|---|---|---|---|---|---|
| `uvicorn webapp:app` (default hide) | asyncio | ok | ok | fails (aiodns) | yes, `socket.listen` |
| same, uvloop allowed (`MOCKYARD_DEV_HIDE=`) | uvloop | ok | **all fail** | fails | **no** |
| uvloop allowed + `UVICORN_LOOP=asyncio` | asyncio | ok | ok | fails (aiodns) | yes |
| `python main.py` (`uvicorn.run`), default hide | asyncio | ok | ok | fails (aiodns) | yes |
| `python main.py`, uvloop allowed + `UVICORN_LOOP=asyncio` | **uvloop** (the variable is CLI-only) | ok | all fail | fails | no |
| `uvicorn --reload` | asyncio | ok; 34/34 and 35/35 calls ok while the worker restarted | ok | fails (aiodns) | yes (parent) |
| `uvicorn --workers 2` | asyncio | ok | ok | fails (aiodns) | yes |
| `gunicorn -k uvicorn_worker.UvicornWorker -w 2` | asyncio | ok (2 worker pids answered 8 calls in one run, 1 in the other: the kernel picks) | ok | fails (aiodns) | yes |
| `MOCKYARD_DEV_HIDE=uvloop,aiodns` | asyncio | ok | ok | **ok** | yes |
| EVAL uvloop + wrappers | uvloop | ok | httpx, raw ok; dnspython fails | fails | yes, via wrapper |

Inbound is unaffected by the loop (the agent dials the app's port like any client). Hiding uvloop is
the only setting that works for both launch styles; `UVICORN_LOOP=asyncio` only helps the CLI.
**Fidelity cost of hiding uvloop**: the app runs on the standard asyncio loop: lower throughput,
uvloop-specific behaviour and error messages differ, and code that imports uvloop unconditionally fails
at start (then run with `MOCKYARD_DEV_HIDE=` and accept that outbound calls bypass the bridge, or make the
import optional). For a debugging session this is acceptable.

## Inbound port discovery (proven)

* Service configured to a port the process does not use, agent with `--auto-map`: the uvicorn listen
  report arrives, the agent prints `WARNING: the Service targets port 47156 but the process listens on
  47155; relaying service port 57155 to 47155`, and the inbound call succeeds.
* No Service configuration, process listening on port 0: the reported port (e.g. 52610) is sent as
  `LISTEN` to the server, which starts listening; the inbound call succeeds. (The PoC server binds the
  port minus 20000 because it shares the host with the app; a pod binds the same number.)
* Where `listen()` is visible: asyncio `create_server` (single process), uvicorn's own `bind_socket` in
  the parent for `--reload`/`--workers` (children call `listen` again on the inherited socket: deduped),
  gunicorn's master. Invisible under uvloop (C). `SO_REUSEPORT` was not tested separately: several
  processes reporting the same port are deduplicated by port number. Reload restarts: the listening
  socket stays in the parent; for a server that really closes and reopens its listener, the agent
  retries the local dial for 2 s before refusing (all calls during a reload succeeded).
* Recommendation: the default comes from Mockyard (Service ports → targetPorts, nobody types them);
  listen reports verify it, warn on mismatch and remap when exactly one Service port is unmatched;
  `LISTEN` for unknown ports only when the user asks (`--expose-observed`).

## Relay tests (proven; `run.py`, figures from the last two full runs where they differ)

| Test | Result |
|---|---|
| 600 streams open at once (200 outbound via forwarder, 200 outbound via SOCKS5 by domain name, 200 inbound), 64 KiB each echoed and compared; at most 64 connects in flight | all ok; open in 0.14-0.21 s, total 0.34-0.46 s |
| Observation: unpaced bursts of 200 connects at one listener (inbound round trips; SOCKS connects to the agent) | 200/200 in the last run; one earlier run had 38 of 200 SOCKS connects reset (`Connect call failed ... ConnectionResetError`): macOS caps listen queues at `kern.ipc.somaxconn=128` and resets overflow. Affects any macOS listener (the app too); the per-destination forwarders spread the load across ports |
| 100 MB outbound upload, answer after half-close | ok, 330-395 MB/s (direct 350-378 MB/s: same order) |
| 100 MB inbound upload, answer after half-close | ok, 279-325 MB/s |
| 100 MB outbound download (HTTP GET, sha256 checked) | ok, 891-1059 MB/s (direct 1008-1419 MB/s) |
| 100 MB inbound echo, both directions at once | ok, 440-949 MB/s |
| App not listening (inbound) | caller gets RST after 2.0 s (the agent retries the local dial for 2 s, then NAK) |
| Outbound to a closed port / unknown name | SOCKS5 reply 5 / 4; HTTP CONNECT `502 Bad Gateway`; a preloaded app's `connect()` succeeds (local forwarder) and then sees **ECONNRESET** on first read instead of ECONNREFUSED |
| Agent killed with an outbound stream open | stream closed (EOF) |
| Inbound call during a 2 s agent outage | held by the server, completed after 2.1 s when the agent returned |
| Inbound call, agent away longer than the grace (6 s in the test) | caller gets RST after 6.0 s |
| Server killed and restarted | agent reconnected after 0.31-0.32 s by itself, inbound ok |
| 120 s stall (breakpoint) mid-request, outbound and inbound, own server/agent pair | both completed after 120.0 s; no relay timeout |
| UDP RTT (1000 datagrams) | direct 0.026-0.033 ms, bridge 0.135-0.147 ms median, 0 lost |
| UDP: 50 sockets x 20 datagrams interleaved | 0 misrouted |
| UDP 9000-byte datagram; SOCKS5 UDP ASSOCIATE by name | ok; ok |
| UDP association idle timeout (3 s in the test, 60 s default) | 52 associations → 0 after idle; new traffic re-creates them |

Added latency per HTTP GET (localhost, 300 requests, median in ms, two runs): new connection per
request direct 0.16-0.17, bridge 0.63-0.83 (**+0.5-0.65 ms**); keep-alive direct 0.08-0.09, bridge
0.19-0.29 (**+0.12-0.2 ms**); inbound keep-alive direct 0.06, via server+agent 0.18-0.19 (+0.13 ms);
inbound new connection 0.58-0.64; the HTTP proxy absolute-URI path (one request per connection)
1.8-2.1. p95 stays within about 2x the median. These exclude
the real transport (port-forward or node port), which will dominate.

**Bug found and fixed on the way**: tasks started with `asyncio.ensure_future` and not referenced are
only weakly held by the event loop and were garbage-collected mid-stream ("Task was destroyed but it is
pending"); under 200 concurrent inbound streams 5-25 % failed with resets or empty reads. All
background tasks now go through `wire.spawn` (strong reference set). The product code needs the same
rule.

## Limits and open points

* **Native networking**: uvloop, c-ares (aiodns/pycares) and the gRPC C core bypass the preload
  (proven). By the same reasoning, not tested: any library that opens sockets in C/Rust (e.g. `psycopg`
  with libpq, `confluent-kafka`/librdkafka) will bypass it too. Answer: the hide switch where a fallback exists, the
  library's own proxy variable (`grpc_proxy`), or unsupported with a printed warning.
* **dnspython search domains**: it reads the laptop's `/etc/resolv.conf`; with `search=True` short
  names fail and queries for `<name>.<laptop domain>` reach the cluster DNS (in a real cluster CoreDNS
  forwards those upstream, the leak described in `egress.md`). ndots differs (laptop default 1, pod 5),
  which only changes the order of tries for FQDNs. A library-agnostic fix would be DNS-message rewriting
  in the agent for laptop-resolver traffic (strip the laptop's search suffixes); not built, it changes
  semantics. The c-ares equivalent (`LOCALDOMAIN`, `RES_OPTIONS`) does not help dnspython.
* **Refused vs reset**: a preloaded app connecting to a closed cluster port sees ECONNRESET after a
  successful connect, not ECONNREFUSED. Retry logic keyed on "refused" behaves differently.
* **Agent restart**: a new agent process allocates new forwarder ports; an app that cached forwarder
  ports in its preload would connect to dead ports. Not tested with a running app; the product agent
  must keep forwarder ports stable (state file) or the preload must re-ask on refusal.
* **Addresses**: cluster IPs returned by explicit DNS queries are routed by the cluster CIDRs given to
  the agent (10.96.0.0/16 etc. here). If the laptop's own network overlaps those CIDRs, those addresses
  become unreachable locally while dev mode runs. Mockyard owns the cluster CIDRs and can pick them.
* **Not patched**: `sendmsg` with an address, `getnameinfo`/`gethostbyaddr` (reverse lookups of cluster
  IPs fail), raw `_socket` use, IPv6-only sockets to IPv4 forwarders other than v4-mapped.
* **Pod identity** is not reproduced: no service account token mount, no pod IP (callers see the
  server pod), no downward API env, no NetworkPolicy identity; the in-cluster callers see the bridge
  pod's address. Mounting the service account token and config into the laptop process is a separate
  piece (see `mount.md`).
* **Short names on the server side** resolve with the server pod's search list, so the server pod must
  run in the application's namespace.
* **HTTP proxy path** forces `Connection: close` per request (PoC simplification), which is why it is
  slower; the preload path does not use it.
* Not verified in this phase: anything through a real `kubectl port-forward` or node port (half-close,
  throughput, stream-open latency), Service takeover and restore, Linux laptops.

## JVM and Node (deferred, not pursued)

No JVM or Node code was built or run; nothing was downloaded from Maven Central or npm. What I
believed going in (unverified): JDK clients honour `http(s).proxyHost`/`socksProxyHost` from
`JAVA_TOOL_OPTIONS` (HttpURLConnection, `java.net.http.HttpClient` via the default proxy selector,
OkHttp, Apache HttpClient 5 only with `HttpClients.createSystem()`), plain `Socket` honours SOCKS with
unresolved addresses; NIO-based clients that do their own resolution (reactor-netty's default Netty DNS
resolver used by Spring WebClient, Ktor CIO) are the expected gap, and a Java 18+
`InetAddressResolverProvider` can be put on the class path via a `-javaagent` jar listed in
`JAVA_TOOL_OPTIONS`. For Node, `NODE_OPTIONS=--require` with a `net.Socket.prototype.connect`/`dns`
preload, or Node's own `NODE_USE_ENV_PROXY`. Also measured, relevant later: on this Mac
`kern.ipc.somaxconn` is 128, unprivileged processes cannot bind ports below 1024, and connects to
unconfigured loopback aliases (127.0.0.2) or 198.18.0.0/15 time out instead of failing fast.

## Recommendation

* **Wire**: one TCP connection per stream + one control connection, as built; UDP framed over a TCP
  stream per association (one server UDP socket each, idle timeout 60 s). Validate half-close through
  `kubectl port-forward` first thing in the cluster phase.
* **Python mechanism**: `PYTHONPATH=<preload dir>` with the socket-layer `sitecustomize` above,
  `MOCKYARD_DEV_AGENT=127.0.0.1:<port>`, `MOCKYARD_DEV_HIDE=uvloop,aiodns` by default (aiohttp is a
  required case and is broken by aiodns otherwise; the cost is that code importing aiodns directly fails
  at import instead of failing at resolution, with a printed notice), and `grpc_proxy`. Everything else
  (requests, urllib3, httpx sync/async, aiohttp, asyncio streams/datagrams, kubernetes, dnspython for
  FQDNs, uvicorn inbound and outbound) needs nothing beyond that surface: proven above. The only
  required behaviour beyond the socket surface is the hide switch.
* **Do not** set `ALL_PROXY` (breaks requests/httpx without SOCKS extras); do not set `HTTP(S)_PROXY`
  by default for the wrapped command (it would also send pip/uv/git traffic through the cluster, whose
  egress may be blocked); offer `--proxy-env` for non-Python children and other runtimes, pointing at the
  agent (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY=localhost,127.0.0.1`, `grpc_proxy`).
* **What `mockyard dev <service> -- <command>` does**: take over the Service (point its selector at the
  bridge pod, record the original), start the server pod in the service's namespace listening on the
  Service's targetPorts, open the transport (port-forward), start the agent, write
  `.mockyard/<env>/dev/<service>.env` with `MOCKYARD_DEV_AGENT`, `PYTHONPATH` (prepended), 
  `MOCKYARD_DEV_HIDE`, `grpc_proxy`, `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE` (only if the pod image trusts
  extra CAs) and `KUBECONFIG` (the pod's kubeconfig copied unchanged), run the command with it (all
  variables are harmless for non-Python children), print one line per bypass warning the preload
  reports (uvloop/c-ares/gRPC imported, hidden modules, port mismatches), and restore the Service on exit
  (and via `mockyard dev --restore` after a crash; an annotation on the Service records the original
  selector). An IDE run configuration loads the same `.env` file (VS Code `envFile`; PyCharm's
  env-file support) while `mockyard dev <service>` runs without a command and keeps the agent up. Not
  built in this PoC: the env file and IDE use were not tested.
* **Java agent**: dropped from this phase per the owner.
* **Size estimate** (product, Python-only): server pod ~400 lines + image (getaddrinfo instead of the
  fake resolver, inbound listeners from the Service, UDP relay) 1 week; agent ~600 lines with stable
  forwarder ports and the DNS stub 1 week; preload ~250 lines + this matrix as tests 3-5 days; Service
  takeover/restore, port-forward management, env file and CLI 1-1.5 weeks; in-cluster validation
  (half-close, throughput, reconnect over port-forward) 3-5 days. About 4-5 weeks in total.
