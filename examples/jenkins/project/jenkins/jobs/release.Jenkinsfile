// The release job of the project example: typed parameters, a credential from Configuration
// as Code, a global env var, lockable resources, an input only alice may answer.
pipeline {
    agent any
    options {
        lock(resource: 'deploy-staging')
        timestamps()
    }
    stages {
        stage('Plan') {
            steps {
                echo "PLAN dry=${params.DRY_RUN} (${params.DRY_RUN instanceof Boolean ? 'boolean' : 'string'}) bump=${params.BUMP}"
            }
        }
        stage('Credentials') {
            steps {
                withCredentials([string(credentialsId: 'release-token', variable: 'T')]) {
                    sh 'test "$T" = rel-token-for-tests && echo TOKEN_OK'
                }
                echo "GHES_API=${env.GHES_API} DEPLOY_TARGET=${env.DEPLOY_TARGET}"
            }
        }
        stage('Approve') {
            when {
                beforeInput true             // else the input is asked before `when` runs
                expression { !params.DRY_RUN }
            }
            input {
                message 'Deploy to staging?'
                id 'Deploy'
                submitter 'alice'
                parameters { string(name: 'TICKET', defaultValue: '', description: 'change ticket') }
            }
            steps {
                echo "APPROVED ticket=${TICKET}"
            }
        }
        stage('Deploy') {
            when { expression { !params.DRY_RUN } }
            steps {
                lock('deploy-production') {
                    echo 'DEPLOYED under lock'
                }
            }
        }
    }
}
