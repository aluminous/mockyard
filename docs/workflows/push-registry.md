# Push images to a registry in the environment

Use this when something under test **pushes** an image (a Jenkins pipeline or your application
building and publishing one) and the test checks what was pushed. The environment's own
registry proxy is read-only and only serves declared images to the nodes
([Images and the registry proxy](../topology.md#images-and-the-registry-proxy)), so a push
needs a registry of its own: a plain `registry` Deployment in the hub, which the pushing pod
reaches by its Service name.

It is a push target and a place to read back from. The nodes never pull from it: to **run**
an image you build, use [`mockyard docs workflows/local-image`](local-image.md).

## Steps

1. **Add the manifest** next to the topology, for example `setup/registry.yaml`:

   ```yaml
   apiVersion: v1
   kind: Namespace
   metadata: {name: ci}
   ---
   apiVersion: apps/v1
   kind: Deployment
   metadata: {name: registry, namespace: ci}
   spec:
     replicas: 1
     selector: {matchLabels: {app: registry}}
     template:
       metadata: {labels: {app: registry}}
       spec:
         containers:
           - name: registry
             image: docker.io/library/registry:2.8.3
             ports: [{containerPort: 5000}]
             env:
               - {name: REGISTRY_STORAGE_DELETE_ENABLED, value: "true"}
             readinessProbe: {httpGet: {path: /v2/, port: 5000}}
             volumeMounts: [{name: data, mountPath: /var/lib/registry}]
         volumes: [{name: data, emptyDir: {}}]
   ---
   apiVersion: v1
   kind: Service
   metadata: {name: registry, namespace: ci}
   spec:
     selector: {app: registry}
     ports: [{port: 5000, targetPort: 5000}]
   ```

2. **Declare it** in `mockyard.yaml`: the image (every image a pod runs must be declared) and
   the manifest under `hub_setup`:

   ```yaml
   images:
     - {ref: docker.io/library/registry:2.8.3, roles: [hub]}
   hub_setup:
     - setup/registry.yaml
   ```

   `mockyard topology check`, then `mockyard lock update` if the project has a lock, then
   `mockyard up`.

3. **Push to it** from a pod in the hub at `registry.ci.svc.cluster.local:5000`. It speaks
   plain HTTP, so the pushing tool must be told so:

   | Tool | Flag |
   |---|---|
   | `crane push`, `crane copy` | `--insecure` |
   | `skopeo copy` | `--dest-tls-verify=false` |
   | `buildah push`, `podman push` | `--tls-verify=false` |
   | kaniko | `--insecure` (and `--insecure-pull` to read back) |
   | Docker daemon | `insecure-registries` in its `daemon.json` |

   Make the registry host a setting of the pipeline or application, so the test passes the
   in-environment name and production keeps its own. The tool's own image must be declared
   under `images:` like any other.

4. **Check what was pushed** from a test, through the API server's Service proxy (no
   port-forward, no extra tool):

   ```python
   import json

   def tags(yard, repo):
       raw = yard.cluster("hub").kubectl(
           "get", "--raw",
           f"/api/v1/namespaces/ci/services/http:registry:5000/proxy/v2/{repo}/tags/list")
       return json.loads(raw).get("tags") or []

   def test_pipeline_pushes_the_release_image(yard):
       repo = "team/" + yard.unique_name("app")     # one repository per test
       ...                                          # run the pipeline with that repository
       assert "1.2.3" in tags(yard, repo)
   ```

   `/v2/_catalog` lists the repositories the same way. To read a manifest or a layer (they
   need an `Accept` header), forward the port and use your own client:
   `mockyard kubectl hub -- port-forward -n ci svc/registry 5000:5000`.

5. **Keep tests apart.** `yard.reset()` does not touch this registry. Either give every test
   its own repository name (`yard.unique_name`, above), or empty it in a fixture: the data is
   an `emptyDir`, so `rollout restart deployment/registry -n ci` followed by
   `rollout status deployment/registry -n ci` (both through `yard.cluster("hub").kubectl`)
   starts it empty in a few seconds.

## Limits

- **Nodes do not pull from it.** Every node asks only the registry proxy, so a pod whose
  image names this registry stays in `ImagePullBackOff` and `mockyard status` reports an
  undeclared image.
- **Hub only.** A pod in a target cluster cannot resolve the Service. Publish it with
  `expose` ([Exposed hub services](../topology.md#exposed-hub-services)) if a target must
  push.
- **No TLS, no authentication.** For a pusher that insists on HTTPS, serve the registry with
  a certificate of your own and have the pusher trust it; Mockyard does not issue one.

## Done when

- `mockyard status` is healthy and `deployment/registry` in `ci` is ready.
- The pipeline or application under test pushes without an error.
- The test reads the pushed tag back through `tags/list`.
