# billing-platform

Test environment for the billing services (Mockyard). Two clusters: `hub` (the invoice worker)
and `east` (the ledger probe).

    mockyard up                                            # once
    mockyard kubectl hub -- apply -f k8s/invoice-worker.yaml
    mockyard status
