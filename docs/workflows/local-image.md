# Run a locally built image

Use this when you build your application's image yourself (`podman build -t ...` from a
Dockerfile) and want the environment to run that build: rebuild, restart the workload, the new
build runs. No load step: the environment's registry proxy serves the image straight from the
local image store. Manifests may keep a production registry name. One service at a time.

You need: a running or startable environment (`mockyard.yaml`), the Dockerfile, and the
workload's manifest (a Deployment, StatefulSet or DaemonSet).

## Steps

1. **Build the image** under a local name with a tag. Base it on an image you already have
   locally, or let the build pull its base once (that happens on the host, not in the nodes):

   ```sh
   podman build -t localhost/app:dev .
   ```

2. **Declare it** under `images:` in `mockyard.yaml`, either under the same name the pods use,
   or mapped from the production name the manifests use:

   ```yaml
   images:
     - {ref: localhost/app:dev, local: true}                          # pods use localhost/app:dev
     - {ref: registry.corp.example/team/app:1.2.3, local: localhost/app:dev}  # pods keep this name
   ```

   Add `roles: [hub]` or `clusters: [<key>]` to limit where it may run. Local images are never
   locked or bundled; `up --offline` and `bundle export` say so and work as long as the local
   store has them.

3. **Apply:** `mockyard up` (on a running environment it restarts the registry proxy with
   access to the local store). It fails with `local image localhost/app:dev is not in the
   podman image store` and the `podman build -t` hint when step 1 is missing.

4. **Deploy** the workload with the `ref` as its image. With `imagePullPolicy: Always` every
   restart asks for the current build:

   ```yaml
   containers:
     - name: app
       image: registry.corp.example/team/app:1.2.3
       imagePullPolicy: Always
   ```

5. **The loop:** rebuild, then either

   ```sh
   podman build -t localhost/app:dev .
   mockyard reload app -n <namespace>           # or deployment/app, statefulset/db; --cluster <key>
   ```

   `reload` asks the registry proxy for the digest of the current build, sets the container's
   image to `<name>@sha256:<digest>` when it changed (a rollout, whatever the pull policy) or
   restarts the workload when it did not, waits until it is rolled out, and prints what changed
   and the time. Or, with `imagePullPolicy: Always`, the plain way:

   ```sh
   mockyard kubectl <cluster> -- rollout restart deployment/app -n <namespace>
   ```

   With `imagePullPolicy: IfNotPresent` and a tag that moves (`:dev`), a restart keeps running
   the old build: the node already has that tag and does not ask again. Use `mockyard reload`
   (it pins the digest) or `Always`. After `reload` the workload names a digest; applying the
   manifest again puts the tag back, which is fine.

6. **Check:** `mockyard status`. A pod asking for an image that is not declared shows up as
   `images: pod <ns>/<pod> asked for image <ref>, which is not declared: add it under images:
   in mockyard.yaml`; it clears once that pod is gone.

## Notes

- The first pull after a rebuild exports the whole image from the store (about 1 s per 300 MB);
  an unchanged image costs one inspect (a few milliseconds). The proxy keeps the three most
  recent builds per local name.
- Security: with local images declared, the proxy container gets the runtime API socket (root
  in the Podman machine); it only reads images through it and is reachable only from the
  environment's network (`mockyard docs topology#the-registry-proxy`).
- Docker is supported by analogy with its API, not tested.

## Done when

```sh
mockyard reload app -n <namespace>    # exit 0: "... new build rolled out, Ready in <s>s"
mockyard status                       # exit 0: environment <name>: healthy
```

and the workload runs the build you just made (for example, its version endpoint or log line
shows the change).
