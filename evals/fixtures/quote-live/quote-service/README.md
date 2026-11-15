# quote-service

Prices basket lines: `GET /quote?sku=A100&qty=12`.

Local image: `localhost/@PREFIX@-quote-service:dev`, built from the Dockerfile here
(`podman build -t localhost/@PREFIX@-quote-service:dev .`). The test environment is
`mockyard.yaml`; the service's manifest is `k8s/quote.yaml` (namespace `shop`).
