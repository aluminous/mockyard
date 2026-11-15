// The scripted style (script path `ci/scripted.Jenkinsfile`): node/stage/sh and a library step.
@Library('example') _

node {
    def scmVars
    stage('Checkout') {
        scmVars = checkout scm
        echo "BRANCH=${scmVars.GIT_BRANCH} COMMIT=${scmVars.GIT_COMMIT}"
    }
    stage('Library step') {
        // vars/exampleGreeting.groovy in the shared library repository
        exampleGreeting(params.GREETING ?: 'hello')
    }
    stage('Internal service') {
        // The project mock `inventory`, by its production-like hostname.
        sh 'curl -fsS http://inventory.acme.test/items -o inventory.json'
        echo "INVENTORY=${readFile('inventory.json').trim()}"
    }
    stage('Archive') {
        writeFile file: 'build-info.txt', text: """branch=${scmVars.GIT_BRANCH}
commit=${scmVars.GIT_COMMIT}
greeting=${params.GREETING ?: 'hello'}
"""
        archiveArtifacts artifacts: 'build-info.txt,inventory.json', fingerprint: false
    }
}
