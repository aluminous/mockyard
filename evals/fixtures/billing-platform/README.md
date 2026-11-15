# billing-platform

billing-api and its workers, plus the Mockyard environment we test them in (`mockyard.yaml`).
`k8s/` is what runs in the hub (`hub_setup`), `setup/` what every prod cluster gets
(`target_setup`), `mocks/` the Mockyard mocks of internal services we call.

`diagnostics/` holds what I pasted from my terminal after the last `mockyard up` (status, doctor,
events, a pod description, the emulator log).
