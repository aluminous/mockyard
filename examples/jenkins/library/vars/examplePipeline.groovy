// Entrypoint of the shared library `example`, shaped like the owner's: the application's
// Jenkinsfile is two lines,
//     @Library('example') _
//     examplePipeline(service: 'app', greeting: 'hello')
// and everything else is this declarative pipeline.
def call(Map config = [:]) {
    def service = config.service ?: 'app'
    pipeline {
        agent any
        options {
            timestamps()
            ansiColor('xterm')
        }
        parameters {
            string(name: 'GREETING', defaultValue: config.greeting ?: 'hello',
                   description: 'Printed by the library')
        }
        stages {
            stage('Checkout') {
                steps {
                    script {
                        def scmVars = checkout scm
                        env.APP_BRANCH = scmVars.GIT_BRANCH
                        env.APP_COMMIT = scmVars.GIT_COMMIT
                    }
                    echo "BRANCH=${env.APP_BRANCH} COMMIT=${env.APP_COMMIT}"
                }
            }
            stage('Internal service') {
                steps {
                    script {
                        // The project mock `inventory`, by its production-like hostname.
                        def resp = httpRequest(url: "http://inventory.acme.test/items?service=${service}",
                                               validResponseCodes: '200')
                        def body = readJSON(text: resp.content)
                        echo "EXAMPLE_LIBRARY says ${params.GREETING}; inventory has ${body.items.size()} items"
                        writeJSON(file: 'inventory.json', json: body)
                    }
                }
            }
            stage('Test') {
                steps {
                    writeFile file: 'reports/TEST-example.xml', text: """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="example" tests="2" failures="0" errors="0" skipped="0" time="0.01">
  <testcase classname="example.Inventory" name="has_items" time="0.005"/>
  <testcase classname="example.Inventory" name="greets" time="0.005"/>
</testsuite>
"""
                    junit 'reports/*.xml'
                }
            }
            stage('Archive') {
                steps {
                    writeFile file: 'build-info.txt',
                              text: "branch=${env.APP_BRANCH}\ncommit=${env.APP_COMMIT}\ngreeting=${params.GREETING}\nservice=${service}\n"
                    archiveArtifacts artifacts: 'build-info.txt,inventory.json', fingerprint: false
                }
            }
        }
        post {
            always {
                // The owner's fallback when the original agent is offline. The harness has only
                // the built-in node, which the topology labels `jenkins-slave`
                // (`jenkins: {labels: [jenkins-slave]}`). (Declarative needs the label: a bare
                // `node { }` fails to compile with 'Missing required parameter: "label"'.)
                node('jenkins-slave') {
                    echo 'POST_NODE ran'
                }
                cleanWs()
            }
        }
    }
}
