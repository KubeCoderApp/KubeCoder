// Lints and tests KubeCoder, validates its generated contracts and CLI reference, and builds its
// nine images. It pins eight of them into KubeCoderDeploy's main, which Argo CD syncs to
// kubecoder-dev. The prd pins it writes there take effect when KubeCoder/Promote-PRD advances prd.
//
// Controller config:
//   - Job: KubeCoder/Build-Main
//   - SCM: pvginkel/KubeCoder, branch main
//   - Script Path: Jenkinsfile

library identifier: 'JenkinsPipelineUtils', changelog: false

pipeline {
    agent {
        kubernetes {
            inheritFrom 'jenkins-agent kaniko'
            yamlMergeStrategy merge()
            yaml podYaml(templates: ['k8s', 'modern-app-toolchain'], images: [
                // The golang container runs `go test -race ./...` over the whole worker module, four
                // of whose packages spawn real tmux servers concurrently (slice 175, #683). It runs
                // the same image the local `go` sidecar runs (.kubecoder/config.yaml, `- use: go`),
                // so the suite drives the same tmux in both places and a CI-only failure is
                // reproducible locally rather than only arguable. The image floats on `:latest`, as
                // the sidecar's does, so the `Always` pull podYaml gives every container is
                // load-bearing: under IfNotPresent a node's cached layer silently reopens that gap.
                //
                // Its share is declared here rather than inherited from the `jenkins-agent kaniko`
                // pod template, which lives outside this repo. `go test`'s default -p is the go
                // command's OWN GOMAXPROCS, and this image's go command derives that from this
                // container's cgroup CPU limit — so the limit, not the node's core count, is what
                // bounds how many test binaries run at once. worker/go.mod's `go 1.26` does the same
                // for each test binary's own P count.
                [image: 'registry:5000/kube-coder-go-toolchain:latest', name: 'golang',
                    resources: [requests: [cpu: '2'], limits: [cpu: '4', memory: '4Gi']]],
                [image: 'node:24-bookworm', name: 'node'],
            ])
        }
    }

    options {
        disableConcurrentBuilds(abortPrevious: true)
        skipDefaultCheckout()
        timeout(time: 60, unit: 'MINUTES')
        timestamps()
    }

    triggers {
        githubPush()
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }

        // Contracts drift gate (slice 001, D067): the committed worker Go contracts package
        // (schema + golden fixtures + generated .go) is a derived projection of the Python
        // kubecoder_contracts, as are the committed TypeScript declarations the same emitter run
        // writes into each of its two consumers, vscode-extension/contracts/ and
        // vscode-desktop/contracts/ (slice 186, slice 181). Re-emit the Python artifacts in place,
        // then re-run the pinned Go generator TO A TEMP PATH and diff it
        // against the committed contracts_gen.go — the committed file is never overwritten, so
        // nothing needs staging and `diff`'s exit code is the whole signal (#421). Composing the two
        // steps is what makes this transitive: the Go generator reads the freshly emitted schema, so
        // a Python model change whose contracts_gen.go was not regenerated fails here.
        //
        // The Python half's own drift (schema, golden fixtures, TypeScript declarations) is caught
        // in the `Test root` stage below by tools/contracts_codegen/tests/test_contracts_drift_mirror.py,
        // which emits into a tmpdir and reports changed, missing and surplus files, a committed
        // fixture the emitter no longer writes among them. That local mirror is also what makes this
        // gate reproducible outside CI: the same temp-path diff runs as the worker's second `test:`
        // step in .kubecoder/project.yaml.
        //
        // It runs alone, ahead of the lanes below, because the emitter rewrites in place files that
        // all three lanes read: the Python drift mirror, the Go contracts package and both
        // extensions' compiles.
        //
        // Any drift fails the build before the images are built.
        stage('Validate contracts') {
            steps {
                container('modern-app-toolchain') {
                    // --all-packages: the workspace root is package=false, so a plain
                    // `uv sync` installs only the root dev group (pytest/ruff) and NOT the
                    // members or their deps. --no-sync on `uv run` keeps that full env
                    // (a re-sync would prune back to the root env).
                    sh 'uv sync --all-packages --frozen'
                    sh 'uv run --no-sync python -m tools.contracts_codegen'
                    // The TypeScript half of the same gate (slice 186, slice 181): compile the
                    // just-emitted declarations with `tsc --noEmit` in BOTH consumers, so regeneration
                    // and compile-proof go red together, before any image is built. Each subproject
                    // has its own lockfile and its own node_modules and shares neither. The two
                    // `npm ci` runs are also what put `tsc` in the pod workspace for the
                    // `Test vscode-extension` and `Test vscode-desktop` stages, whose `npm test`
                    // compiles before it tests and installs nothing of its own — so this stage has to
                    // keep running first. The packaging stages, `Build extension.vsix` and
                    // `Build kubecoder-desktop.vsix`, run an `npm ci` of their own
                    // (worker/scripts/package-extension.sh, vscode-desktop/scripts/package-extension.sh):
                    // the install this stage provides is what the suites run on, not what the
                    // packaging does.
                    sh 'npm --prefix vscode-extension ci'
                    sh 'npm --prefix vscode-extension run typecheck'
                    sh 'npm --prefix vscode-desktop ci'
                    sh 'npm --prefix vscode-desktop run typecheck'
                }
                container('golang') {
                    dir('worker') {
                        sh 'go install github.com/atombender/go-jsonschema@v0.22.0'
                        sh '''
                            tmp=$(mktemp -d)
                            $(go env GOPATH)/bin/go-jsonschema --only-models --tags json -p contracts \
                                -o "$tmp/contracts_gen.go" internal/contracts/contracts.schema.json
                            diff -u internal/contracts/contracts_gen.go "$tmp/contracts_gen.go"
                        '''
                        // Belt-and-braces alongside the diff: a future generator producing non-gofmt or
                        // vet-dirty output fails here with a clear message. These run against the
                        // committed (now untouched) tree, which the diff above just proved is
                        // byte-identical to what the generator emits. (gofmt -l lists offending files →
                        // must be empty.)
                        sh 'test -z "$(gofmt -l internal/contracts)"'
                        // Scoped to the contracts package only: `Lint (worker)` and `Test worker` run
                        // the full-module vet and test, so scoping here keeps each running once per build.
                        // This scope still covers the round-trip wire-fidelity test
                        // (internal/contracts/contracts_roundtrip_test.go).
                        sh 'go vet ./internal/contracts/...'
                        sh 'go test ./internal/contracts/...'
                    }
                }
            }
        }

        // Past `Validate contracts`, the gates run as three lanes at once, one per toolchain
        // container: the Python workspace, the Go worker module and the two VS Code extensions.
        // That is safe because no lane reads a file another lane writes; the one tree they all
        // read, the contracts the emitter rewrites in place, is settled before they start. Within a
        // lane, the stages keep the order their own comments give. There is no failFast: a red lane
        // lets the other two finish, so one build reports every gate.
        stage('Check components') {
            parallel {
                stage('Check Python workspace') {
                    stages {
                        stage('Lint (Python)') {
                            steps {
                                container('modern-app-toolchain') {
                                    sh 'uv run --no-sync ruff check .'
                                    sh 'uv run --no-sync ruff format --check .'
                                }
                            }
                        }

                        stage('Test root') {
                            steps {
                                container('modern-app-toolchain') {
                                    // Four pytest-xdist workers: past four the suite gains
                                    // little, and each worker takes a core from the node this
                                    // pod shares with the worker lane's `go test -race` and with
                                    // other builds.
                                    sh 'uv run --no-sync pytest -n 4'
                                }
                            }
                        }
                    }
                }

                // GOFLAGS=-buildvcs=false for every stage of this lane: the workspace is owned by a
                // different uid than the build user, so git refuses it (dubious ownership) and a Go
                // build that stamps VCS information, as `go build` of the cmd/worker main package
                // does, fails.
                stage('Check worker') {
                    environment {
                        GOFLAGS = '-buildvcs=false'
                    }
                    stages {
                        stage('Lint (worker)') {
                            steps {
                                container('golang') {
                                    dir('worker') {
                                        // gofmt -l lists offending files, so its output must be empty.
                                        sh 'test -z "$(gofmt -l .)"'
                                        sh 'go vet ./...'
                                    }
                                }
                            }
                        }

                        // The whole worker module, not just the contracts package `Validate
                        // contracts` checks, must build before its image is built. With several
                        // packages, `go build ./...` keeps nothing it builds: the kubecoder-worker
                        // image builds the shipped binary.
                        stage('Build worker') {
                            steps {
                                container('golang') {
                                    dir('worker') {
                                        sh 'go build ./...'
                                    }
                                }
                            }
                        }

                        // The suite runs under -race (R-049): packages across the worker carry
                        // tests written to be run that way — the setup state machine, the
                        // notify/opensession hubs, the session manager's TestStateMachineRaceFree,
                        // the cwds cache — and without the flag their race assertions are compiled
                        // but never actually checked. Measured cost is ~3s on the full module, so
                        // this buys real coverage for noise. -race needs cgo, whose C compiler the
                        // toolchain image supplies (build-essential + pkg-config); it applies to
                        // the TEST build only and does not touch the shipped binary, which the
                        // worker image still builds CGO_ENABLED=0 (D121).
                        stage('Test worker') {
                            steps {
                                container('golang') {
                                    // tmux is a TEST dependency of this stage (slice 093): the
                                    // session and setup packages drive a real tmux binary and carry
                                    // no skip guard. The toolchain image carries it, so this stage
                                    // installs nothing — and because that is the image the local
                                    // `go` sidecar runs too, the version the real-tmux suite's
                                    // timing guards in worker/internal/tmuxtest are written against
                                    // is the one it gets here (slice 175, #683). This line records
                                    // that version in the build log, where a version bump in the
                                    // shared image shows up as itself rather than as a flake.
                                    sh 'tmux -V'
                                    dir('worker') {
                                        sh 'go test -race ./...'
                                    }
                                }
                            }
                        }

                        // The manual's `kc` reference (manual/docs/reference/cli/, slice 084) is
                        // GENERATED — one page per cobra command, each the command's own --help
                        // output captured verbatim. Regenerate it in place, then STAGE and diff —
                        // unlike `Validate contracts`, which diffs a temp path and stages nothing
                        // (#421). Staging (`git add -A` + `git diff --cached`) is load-bearing
                        // here, because a plain `git diff` ignores untracked files and a NEW
                        // command's page the author forgot to commit would slip through. It runs
                        // AFTER `Test worker` (the same `go test` binary regenerates the pages, so
                        // a broken tree fails there first with a better message) and BEFORE the
                        // image builds — the kubecoder-manual image bakes these pages, so a stale
                        // one must fail the build before it is baked.
                        stage('Validate CLI reference') {
                            steps {
                                container('golang') {
                                    dir('worker') {
                                        sh 'go test ./cmd/worker -run TestCLIReference -update'
                                    }
                                }
                                sh 'git add -A -- manual/docs/reference/cli'
                                sh 'git diff --cached --exit-code -- manual/docs/reference/cli'
                            }
                        }
                    }
                }

                stage('Check VS Code extensions') {
                    stages {
                        // The extension's own suite gates the packaging (BLD-01), and what it gates
                        // is the shipped artifact: `npm test` runs `pretest` → `tsc -p .`, then
                        // `node --test out/test/*.test.js` over the same compiled tree
                        // package.json's `main` names and the vsix carries. It runs BEFORE `Build
                        // extension.vsix`, so a compile error or a red test fails without first
                        // paying for the packaging script's own npm ci. The suite is not
                        // install-free: `tsc` comes from the npm ci `Validate contracts` ran into
                        // this pod workspace, which every container in the pod shares.
                        stage('Test vscode-extension') {
                            steps {
                                container('node') {
                                    sh 'npm --prefix vscode-extension test'
                                }
                            }
                        }

                        // Package the VS Code session-restore extension (slice 034 / D121, BLD-01)
                        // BEFORE the kaniko vsix-image build — the scratch
                        // vscode-extension/Dockerfile COPYs worker/build/extension.vsix to the root
                        // of its own ship image (it is shipped as a plain image file, NOT
                        // Go-embedded; the worker locates it at runtime relative to its own
                        // executable and gates --install-extension on its existence).
                        // worker/scripts/package-extension.sh is the single source (the same
                        // command run locally); CI stamps the version from the build number so
                        // every image carries a distinct, upgrade-triggering VSIX, while a fixed
                        // version per image keeps repeat installs a no-op (WK-06). The staged vsix
                        // is gitignored but rides into the kaniko context (working tree, not git
                        // archive; not excluded by .dockerignore). Hard-fail if no non-empty vsix
                        // is produced, so the image COPY never ships an empty extension.
                        stage('Build extension.vsix') {
                            steps {
                                container('node') {
                                    sh "worker/scripts/package-extension.sh 0.0.${currentBuild.number}"
                                    sh 'test -s worker/build/extension.vsix'
                                }
                            }
                        }

                        // The desktop (UI-side) extension, slice 181: a second, separate Node
                        // subproject with its own lockfile and its own node_modules. Its
                        // devDependencies come from the `npm ci` the `Validate contracts` stage
                        // above ran into this pod workspace, which every container in the pod
                        // shares. `npm test` compiles first (`pretest` → `tsc -p .`) and runs the
                        // compiled tree; `Validate contracts` already ran this component's
                        // `typecheck`, so together the two stages are the gate `kc project test
                        // --project vscode-desktop` runs. The suite gates the shipped artifact by
                        // running BEFORE `Build kubecoder-desktop.vsix`.
                        stage('Test vscode-desktop') {
                            steps {
                                container('node') {
                                    sh 'npm --prefix vscode-desktop test'
                                }
                            }
                        }

                        // Packaging follows the in-pod extension's shape (D121):
                        // vscode-desktop/scripts/package-extension.sh is the single source, and CI
                        // stamps the version from the build number so every build publishes a
                        // distinct, upgrade-triggering version. This stage must stay ahead of
                        // `Build kubecoder-manual image` — that image COPYs vscode-desktop/build/
                        // into its nginx root, where the pod ingress routes /desktop/ (R37/R41),
                        // and a Jenkins workspace persists between builds, so packaging afterwards
                        // would publish the previous build's artifacts rather than failing. The
                        // staged directory is gitignored and rides into the kaniko context (working
                        // tree, not git archive; not excluded by .dockerignore). Hard-fail if no
                        // non-empty vsix is produced, so the image never publishes an empty one.
                        stage('Build kubecoder-desktop.vsix') {
                            steps {
                                container('node') {
                                    sh "vscode-desktop/scripts/package-extension.sh 0.0.${currentBuild.number}"
                                    sh 'test -s vscode-desktop/build/kubecoder-desktop.vsix'
                                }
                            }
                        }
                    }
                }
            }
        }

        stage('Build kubecoder-controller image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'controller/Dockerfile', destinations: [
                            "registry:5000/kubecoder-controller:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-controller:dev-latest',
                        ])
                    }
                }
            }
        }

        stage('Build kubecoder-worker image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'worker/Dockerfile', destinations: [
                            "registry:5000/kubecoder-worker:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-worker:dev-latest',
                        ])
                    }
                }
            }
        }

        // The packaged extension ships as its OWN scratch ImageVolume, separate from the worker
        // binaries image (slice 104): one file at the image root, mounted on the dev container only.
        // It builds from the worker/build/extension.vsix `Build extension.vsix` staged.
        stage('Build kubecoder-vsix image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'vscode-extension/Dockerfile', destinations: [
                            "registry:5000/kubecoder-vsix:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-vsix:dev-latest',
                        ])
                    }
                }
            }
        }

        // The `claude` shim (slice 198): a third scratch ImageVolume, built from the worker's own Go
        // module and carrying one binary at /bin/claude. Its image root is a home directory's
        // `.local`, so the k3s CI gate's environments mount it as `images.localHome` and get the
        // shim where the real Claude Code install would be.
        stage('Build kubecoder-claude-shim image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'worker/Dockerfile.claude-shim', destinations: [
                            "registry:5000/kubecoder-claude-shim:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-claude-shim:dev-latest',
                        ])
                    }
                }
            }
        }

        stage('Build kubecoder-bot image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'bot/Dockerfile', destinations: [
                            "registry:5000/kubecoder-bot:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-bot:dev-latest',
                        ])
                    }
                }
            }
        }

        stage('Build kubecoder-mcp image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'mcp-server/Dockerfile', destinations: [
                            "registry:5000/kubecoder-mcp:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-mcp:dev-latest',
                        ])
                    }
                }
            }
        }

        // The operator manual (slice 084, D158) — a sidecar of the controller pod, not an app.
        // This stage is also the ONLY gate the manual's pages get: the builder runs
        // `mkdocs build --strict`, so a broken internal link, a nav entry pointing at a missing
        // page, or a page missing from the nav fails the build here. Nothing in `Test root` renders
        // a page (the MkDocs toolchain is the `manual` dependency group, deliberately outside
        // `uv sync --all-packages`); what that stage does cover under manual/ is the image's
        // start-time origin substitution, which has a pytest suite of its own.
        stage('Build kubecoder-manual image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'manual/Dockerfile', destinations: [
                            "registry:5000/kubecoder-manual:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-manual:dev-latest',
                        ])
                    }
                }
            }
        }

        // The controller pod's front door (slice 084, D159): a pure-routing nginx sidecar that is
        // the Service's targetPort — /help/ to the manual container, everything else to the
        // controller. The image build runs `nginx -t`, which is the only automated check either
        // nginx config gets; it is a SYNTAX check only, and cannot see the config's load-bearing
        // 3900s proxy_read_timeout (without which every long `kc project` command 504s). That one
        // is verified against prd on the deployment tail.
        stage('Build kubecoder-ingress image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'controller/Dockerfile.ingress', destinations: [
                            "registry:5000/kubecoder-ingress:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-ingress:dev-latest',
                        ])
                    }
                }
            }
        }

        // The controller pod's dev-tunnel reclaim actuator, a loopback-only sidecar.
        stage('Build kubecoder-tunnel-reclaim image') {
            steps {
                container('kaniko') {
                    script {
                        helmCharts.kaniko2(dockerfile: 'tunnel-reclaim/Dockerfile', destinations: [
                            "registry:5000/kubecoder-tunnel-reclaim:dev-${currentBuild.number}",
                            'registry:5000/kubecoder-tunnel-reclaim:dev-latest',
                        ])
                    }
                }
            }
        }

        // Hand the build to CD (slice 012, D1): one commit on KubeCoderDeploy's `main` pins the
        // eight images the chart deploys at this build. Argo CD syncs dev from `main`, so the
        // commit is what rolls dev. prd follows only when KubeCoder/Promote-PRD retags `dev-<n>`
        // as `prd-<n>` and fast-forwards `prd` to the commit, which is why the prd pins are
        // written now, as a forward reference. claude-shim is built above but not pinned: the
        // chart carries no reference to it. kubecoderBuild names the build and the commit it built
        // from: KubeCoderDeploy's `kc project test` loads each stage's controller config with that
        // commit's load_config, and a build number alone maps to no commit in git.
        stage('Write image pins') {
            steps {
                script {
                    String n = "${currentBuild.number}"
                    // In the agent's own container, which checked the workspace out and owns it.
                    String revision = sh(script: 'git rev-parse HEAD', returnStdout: true).trim()
                    container('k8s') {
                        cicd.writeVersionPins(repo: 'pvginkel/KubeCoderDeploy', message: "ci: image pins from KubeCoder/Build-Main #${n}", pins: [
                            'config/dev/values.yaml': [
                                'images.controller': ":dev-${n}", 'images.bot': ":dev-${n}", 'images.mcp': ":dev-${n}",
                                'images.ingress': ":dev-${n}", 'images.manual': ":dev-${n}",
                                'controllerConfig.images.worker': "registry:5000/kubecoder-worker:dev-${n}",
                                'controllerConfig.images.vsix': "registry:5000/kubecoder-vsix:dev-${n}",
                                'images.tunnelReclaim': "registry:5000/kubecoder-tunnel-reclaim:dev-${n}",
                                'kubecoderBuild.number': n, 'kubecoderBuild.revision': revision
                            ],
                            'config/prd/values.yaml': [
                                'images.controller': ":prd-${n}", 'images.bot': ":prd-${n}", 'images.mcp': ":prd-${n}",
                                'images.ingress': ":prd-${n}", 'images.manual': ":prd-${n}",
                                'controllerConfig.images.worker': "registry:5000/kubecoder-worker:prd-${n}",
                                'controllerConfig.images.vsix': "registry:5000/kubecoder-vsix:prd-${n}",
                                'images.tunnelReclaim': "registry:5000/kubecoder-tunnel-reclaim:prd-${n}",
                                'kubecoderBuild.number': n, 'kubecoderBuild.revision': revision
                            ]
                        ])
                    }
                }
            }
        }
    }
}
