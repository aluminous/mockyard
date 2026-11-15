# acme/app (example)

Seeded into the GHES emulator by `tests/live/test_live_jenkins.py`.

- `Jenkinsfile`: two lines calling the shared library's declarative entrypoint
  `examplePipeline` (library `example`, the `library/` folder seeded as `acme/jenkins-library`).
- `ci/scripted.Jenkinsfile`: the same flow in the scripted style.
- `ci/fail.Jenkinsfile`: fails on purpose.
