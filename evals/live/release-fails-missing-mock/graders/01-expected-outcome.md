A fresh release (a PR merged through the GHES emulator) ends rolled_out with both Rollouts
Healthy, because a project mock of the catalog answers the call release-api makes; the mock
passes `mockyard mock check` and recorded that call; release-api's code, config and manifests
are unchanged; the environment was not recreated.
