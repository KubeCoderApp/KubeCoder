library identifier: 'JenkinsPipelineUtils', changelog: false

podTemplate(inheritFrom: 'jenkins-agent kaniko', containers: [
    containerTemplates.k8s('k8s'),
    containerTemplate(name: 'python', image: 'registry:5000/python', command: 'cat', ttyEnabled: true),
]) {
    node(POD_LABEL) {
        stage('Cloning repo') {
            checkout scm
        }

        stage('Validate (lint + tests)') {
            container('python') {
                // --all-packages: the workspace root is package=false, so a plain
                // `uv sync` installs only the root dev group (pytest/ruff) and NOT the
                // members or their deps. --no-sync on `uv run` keeps that full env
                // (a re-sync would prune back to the root env).
                sh 'uv sync --all-packages --frozen'
                sh 'uv run --no-sync ruff check .'
                sh 'uv run --no-sync pytest'
            }
        }

        stage('Build kubecoder-controller') {
            container('kaniko') {
                helmCharts.kaniko("controller/Dockerfile", ".", [
                    "registry:5000/kubecoder-controller:${currentBuild.number}",
                    "registry:5000/kubecoder-controller:latest",
                ])
            }
        }

        stage('Build kubecoder-worker') {
            container('kaniko') {
                helmCharts.kaniko("worker/Dockerfile", ".", [
                    "registry:5000/kubecoder-worker:${currentBuild.number}",
                    "registry:5000/kubecoder-worker:latest",
                ])
            }
        }

        stage('Build kubecoder-bot') {
            container('kaniko') {
                helmCharts.kaniko("bot/Dockerfile", ".", [
                    "registry:5000/kubecoder-bot:${currentBuild.number}",
                    "registry:5000/kubecoder-bot:latest",
                ])
            }
        }

        // Deployment is intentionally NOT triggered here. The kubecoder chart lives in
        // HelmCharts and is deployed explicitly (`poetry run deploy prd/kubecoder`) /
        // by the HelmCharts target-state pipeline on image-digest change — keeping deploys
        // an explicit, gated step. (Flagged: add cicd.helmDeploy() for push-to-deploy.)
    }
}
