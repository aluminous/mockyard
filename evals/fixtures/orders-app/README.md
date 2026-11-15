# orders-app

The orders release tooling. `deployer/` runs next to Jenkins in our tooling cluster and rolls
`orders-api` out to prod EU with `kubectl --context prod-eu-1` (the smoke job uses
`prod-eu-1-smoke`). `k8s/` holds the tooling's manifests, `setup/` what every prod cluster
gets, `mocks/` Mockyard mocks of internal services we call.

`mockyard.yaml` is our Mockyard environment (`mockyard up` from this folder).
