# release-api

The release backend: GHES App webhooks in, Spinnaker pipelines out, Argo Rollouts status read
from the target clusters through the kubeconfig in Secret `app/target-kubeconfig`.

Test environment: `mockyard.yaml` (hub + east). `mockyard up`, then merge a PR in
`acme/release-app` on the GHES emulator to release.
