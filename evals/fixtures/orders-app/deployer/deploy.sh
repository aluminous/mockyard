#!/bin/sh
# Rolls orders-api out to prod EU, then runs the smoke job against it.
set -eu
: "${KUBECONFIG:=/etc/deployer/kubeconfig}"
version="$1"
kubectl --context "${DEPLOY_CONTEXT:-prod-eu-1}" -n orders set image deployment/orders-api \
  api="registry.corp.example/orders/orders-api:${version}"
kubectl --context "${DEPLOY_CONTEXT:-prod-eu-1}" -n orders rollout status deployment/orders-api
kubectl --context "${SMOKE_CONTEXT:-prod-eu-1-smoke}" -n orders run smoke --rm -i --restart=Never \
  --image=docker.io/library/busybox:1.36 -- wget -qO- http://orders-api.orders.svc:8080/healthz
