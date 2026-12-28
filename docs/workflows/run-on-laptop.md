# Run the application on this machine

Use this when you want to debug your application (Python) from your IDE or shell while the
environment runs in the clusters: calls to its Service (webhooks from GHES and Spinnaker,
Argo Rollouts notifications from the targets, `yard.app` in tests) reach the process on this
machine, and its own calls keep using in-cluster names, with no change to its code or
configuration. One Deployment at a time.

You need: a running environment (`mockyard status` healthy), the Deployment's name and
namespace, and the command that starts your application here (the same one as in its pod).

## Steps

1. **Check the environment:** `mockyard status` exits 0. The Deployment must be a plain
   Deployment: one scaled by a HorizontalPodAutoscaler or used by an Argo Rollout
   (`workloadRef`) is refused.

2. **Run it under `mockyard dev`** (shell variant):

   ```sh
   mockyard dev release-api -n app -- python -m mockyard.standin -v
   ```

   Replace `release-api`, `app` and the command with yours; add `--cluster <key>` when the
   Deployment is not in the hub. About 3 s later it prints what it did:

   ```
   [mockyard dev] app/release-api (hub) is served from this laptop, taken over in 3.0s; inbound: release-api:8080, rollouts-sink:8080 -> 127.0.0.1:8080
   [mockyard dev] environment: 2 variables from the pod spec (+33 Service variables); paths rewritten to local copies: STANDIN_CONFIG, STANDIN_KUBE__KUBECONFIG
   [mockyard dev] stop: Ctrl-C (restores the Deployment); from another shell: mockyard dev release-api -n app --stop
   ```

   The process gets the pod's variables and copies of its mounted ConfigMaps and Secrets
   (the kubeconfig Secret byte for byte, context names included). Variables and command
   arguments that name a mounted path point at the local copy; the table it prints lists the
   rest. It calls `https://` names as in the pod: a `trust:` line names the CA variables
   (this machine's trust plus the environment CA; `mockyard docs tls#under-mockyard-dev`).
   Programs the application starts (`git`, `kubectl`, `curl`) reach the cluster through
   `HTTP_PROXY`/`HTTPS_PROXY`; `ssh` does not (use `https://` remotes). To refuse everything
   that would leave through this machine's network instead of the cluster, add
   `--block-unknown-hosts` (`mockyard docs dev-bridge#blocking-the-laptops-network`).
   If the application listens on another port than its pod, map it:
   `--port 8080:8081` (Service port 8080 to local port 8081).

3. **IDE variant:** start the session without a command and let it write the environment:

   ```sh
   mockyard dev release-api -n app --env-file .mockyard/release-api.env
   ```

   Point the IDE's run configuration at that file (VS Code `"envFile"`, PyCharm "Paths to
   .env files", IntelliJ EnvFile) and start the application there, under the debugger. The
   file is mode 0600 (it holds the pod's Secrets) and is removed when the session ends; keep
   the terminal open while you debug.

4. **Use the environment as usual:** merge a PR in GHES, run the tests (`yard`), call the
   Service. While it runs, `mockyard status` prints a `WARN` line
   `app/release-api is served from this laptop by mockyard dev (pid ...)`. Breakpoints stop
   the whole process: callers with short timeouts (Spinnaker's webhook stage: 20 s at timing
   scale 1, 4 s in the reference scenario's scale 0.2) fail while you are stopped. Before a
   debugging session, raise the two settings yourself and put them back afterwards (nothing
   changes them for you): `timing: {webhook_read_timeout: 600}` in `config/spinnaker/spinnaker.yaml`
   (the webhook stage and Echo deliveries; multiplied by `timing.scale`) and
   `webhook_timeout: 600` in `config/ghes.yaml` (GHES webhook deliveries, 10 s by default).
   A test's own HTTP timeouts are the test's
   (`mockyard docs dev-bridge#breakpoints-and-timeouts`).

5. **Stop:** Ctrl-C (or the IDE's stop, then Ctrl-C in the `mockyard dev` terminal). The
   Deployment is scaled back, waited for until Ready, and the bridge pod is removed:
   `restored app/release-api: 1 replica(s) Ready in 2.2s`. From another shell, or after a
   crash: `mockyard dev release-api -n app --stop`.

## When it goes wrong

| You see | Do |
|---|---|
| `status`: `... is taken over by mockyard dev, pid N ... is no longer running: stale: run ...` | run the command it names; `mockyard up` and `mockyard wire` also restore it |
| `127.0.0.1:8080 is already in use on this machine (pid N, ...)` | stop that program, or `--port 8080:<free port>` and start your application there |
| `[mockyard-dev] aiodns is imported: it resolves names with c-ares ...` | run with `--hide uvloop,aiodns` (the line names the setting) |
| `<host> is not in the cluster: blocked by --block-unknown-hosts` | the cluster does not know that host; allow it with `--direct <host>` |
| `inbound call refused: nothing listens on 127.0.0.1:8080` | your application is not listening (yet), or on another port: `--port` |
| `CERTIFICATE_VERIFY_FAILED` / `unable to get local issuer certificate` from the process | a client that reads none of the `trust:` variables (Java: none; Go on macOS: the keychain); give it `<share>/ca/ca.pem` its own way (`mockyard docs tls#clients`) |
| `the port-forward to the bridge pod dropped and was restarted` | nothing; the agent reconnects by itself (calls during the gap wait up to 15 s) |

More: `mockyard docs workflows/troubleshoot#mockyard-dev`.

## Done when

```sh
mockyard dev --status      # while it runs: "app/release-api is served from this laptop ..."
```

and a call to the Service reaches your process (its log shows it); after Ctrl-C,
`mockyard dev --status` prints `no workload is taken over by mockyard dev` and
`mockyard status` exits 0 with `environment <name>: healthy`.
