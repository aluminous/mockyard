# acme/jenkins-library (example)

A Jenkins global shared library; configure it with
`yard.jenkins.configure_library("example", "acme/jenkins-library")`.

- `vars/examplePipeline.groovy`: the entrypoint, a declarative pipeline (the application's
  `Jenkinsfile` is two lines that call it).
- `vars/exampleGreeting.groovy`: a plain step for the scripted fixture
  (`app/ci/scripted.Jenkinsfile`).
