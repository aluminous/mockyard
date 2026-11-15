#!/bin/sh
# Rolls one service out to both production clusters. KUBECONFIG comes from the mounted
# secret deployer-kubeconfig (key: config).
set -eu
service="$1"; version="$2"
for ctx in prod-east prod-west; do
  kubectl --context "$ctx" -n payments set image "deployment/$service" "app=registry.payments.test/$service:$version"
  curl -fsS -X POST "http://releases.payments.test:30080/releases" -d "{\"service\":\"$service\",\"version\":\"$version\",\"context\":\"$ctx\"}"
done
