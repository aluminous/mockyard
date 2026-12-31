# Dev bridge: run one service on this machine

`mockyard dev` runs one Deployment's process on this machine (from a shell, or an IDE under a
debugger) while the environment keeps running in the clusters, with no change to the
application's code or configuration:

* calls from the cluster to the application's Services reach the process here: Spinnaker's
  webhook stages and Echo, GHES webhooks, Argo Rollouts notifications from the target clusters
  (through the hub's exposed node port and the Service), and `yard.app` in tests;
* the process's own calls keep using in-cluster names (GHES, Gate, mocks, the target API servers
  named in the kubeconfig Secret), and its DNS queries are answered by the cluster's DNS;
* programs it starts (`git`, `kubectl`, `curl`) reach the same names, through proxy variables
  ([below](#programs-the-process-starts));
* it gets the pod's variables and copies of its mounted ConfigMaps and Secrets; a kubeconfig
  Secret is copied byte for byte (context names and in-cluster server names kept: they resolve
  through the bridge).

Python is the supported runtime (any CPython 3.8+). One workload at a time. The step-by-step
page is `mockyard docs workflows/run-on-laptop`.

## Quick start

```sh
mockyard dev release-api -n app -- python -m myapp            # shell
mockyard dev release-api -n app --env-file .mockyard/app.env  # IDE: start the app there
mockyard dev release-api -n app --stop                        # restore, from any shell
mockyard dev --status                                         # what is taken over
```

## What `mockyard dev` does

```
 this machine                                        hub (or --cluster) cluster
 your process --preload--> agent ==kubectl port-forward==> bridge pod <-- Service(s) <-- callers
   (python -m myapp)       (in mockyard dev)               release-api-mockyard-dev
                                                           (same labels as the app's pods)
                                                     Deployment release-api: scaled to 0
```

1. **Plan.** The Deployment (`<name>` or `deployment/<name>`) and every Service whose selector
   matches its pod template; target ports by number or name; the container whose process runs
   here (the one serving the Services' ports, or `--container`). Refused: a Deployment scaled by
   a HorizontalPodAutoscaler, used by an Argo Rollout (`workloadRef`), or controlled by another
   object; StatefulSets, DaemonSets and Rollouts. UDP Service ports are not relayed (noted).
   A local port another program already listens on is refused before anything changes.
2. **Record.** The Deployment gets the label and annotation `mockyard.dev/takeover`: its
   original replica count, who took it over (user, host, pid, session) and since when. Written
   first, so every later failure leaves something restorable.
3. **Bridge pod.** `<name>-mockyard-dev` runs `python3 -m mockyard.devbridge.server` with the
   pod template's labels, the template's container ports (named target ports resolve) plus the
   agent port (7070, or the next free number), its DNS settings, node selector and tolerations,
   and listens on every target port. The server's code comes from a ConfigMap built from this
   machine's Mockyard, so both ends speak the same protocol whatever image runs it; the token
   (random per session) from a Secret. Readiness: `GET /healthz` on the agent port.
4. **Transport.** A supervised `kubectl port-forward` to the bridge pod's agent port (restarted
   when it drops; the agent reconnects by itself), and the dev-bridge agent in `mockyard dev`.
5. **Switch.** Once the bridge pod is Ready, the Deployment is scaled to 0 and its pods are
   waited for until gone. Services are never edited: they select the bridge pod because it
   carries the same labels, so every Service, an expose's NodePort Service included, follows.
6. **Run.** The command runs with the dev-bridge preload, the pod's environment and the local
   copies of its files (below); stdio passes through, signals are forwarded.
7. **Restore** on any exit: the Deployment is scaled back and waited for until Ready, then the
   bridge objects are deleted, then the record. Measured: takeover 2.0-3.1 s, restore
   2.2-2.8 s (the stand-in; your application's start time adds to the restore).

**Why scale to 0 and not switch the Service selector.** With the selector unchanged, a crash
at any point leaves Services that select the application's pods as soon as it is scaled back:
the restore is one `kubectl scale`, and Services nobody told Mockyard about (an expose's
NodePort Service, a second Service on the same pods) follow automatically. Readiness stays
continuous: the bridge pod joins the endpoints before the application's pods leave, and on
restore the application's pods are Ready before the bridge pod goes. `kubectl port-forward
service/...` (`yard.app`'s supervised forward) lands on the bridge pod after its restart, and
`mockyard status` and `yard.app.wait_healthy` keep meaning "the Service answers".

**Bridge image.** The emulator image when the environment runs emulators (in every node through
the registry proxy, Python 3.12), else the workload's own image (a Python application's image
has `python3`; it needs 3.11 or later), or `--bridge-image`. No new image is ever pulled.

## The process environment

| What | Done |
|---|---|
| Variables the Deployment declares | `env` and `envFrom`, values from ConfigMaps and Secrets resolved, `$(VAR)` expanded, `fieldRef` from the bridge pod (`metadata.name`, `status.podIP`, labels, ...), `resourceFieldRef` from the container's limits |
| Service variables the kubelet injects | `KUBERNETES_SERVICE_HOST`/`PORT` (the cluster's API through the bridge) and the namespace's `<SVC>_SERVICE_HOST`... unless `enableServiceLinks: false` |
| Not copied | the image's own `ENV` (`PATH`, `PYTHON_VERSION`, ...); and the laptop keeps its `PATH`, `HOME`, `PYTHONPATH`, `TMPDIR` and the like even when the Deployment sets them (printed) |
| Mounted files | ConfigMap, Secret, projected and downward-API volumes (also `subPath` mounts) written under `.mockyard/<env>/dev/<cluster>/<namespace>/<name>/files/<mount path>`; `emptyDir` as an empty folder; other volume types (PVCs, hostPath, CSI) listed as not available |
| Paths | a variable or command argument whose value is a path under a mount (also `--opt=/path` and `:`-separated lists) is rewritten to the local copy; the other mount paths are printed with their local copies (a program that opens `/etc/...` itself needs a variable or argument pointing at the copy) |
| Trust (HTTPS) | when the environment has the emulators' CA (docs/tls.md): `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` at one bundle, **this machine's trust** (what `mockyard serve exec` starts from: the shell's own `SSL_CERT_FILE`-style file, else the platform's roots, plus `.tools/corp-ca.pem`) **plus the environment CA**, and `NODE_EXTRA_CA_CERTS` at the CA (merged with the shell's own). The same code as `serve exec` without its proxy variables (those of the bridge are the next row). A variable the Deployment sets wins as usual; when it names a file of a mounted ConfigMap `mockyard-ca` (`SSL_CERT_FILE=/etc/mockyard-ca/ca-bundle.pem`), the local copy of that ConfigMap holds the laptop versions: `ca.pem` is the CA, `ca-bundle.pem` this machine's trust plus the CA (not the cluster's bundle, which starts from Mozilla's roots for Linux containers). Printed as one `trust:` line |
| Proxy variables | `HTTP_PROXY`, `HTTPS_PROXY` (both cases) at the agent's proxy port and `NO_PROXY` with the loopback names, for the programs the process starts ([below](#programs-the-process-starts)). When the Deployment sets any of the three itself, the pod's values are used and none of these are set (printed). `--no-proxy-env` leaves them out |
| Service-account token | the laptop process has none; when the pod mounts one, the local service-account folder holds `ca.crt` and `namespace`, and `--service-account-token` adds a one-hour token (TokenRequest) for the pod's service account. In-cluster config (`load_incluster_config`) reads the fixed `/var/run/secrets/...` path and does not work here |
| Precedence | the command gets this shell's variables with the pod's on top: **a variable the Deployment sets replaces the shell's** (as in the pod), and `mockyard dev` prints the replaced names. To set one yourself, `-- env NAME=value <command>` (or edit the `--env-file`). `VIRTUAL_ENV` of Mockyard's own venv is dropped for a `uv ...` command (no nested-`uv` warning) |
| `--no-env` | only the bridge's own variables |
| `--env-file PATH` | the same variables as `KEY=VALUE` lines for an IDE run configuration, mode 0600, removed on restore. A value with line breaks (a PEM key) does not fit such a line: `mockyard dev` names the variables it left out. Line breaks at the end of a value are dropped |

The session folder is mode 0700, its files 0600, and `.mockyard/` is git-ignored. The copies of
Secrets and the env file are deleted on restore.

## What `mockyard dev` prints

At start, a few lines: where inbound calls come from and go to, the outbound route, how many
variables were copied and which were rewritten, the mounted-path table, notes, and how to stop:

```
[mockyard dev] app/release-api (main) is served from this laptop, taken over in 2.0s; inbound: release-api:8080, rollouts-sink:8080, rollouts-sink-nodeport:8080 (node port 30090) -> 127.0.0.1:8080
[mockyard dev] outbound: cluster names and 10.100.0.0/16, 10.101.0.0/16 through bridge pod release-api-mockyard-dev (port-forward 127.0.0.1:7070)
[mockyard dev] environment: 2 variables from the pod spec (+33 Service variables); paths rewritten to local copies: STANDIN_CONFIG, STANDIN_KUBE__KUBECONFIG
[mockyard dev] programs the process starts (git, kubectl, curl) reach the cluster through HTTP_PROXY/HTTPS_PROXY (--no-proxy-env: not set)
[mockyard dev] mounted in the pod -> local copy (a program that opens the pod path itself needs the local one):
[mockyard dev]   /etc/standin/kube  ->  .../dev/main/app/release-api/files/etc/standin/kube  (secret target-kubeconfig)
[mockyard dev] stop: Ctrl-C (restores the Deployment); from another shell: mockyard dev release-api -n app --stop
```

Then the preload's notices (`uvloop is hidden ...`, a module that bypasses the bridge, below),
the agent's (`nothing listens on 127.0.0.1:8080`, a reconnect), `the port-forward to the bridge
pod dropped and was restarted`, and on exit `restored app/release-api: 1 replica(s) Ready in
2.2s`.

## Stopping, crashes and stale takeovers

| Exit | What restores |
|---|---|
| the command ends, Ctrl-C, SIGTERM, SIGHUP, an error in `mockyard dev` | `mockyard dev` itself, before it exits (a second Ctrl-C leaves it to the janitor) |
| `mockyard dev` is killed (SIGKILL) or crashes hard | its janitor: a separate process started with it, which stops the command and the port-forward and restores (`janitor.log` in the session folder) |
| both gone (power loss, reboot) | `mockyard dev <name> --stop` from any shell; `mockyard up` and `mockyard wire` (they restore every stale takeover first and keep active ones); a new `mockyard dev` for the same workload resumes it |
| `--keep` | nothing: the takeover stays (calls wait 15 s, then fail) until the next `mockyard dev` resumes it at once or `--stop` restores it |

Liveness: on this machine, the session's lock (held by the running `mockyard dev`; the kernel
releases it on any exit); from elsewhere, whether an agent is connected to the bridge pod
(`/healthz` through the API server's pod proxy). `up`/`wire` scale an active takeover's
Deployment back to 0 when re-applying the manifests scaled it up.

## `mockyard status`, `yard` and CI

While a workload is taken over, `mockyard status` prints one line per workload:

```
  WARN  main: dev app/release-api: app/release-api is served from this laptop by mockyard dev (pid 91455 on this machine, since 14:08:01); the environment depends on it while it runs; stop: `mockyard dev release-api -n app --stop`
```

and stays healthy (exit 0). A stale one fails (exit 1) with the command that fixes it:

```
app/release-api is taken over by mockyard dev, pid 3908 on this machine (since 14:21:39) is no longer running: stale: run `mockyard dev release-api -n app --stop`
```

A `yard` session refuses to start with a stale takeover (calls to the application would fail),
and with any takeover when it runs in CI (`CI`, `GITHUB_ACTIONS`, `GITLAB_CI`, `JENKINS_URL`,
`BUILDKITE` or `TF_BUILD` set) or offline from a bundle, since the environment then depends on a
laptop process. Locally it prints the line and runs: the tests reach the process on this machine.
`yard.app`'s forward uses a free local port, never the application's own.

## Transport: `kubectl port-forward`

Measured through the whole bridge (application -> preload -> agent -> port-forward -> bridge pod ->
in-cluster server), Kind 0.31 / Kubernetes 1.31.14 on Podman 5 (applehv VM), kubectl 1.37:

| | port-forward, through the bridge | port-forward, direct (no bridge) | SSH tunnel to a NodePort through the VM |
|---|---|---|---|
| Half-close (client sends FIN, waits for the reply) | **reply lost** | reply lost (WebSocket and SPDY) | works |
| Idle stream, 120 s and 600 s | survives | | |
| Round trip on an open connection | 0.45-0.6 ms (p50) | 0.3 ms | 0.18 ms |
| New connection + one round trip | 3.3-3.6 ms (p50) | 1.0 ms | 0.4 ms |
| Download / upload | 16-29 MB/s (upload measured only up to the lost reply) | 16-19 MB/s | 18 / 182 MB/s |
| Inbound HTTP request from a pod (new connection each) | 2.6-3.0 ms p50 (1.0 ms in the cluster) | | |
| A GHES webhook delivery to the application | 2 ms (1 ms in the cluster) | | |

Port-forward is used: it works wherever `kubectl` reaches the cluster (any runtime, any OS), it
is authenticated by the kubeconfig, and the bridge's traffic (HTTP requests and webhooks of a
debugging session) is far below its limits. Its one defect, measured on both of kubectl's
protocols, is half-close: when one side shuts down its sending direction, kubectl closes the
whole stream, so a client that sends FIN and then waits for the answer gets nothing. HTTP
clients and servers do not do that; `nc`-style tools and some custom protocols do. A node port is
not reachable from macOS without a Kind port mapping at cluster creation, and an SSH tunnel
through the Podman VM works only on that runtime.

## Breakpoints and timeouts

A breakpoint stops the whole process (or its event loop): nothing answers while it is stopped.
The bridge itself never times out a stream (a request held at a breakpoint for minutes stays
open), but callers do. Measured with the reference scenario (`tests/live/test_live_dev_bridge.py`,
a 60 s stop inside the webhook-stage handler):

| Who waits | Timeout | What happened |
|---|---|---|
| Spinnaker emulator, webhook stage (`webhook_read_timeout`: 20 s, times `timing.scale` 0.2 = 4 s) | 4 s | stage `TERMINAL` with Orca's `I/O error on POST request for "http://release-api.app.svc.cluster.local:8080/spinnaker/webhook-stage": timeout; nested exception is java.net.SocketTimeoutException: timeout`; the execution `TERMINAL` 6 s after the merge |
| Spinnaker emulator, Echo deliveries (same read timeout) | 4 s | `orca:task:failed`, `orca:stage:failed`, `orca:pipeline:failed` not delivered (`TimeoutError`; Echo does not retry) |
| the test's `yard.app` call | 5 s (that call's) | `ReadTimeout` |
| the bridge (port-forward, agent, server) | none | nothing dropped: the held request completed when the process resumed; no port-forward restart |
| the application after resuming | | answered the stage (too late), then marked the release `failed` from the execution's state |

Raise them yourself while debugging and put them back afterwards; `mockyard dev` does not change
them: `config/spinnaker/spinnaker.yaml` `timing: {webhook_read_timeout: 600}` (the stage read
timeout, scaled by `timing.scale`; the Echo read timeout follows it), `config/ghes.yaml`
`webhook_timeout` (GHES deliveries, 10 s), and the test's own timeouts (`yard.app`'s HTTP client
waits 30 s per call).

## Command reference

```
mockyard dev <workload> [-n NS] [--cluster KEY] [--container NAME] [--port SVC:LOCAL ...]
    [--env-file PATH] [--no-env] [--hide MODULES] [--direct NAMES] [--no-proxy-env]
    [--block-unknown-hosts] [--service-account-token] [--bridge-image IMAGE] [--keep]
    [-- COMMAND ...]
mockyard dev <workload> [-n NS] [--cluster KEY] --stop [--json]
mockyard dev [<workload>] [-n NS] --status [--json]
```

| Option | Meaning |
|---|---|
| `-n`, `--cluster` | namespace (default `default`), cluster key (default: the hub) |
| `--container` | the container whose process runs here |
| `--port SVC:LOCAL` | relay Service port (or target port number or name) SVC to `127.0.0.1:LOCAL`; default: each target port to the same local number |
| `--env-file PATH` | write the process environment for an IDE (no command: the session waits for Ctrl-C) |
| `--no-env` | do not copy the pod's variables and files |
| `--hide`, `--direct` | `MOCKYARD_DEV_HIDE` (default `uvloop`), `MOCKYARD_DEV_DIRECT` (below) |
| `--no-proxy-env` | do not set `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` for the programs the process starts |
| `--block-unknown-hosts` | refuse connections that would be made from this machine's network ([below](#blocking-the-laptops-network); default `MOCKYARD_DEV_BLOCK=1`) |
| `--service-account-token` | write a one-hour token for the pod's service account into the local service-account folder |
| `--bridge-image` | the bridge pod's image (Python 3.11+) |
| `--keep` | leave the takeover in place on exit |
| `--stop` | restore (stops a running `mockyard dev` for it first) |
| `--status` | list takeovers; exit 1 when one is stale |

Without a command `mockyard dev` takes over, writes `--env-file` if given, prints the
environment and waits for Ctrl-C (the IDE variant). Exit status: the command's.

## How the bridge works

The runtime-neutral core in `mockyard.devbridge`, standard library only, used by `mockyard dev`
and usable on its own:

| Module | Runs | Entry point |
|---|---|---|
| `mockyard.devbridge.server` | the bridge pod | `python -m mockyard.devbridge.server` |
| `mockyard.devbridge.agent` | laptop (a thread of `mockyard dev`) | `python -m mockyard.devbridge.agent` |
| `mockyard.devbridge.run` | laptop: agent + command, without a cluster takeover | `python -m mockyard.devbridge.run` |
| `mockyard.devbridge.preload` | inside the application | `PYTHONPATH=<mockyard>/devbridge/_site` |
| `mockyard.devbridge.wire` | both sides | protocol, framing, relaying |

The preload runs in the application's own interpreter and does not need Mockyard installed
there: the `_site/sitecustomize.py` shim loads `preload.py` by file path.

## The preload: what it patches and why that little

The preload patches one layer, the standard library `socket` module, plus one import switch.
Libraries reach the network through these documented, long-stable functions and methods, so a
library upgrade does not need a preload change.

| Patched | What it does |
|---|---|
| `socket.getaddrinfo`, `gethostbyname`, `gethostbyname_ex` | A name is resolved by the server (the pod's resolver, search list and ndots). A name the server knows gets a stable synthetic address from 198.18.0.0/15; a name it does not know is resolved by the laptop's resolver. |
| `socket.socket.connect`, `connect_ex`, `sendto` | A TCP or UDP destination on the cluster side is replaced by a local forwarder port the agent allocates for that destination. No proxy handshake runs in the application's socket, so non-blocking sockets, TLS and asyncio behave as usual. |
| `recvfrom`, `recvfrom_into`, `recvmsg`, `getpeername` | The forwarder's address is replaced by the original destination (DNS clients check the reply's source). |
| `listen` | The port is reported to the agent (inbound port discovery). |
| one `sys.meta_path` finder | Hides the modules in `MOCKYARD_DEV_HIDE`; prints one notice when a module that bypasses the socket layer is imported; when `urllib.request` is imported, makes its `getproxies_environment` omit the agent's own proxy ([below](#programs-the-process-starts)). |

A destination is on the cluster side when it is a synthetic address, an address in a cluster
CIDR given to the agent (`--cidr`), port 53 of one of the laptop's DNS servers, or port 53 of any
other address (an explicitly addressed DNS server). Everything else, and always `localhost`,
`*.localhost`, the machine's own host name, loopback and unix sockets, stays on the laptop.

`MOCKYARD_DEV_DIRECT` lists what must resolve and connect on the laptop although the cluster
could answer it: exact names, `*.suffix` patterns and CIDRs, comma-separated (for example the
corporate package index or a local database).

The preload is inert unless `MOCKYARD_DEV_CONTROL` is set, cheap at import (it contacts the agent
only at the first network call) and inherited by every child process through the environment:
reload parents, `--workers`, gunicorn workers and multiprocessing children are all bridged. A
`sitecustomize` it shadows further down `sys.path` still runs. Interpreters started with `-I`,
`-E` or `-S` ignore it.

**Without the agent the preload fails open**: the first call that needs the agent prints one line
(`the dev bridge agent is not reachable at ...: this process uses the laptop's network directly
until it is back`), names then resolve on the laptop, and the agent is asked again after two
seconds. A connection to a synthetic address fails at once with `ConnectionRefusedError` naming
the agent instead of timing out. A program never breaks because the bridge is missing. With
`--block-unknown-hosts` it is the other way round (below).

## Programs the process starts

`git`, `kubectl` and `curl` do not use Python's sockets, so the preload does not reach them. They
read `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`, which `mockyard dev` and `run` point at the
agent's proxy port (HTTP `CONNECT` and absolute `http://` URIs; SOCKS5 on the same port).
`git ls-remote https://ghes.acme.test/...` or `kubectl` with the pod's kubeconfig then work from the
process. The proxy routes as the preload does:

| Destination | Reached |
|---|---|
| `localhost`, `*.localhost`, loopback, this machine's own name, `--direct` entries | from this machine |
| a name the cluster resolves, an address in the cluster CIDRs | through the bridge pod |
| a name the cluster does not know, any other address | from this machine |

The cluster's DNS usually knows public names too, so a `pip install` or `git clone` from the
internet that the process starts goes through the bridge pod, as its own requests do. It shows in
the egress report, and `egress: {mode: block}` makes it a name the cluster does not know. To keep
such a host on this machine: `--direct github.com,pypi.org,*.pythonhosted.org`.

`NO_PROXY` holds the loopback names only. The shell's own is not merged in: corporate ones often
list `.svc` or `10.0.0.0/8`, and cluster names would then miss the bridge.

**A proxy the shell already has** (`HTTP_PROXY`/`HTTPS_PROXY` of a corporate network) is replaced
in the process's environment, and the agent uses it instead for what it dials from this machine:
with its credentials, honouring the shell's `NO_PROXY`, never for loopback. Only `http://` proxies
are supported; for an `https://` or SOCKS one the agent prints a note and dials directly. The
credentials are not printed or written anywhere.

**The Python process itself does not use the agent's proxy**: its connections are bridged by the
preload, and through a proxy a refused connection would become a `502` response instead of an
exception. The variables stay in `os.environ` for its children, but `urllib.request.getproxies`,
which urllib, requests, httpx and aiohttp (`trust_env`) ask, does not report them. Two exceptions
use the proxy, and see its `502`: a library that reads the variables by itself
(websocket-client), and every library when the shell has a proxy of its own, because only
the agent's proxy chains to it.

Programs that ignore the variables are not bridged: `ssh` (so `git@host:` remotes), `psql` and
others built on libpq, `ping`.

## Blocking the laptop's network

By default what the cluster does not know is reached from this machine. With
`--block-unknown-hosts` (or `MOCKYARD_DEV_BLOCK=1`) it is refused, so the process depends on
nothing its pod could not reach: only the cluster (through the bridge pod), loopback, this
machine's own name and `--direct` entries can be connected to.

* **Python**: the connection raises `ConnectionRefusedError` (`connect_ex` returns
  `ECONNREFUSED`). Names still resolve as without the option; a name only this machine knows
  resolves, and connecting to it is refused.
* **Programs using the proxy**: `403 Forbidden` (SOCKS reply 2).
* One line per destination says so: `pypi.example is not in the cluster: blocked by
  --block-unknown-hosts; allow it with --direct pypi.example`.
* **Without the agent** the preload refuses these connections too instead of failing open.

A name the cluster resolves goes through the bridge pod, public names included: whether the pod
reaches it is the topology's `egress` setting. To stop public hosts there as well, set
`egress: {mode: block}` ([offline.md](offline.md#egress-report-and-block)).

It is a check on the application, not a sandbox: what bypasses the bridge is not blocked either
(programs that ignore the proxy variables, or all of them with `--no-proxy-env` or the pod's own
proxy settings; native networking and `sendmsg` in the process).

## The hide switch and its cost

`uvloop` resolves, connects and sends in C, so nothing the preload does reaches it. The preload
therefore makes the modules in `MOCKYARD_DEV_HIDE` (default `uvloop`) unimportable; code that uses
them when installed falls back to the standard library. uvicorn's `--loop auto` then runs the
standard asyncio loop in every launch style (CLI, `uvicorn.run`, `--reload`, `--workers`,
gunicorn with `uvicorn_worker.UvicornWorker`). One line per process tree says so.

Cost: the application runs on the asyncio loop in dev mode (lower throughput, uvloop-specific
behaviour and error messages differ), and code that imports `uvloop` unconditionally fails at
start. Then run with `MOCKYARD_DEV_HIDE=` (or `--hide ''`) and accept that its outbound
connections bypass the bridge, or make the import optional. A hidden module raises
`ModuleNotFoundError` from `import` and from `importlib.util.find_spec`.

## What bypasses the bridge, and what to do

| Module | Why | What to do |
|---|---|---|
| `uvloop` (when not hidden) | resolves and connects in C | keep the default `MOCKYARD_DEV_HIDE=uvloop` |
| `aiodns`, `pycares` | c-ares sends its own DNS queries from C; aiohttp uses it by default when `aiodns` is installed | `MOCKYARD_DEV_HIDE=uvloop,aiodns` (aiohttp falls back to its threaded resolver) |
| `grpc` | the gRPC C core resolves and connects in C | `grpc_proxy` pointing at the agent's proxy port; `run` sets it |
| any other library with native networking (libpq, librdkafka, ...) | does not use Python sockets | not covered; use its own proxy settings or the proxy port |
| a program the process starts that ignores the proxy variables (`ssh`, so `git@host:` remotes; `psql`) | does not use Python sockets | not covered; use `https://` remotes, or a proxy setting of its own (`ssh -o ProxyCommand='nc -X 5 -x 127.0.0.1:<proxy port> %h %p'`) |

Importing `aiodns`, `pycares`, `grpc` or an unhidden `uvloop` prints one line per module and
process tree on stderr, for example:

```
[mockyard-dev] aiodns is imported: it resolves names with c-ares in C (aiohttp uses it when it is installed), so its lookups bypass the dev bridge and cluster names fail; to use the bridge, run with MOCKYARD_DEV_HIDE=uvloop,aiodns
```

## DNS and UDP

* Names resolved through `getaddrinfo` (almost every client library, including the Kubernetes
  client with the pod's kubeconfig) are resolved by the server with the pod's resolver, so short
  names and the pod's search list work as in the pod.
* DNS queries a program sends itself (dnspython and the like) over UDP or TCP to one of the
  laptop's DNS servers (from `/etc/resolv.conf`) are answered by the server's DNS server (the
  first `nameserver` in the pod's `resolv.conf`); queries to any other DNS server are sent to
  that server from the server side. The reply's source address is the server the program asked.
* dnspython reads the laptop's `/etc/resolv.conf`, so with `search=True` it appends the laptop's
  search domains: use fully qualified names (the supported case); short names through dnspython
  are not bridged.
* UDP: one association per destination and local socket, framed over its own TCP stream to the
  server, which sends from its own UDP socket. Associations close after 60 s without traffic
  (`--udp-idle`) and reopen on the next datagram. Datagrams up to 65535 bytes.

## Inbound calls

The server listens on the Service's target ports (`--listen`, plus every port the agent asks for)
and announces each connection to the agent, which dials `127.0.0.1:<local port>` (then `::1`)
and relays. `--port SERVICE:LOCAL` maps a Service port to the application's port (default: the
same number). When the application reports a listening port that no mapping targets and exactly
one Service port has nothing listening on its local port, the agent remaps it and warns:

```
[mockyard-dev agent] WARNING: the Service targets port 8000 but the process listens on 8081; relaying Service port 8080 to 8081
```

With no `--port` at all, `--expose-observed` asks the server to listen on every reported port.
Listen reports are invisible under uvloop. While the application is not listening, an inbound
call retries the local port for 2 s (`--local-grace`; covers a reload restarting its listener),
then the caller gets a reset and the agent prints `nothing listens on 127.0.0.1:<port>`. While the
agent is away (restart, reconnect), inbound calls wait up to 15 s (server `--grace`) before reset.

**HTTPS in either direction.** Outbound, TLS is end to end: the process starts TLS on the
forwarder connection itself, with the SNI of the name it called, so the emulators serve the
leaf for that name on 443 and on a mock's claimed TLS ports (`https://host:8443`); nothing in
the bridge sees plaintext. Inbound, the bridge relays bytes to the local port and neither
terminates nor originates TLS: a caller in the cluster that uses `https://` towards the taken-over
workload reaches the laptop process only if the process itself serves TLS on that port with a
certificate the caller trusts (as its pod would have). Mockyard's CA is not used there.

## Robustness

* One TCP connection per stream: backpressure, half-close and resets come from TCP. No idle
  timeout on streams (a request stalled at a breakpoint for minutes stays open).
* The agent reconnects with backoff (0.2 s doubling to 5 s); forwarders and the proxy port stay
  up meanwhile. Heartbeats every 5 s; either side drops the control connection after three missed.
* Synthetic addresses, forwarder ports, the proxy port and remapped ports are kept in
  `agent-state.json` in the session directory: a restarted agent binds the same ports, so a
  running application keeps working (its open connections end; new ones succeed).
* Every background task is strongly referenced (an unreferenced asyncio task can be
  garbage-collected mid-stream).
* Listen backlogs are 1024 (the kernel caps them: 128 on macOS); at most 512 inbound connections
  wait for an absent agent, later ones are reset at once.

One message for each failure a developer can hit:

| Situation | Message (abridged) | Exit |
|---|---|---|
| server unreachable | `cannot reach the dev bridge server at H:P after 15s (Connection refused); ... (port-forward running?)` | 2 |
| versions differ | `protocol version mismatch: this dev bridge server speaks protocol 1 (Mockyard x), the agent sent protocol 2; run the same Mockyard version on the laptop and in the cluster` | 2 |
| another agent connected | `another agent is connected to this dev bridge server: user@host pid N (session ..., connected since ...); stop it first` | 2 |
| agent already running for this session | `an agent is already running for this session (pid N, session directory D); stop it, or use another --session-dir` | 2 |
| not a bridge server | `the endpoint at H:P is not a Mockyard dev bridge server (it answered 'HTTP/1.1 400 ...')` | 2 |
| wrong token | `wrong or missing token for this dev bridge server` | 2 |
| Service port taken in the pod | server: `cannot listen on port P for inbound calls: Address already in use`; agent: `WARNING: the server cannot take inbound calls for Service port P` | server 1 |
| application not listening | `inbound call refused: nothing listens on 127.0.0.1:P (...); Service port S is relayed there` | - |
| command not found | `cannot start <command>: No such file or directory` | 127 |

## `python -m mockyard.devbridge.run`

The agent and a command without a cluster takeover (`mockyard dev` uses the same agent and
preload): for a server started some other way, or reached through another transport.

```
python -m mockyard.devbridge.run --server HOST:PORT [--port SERVICE:LOCAL ...] [--env-file PATH]
    [--hide MODULES] [--direct NAMES] [--no-proxy-env] [--block-unknown-hosts] [--cidr CIDR ...]
    [--session-dir DIR] [--detach | --stop] [-- COMMAND ...]
```

With a command it starts the agent (in a thread of the `run` process, so it cannot outlive it),
waits until the server answers (`--connect-timeout`, default 15 s), runs the command with stdio
passed through, forwards SIGTERM, SIGHUP, SIGQUIT, SIGUSR1 and SIGUSR2, and SIGINT when the
terminal did not send it (Ctrl-C reaches the command from the terminal directly; a SIGINT sent
to the `run` process by pid, such as an IDE's stop button, is forwarded), exits with the
command's status (128+N for signal N) and stops the agent. Without a command it writes `--env-file` and keeps the agent running in the
foreground until interrupted: an IDE run configuration loads the file (VS Code `envFile`, PyCharm)
and the application started there is bridged. `--detach` starts the agent in the background
instead (log in `<session>/agent.log`) and returns; `--stop` stops it.

| Option | Meaning |
|---|---|
| `--server HOST:PORT` | the server's agent port (a port-forward, a node port) |
| `--port SERVICE:LOCAL` | inbound mapping, repeatable |
| `--cidr CIDR` | cluster address ranges reached through the bridge (Service and Pod CIDRs) |
| `--session-dir DIR` | state, lock, control socket, log (default `./.mockyard/dev/<host>_<port>`) |
| `--env-file PATH` | write the environment below as `KEY=VALUE` lines |
| `--hide MODULES` | `MOCKYARD_DEV_HIDE`, default `uvloop`; `''` hides nothing |
| `--direct NAMES` | `MOCKYARD_DEV_DIRECT` |
| `--no-proxy-env` | do not set `HTTP_PROXY`, `HTTPS_PROXY` (and lower case) and `NO_PROXY` (`--proxy-env`, the default, is still accepted) |
| `--block-unknown-hosts` | refuse connections from this machine's network ([above](#blocking-the-laptops-network)) |
| `--token` | shared secret (default `$MOCKYARD_DEVBRIDGE_TOKEN`) |
| `--laptop-dns IP` | the laptop's DNS servers (default `/etc/resolv.conf`) |
| `--proxy-port`, `--udp-idle`, `--local-grace`, `--expose-observed`, `--connect-timeout` | as described above |

Its proxy port forwards into the cluster: it is not `mockyard serve exec`'s proxy port (that one
answers every name itself from a `serve all` on this machine). Mockyard never sets both. A
non-Python client in another shell reaches the emulators over HTTPS through it with `curl --proxy http://127.0.0.1:<proxy port> --cacert
<share>/ca/ca.pem https://ghes.acme.test/...` (the CONNECT tunnel is TLS end to end; the proxy
port is in `<session>/agent/agent-state.json` and in `grpc_proxy`).

`ALL_PROXY` is never set: requests and httpx fail on a SOCKS proxy without their SOCKS extras.

## Environment variables

| Variable | Set by | Meaning |
|---|---|---|
| `PYTHONPATH` | `run` | the preload directory first, then the previous value |
| `MOCKYARD_DEV_CONTROL` | `run` | the agent's control socket; the preload is inert without it |
| `MOCKYARD_DEV_HIDE` | `run` (`--hide`) | modules made unimportable; default `uvloop` |
| `MOCKYARD_DEV_DIRECT` | `run` (`--direct`) | names, `*.suffix` patterns, CIDRs kept on the laptop |
| `grpc_proxy` | `run` | `http://127.0.0.1:<proxy port>` for the gRPC C core |
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` (both cases) | `run`, unless `--no-proxy-env` | the proxy port for programs without the preload; loopback names |
| `MOCKYARD_DEV_PROXY` | `run`, unless the shell has a proxy of its own | the agent's proxy URL, which the Python process itself ignores |
| `MOCKYARD_DEV_BLOCK=1` | `run --block-unknown-hosts`, developer | refuse connections from the laptop's network |
| `MOCKYARD_DEV_VERBOSE=1` | developer | the preload logs each resolution and route |
| `MOCKYARD_DEV_NOTICED` | preload | notices already printed in this process tree |
| `MOCKYARD_DEVBRIDGE_TOKEN` | developer, Mockyard | default `--token` of agent and server |

## Server

```
python -m mockyard.devbridge.server [--port 7070] [--listen PORT ...] [--token T]
    [--grace 15] [--heartbeat 5] [--udp-idle 60]
```

One port for the agent; `GET /healthz` on the same port answers JSON (status, protocol, version,
connected agent, listening ports, counters) for a readiness probe. Stdout carries one JSON object
per line, `{"ts", "source": "devbridge-server", "kind", "data"}`, the shape of journal events:
`started`, `listening`, `listen_failed`, `agent_connected`, `agent_disconnected`,
`agent_replaced`, `agent_timeout`, `refused` (a version mismatch) and `stream` with `direction`,
`proto`, `peer`, `dest` or `port`, `address`, byte and datagram counts, `duration_ms`, `result`
and `error`. SIGTERM closes the listeners, tells the agent and exits 0 (`stopped`). A second agent
from another session is refused; the same session's agent replaces its previous connection at
once. `--hosts`, `--search`, `--ndots`, `--map-address`, `--refuse-unmapped` and `--dns-upstream`
emulate where the server runs (tests); a pod needs none of them.

## Wire protocol

Versioned (`MOCKYARD-DEVBRIDGE/1`): every connection starts with one request line, `<magic>/<n>
<json>`, answered by `OK <json>` or `ERR {"code", "message"}`. Operations: `ctrl` (control
connection: JSON lines `in`, `ping`/`pong`, `nak`, `listen`, `listen_result`, `bye`), `tcp`,
`udp` (frames `<u16 length><payload>`), `resolve`, `back` (the agent's data connection for an
inbound stream). The server accepts exactly its own protocol version and names both versions
otherwise. One TCP connection per stream: the transports (`kubectl port-forward`, a node port)
already multiplex connections, and TCP gives flow control, half-close and resets per stream.

## Limits

* **Refused shows as reset**: through a forwarder the application's `connect()` succeeds locally;
  a refused or unknown destination then appears as `ECONNRESET` on first use, not
  `ECONNREFUSED`. Retry logic keyed on "refused" behaves differently. The proxy port reports
  refusals properly (SOCKS5 reply 5, HTTP 502).
* **No pod identity** unless asked: no service-account token (`--service-account-token` writes
  one into the local copy of its folder, not at `/var/run/secrets/...`), the downward API
  answers with the bridge pod's values; in-cluster callers and NetworkPolicy see the bridge pod.
  Short names resolve with the bridge pod's search list (it runs in the application's
  namespace with its DNS settings).
* **Half-close is not carried** through `kubectl port-forward` (measured above): a client that
  shuts down its sending side and waits for the reply gets nothing.
* **The environment depends on this machine** while a workload is taken over: a sleeping laptop,
  a closed lid or a breakpoint stops that service for everyone (`status` says so; CI `yard`
  sessions refuse to run).
* **Python only**: the preload is Python's; other runtimes get the proxy variables, but an
  application in another language is not supported by `mockyard dev`.
  `uvloop` is hidden by default (above).
* **One workload at a time** is what is verified; two `mockyard dev` sessions for different
  Deployments use separate agents and port-forwards and are expected to work, untested.
* **Not verified**: Linux laptops, Docker, the legacy profile, an IDE debugger actually
  attached (a 60 s `time.sleep` in a handler stood in for a breakpoint).
* **Synthetic addresses**: names resolve to 198.18.0.0/15, not to cluster IPs, so
  `getpeername()` and logs show synthetic addresses; addresses obtained by explicit DNS queries
  are routed by the cluster CIDRs given to the agent. If the laptop's own network overlaps those
  CIDRs or 198.18.0.0/15, those addresses are unreachable locally while the bridge runs.
* **Not patched**: `sendmsg` with an address, `getnameinfo`/`gethostbyaddr` (reverse lookups of
  cluster addresses), direct `_socket` use, IPv6-only sockets (`IPV6_V6ONLY`) towards cluster
  destinations (the forwarders listen on IPv4 and are reached through v4-mapped addresses).
* **HTTP proxy, absolute-URI requests**: one request per proxied connection (`Connection: close`
  is added). CONNECT and the preload path are not affected.
* **dnspython short names**: see DNS above.

## Security

The server relays arbitrary TCP and UDP connections from inside the cluster, and accepts inbound
calls for the Service, on behalf of whoever can reach its agent port. `mockyard dev` reaches it
only through `kubectl port-forward` (authenticated by the kubeconfig) and gives every session a
random token (a Secret in the namespace, read by the bridge pod; kept 0600 on the laptop).
Run by hand, set `--token` / `MOCKYARD_DEVBRIDGE_TOKEN` when the port is reachable by others and
do not expose it on a shared network. The laptop process holds copies of the pod's Secrets for
the session (0600 files in a 0700 folder under the git-ignored `.mockyard/`, deleted on
restore). On the
laptop, the control socket is created with mode 0600 in the session directory; the proxy port and
forwarders listen on 127.0.0.1 only, so any local process can use them while the agent runs.
