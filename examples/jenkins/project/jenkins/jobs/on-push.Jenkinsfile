// Started by the GHES App's push webhook (Generic Webhook Trigger: REF, REPOSITORY).
pipeline {
    agent any
    stages {
        stage('Report') {
            steps {
                echo "PUSHED ${env.REPOSITORY} ${env.REF}"
            }
        }
    }
}
