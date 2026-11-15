// A Jenkinsfile that fails on purpose (script path `ci/fail.Jenkinsfile`).
node {
    stage('Fail') {
        echo 'about to fail on purpose'
        error 'DELIBERATE_FAILURE'
    }
}
