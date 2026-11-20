// Job DSL seed (docs/jenkins.md, "Job DSL"). Mockyard runs every jobs/*.groovy when Jenkins
// starts and after every reset, so these jobs survive both (their builds do not). Environment
// variables are script variables: MOCKYARD_GHES_URL is the GHES emulator's in-cluster URL.

folder('project') {
    description('Jobs declared by examples/jenkins/project/jenkins/jobs/project.groovy')
}

// Typed parameters on the job itself, so the very first build (API, webhook) has them.
pipelineJob('project/release') {
    parameters {
        booleanParam('DRY_RUN', false, 'compute everything, change nothing')
        choiceParam('BUMP', ['auto', 'patch', 'minor', 'major'], 'version bump')
        stringParam('VERSION', '', 'explicit version')
    }
    definition {
        cps {
            sandbox(true)
            script(readFileFromWorkspace('jobs/release.Jenkinsfile'))
        }
    }
}

// Built by a GHES App webhook through the Generic Webhook Trigger plugin (added per project).
pipelineJob('project/on-push') {
    properties {
        pipelineTriggers {
            triggers {
                genericTrigger {
                    genericVariables {
                        genericVariable { key('REF'); value('$.ref') }
                        genericVariable { key('REPOSITORY'); value('$.repository.full_name') }
                    }
                    token('project-push')
                    causeString('push to $REPOSITORY $REF')
                    printContributedVariables(false)
                    printPostContent(false)
                    silentResponse(false)
                    regexpFilterText('$REPOSITORY')
                    regexpFilterExpression('^acme/app$')
                }
            }
        }
    }
    definition {
        cps {
            sandbox(true)
            script(readFileFromWorkspace('jobs/on-push.Jenkinsfile'))
        }
    }
}

// Multibranch with the plain Git branch source against the GHES emulator (branches only).
multibranchPipelineJob('project/app') {
    branchSources {
        git {
            id('acme-app')
            remote("${MOCKYARD_GHES_URL}/acme/app.git")
            credentialsId('ghes-ci')
        }
    }
    orphanedItemStrategy { discardOldItems { numToKeep(5) } }
}
