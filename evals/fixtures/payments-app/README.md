# payments-app

The payments release tooling. `deployer/` runs in our tooling cluster and rolls the payments
services out to the production clusters (`prod-east`, `prod-west`) with `kubectl --context`.
`k8s/` holds its manifests; `mocks/` holds Mockyard mocks of internal services we call.
