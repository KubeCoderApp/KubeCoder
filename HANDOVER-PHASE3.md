# KubeCoder — Handover: Phases 0–2 done → Phase 3 (controller)

Starter context for a **fresh session** continuing the KubeCoder app build. Phases 0
(foundation), 1 (image + chart substrate), and **2 (worker)** are **done, deployed, and
validated**. Next is **Phase 3 — the controller**.

## Read first
1. This doc.
2. [`CLAUDE.md`](CLAUDE.md) — project instructions (commit-to-main, ESO secrets, taint
   contract, push-notifications, ask-before-mutating).
3. [`HANDOVER.md`](HANDOVER.md) — the original node→apps handover (node as-built, the
   **D044 taint contract** + toleration snippet — still valid).
4. The build/design plan: `~/.claude/plans/purrfect-dazzling-harp.md` (esp. **Phase 3**).
5. `/work/KubeCoderSpecs`: `README.md`, `slices/controller.md`, `api/controller-api.md`
   + `api/controller-events.md`, and **`decisions.md` (read D045–D057)**.
6. Auto-loaded memories: **homelab-access-map** (CORRECTED this session — see Access),
   kubecoder-trello-board, phone-notifications, pushing-to-github.

## Access (corrected — the old "read-only kubeconfig" note was stale)
- **kubeconfig**: the active `KUBECONFIG` (`claude-code` SA, prd `10.1.0.27:16443`) is
  **writable** — verified `can-i` create/delete pods/services/secrets/configmaps/PVCs +
  `pods/exec`,`pods/log`,`pods/portforward` + get nodes, in any namespace. `~/.kube/config-prd`
  is full prd admin. So you can create a test namespace + pods yourself; no provisioning needed.
- **OpenBao**: `export BAO_CACERT=/work/HelmCharts/homelab-root.crt
  ANSIBLE_VAULT_PASSWORD_FILE=/work/Ansible/ansible/.vault_pass; . /work/Ansible/scripts/bao-login.sh`.
  Secrets at `kv/eso/prd/kubecoder/prd/*`: `catalog` (fields `github-ro`, `github-rw`,
  `openai-api-key`), `api-token`, `bot-token`, `callback-secret`, `github-token`.
- **Builds**: push to the KubeCoder repo → Jenkins job **`KubeCoder/KubeCoder`** builds
  `registry:5000/kubecoder-{controller,worker,bot}` (`:latest` + `:<build#>`). The
  **Jenkins MCP works** (`mcp__jenkins__getBuild`/`getBuildLog`) — but can drop a session,
  so also poll `registry:5000/v2/<img>/tags/list`. CI validates `uv sync --all-packages
  --frozen` → `ruff check .` → `pytest`. **The CI `registry:5000/python` image has NO git**
  → never shell out to real `git` in tests (mock it).
- **Push** via `$GIT_TOKEN` (see [[pushing-to-github]]).
- **Deploy** (`poetry run deploy prd/kubecoder` from `/work/HelmCharts`) is the operator's
  keystroke; full incantation in the homelab-access-map memory. The chart is in
  `/work/HelmCharts/charts/kubecoder` (+ `configs/prd/kubecoder`).

## What exists now
- **uv workspace** `/work/KubeCoder`: `packages/kubecoder-contracts` + `controller/`,
  `worker/`, `bot/`. CI green.
- **Deployed `kubecoder-prd`**: controller skeleton (srvk8s4, pinned by ZFS PVC, tolerates
  taint), bot skeleton (srvk8s1), PVCs bound (ZFS 80Gi + CephFS 40Gi), 5 ESO secrets synced.
  **Controller + bot are still skeletons** (`/healthz`+`/readyz`).
- **Worker = COMPLETE** (`registry:5000/kubecoder-worker`, build ≥13). Modules under
  `worker/src/kubecoder_worker/`: `input`, `app` (control API), `auth`, `errors`, `steps`,
  `context`, `setup/{__init__(build_steps),github,hooks,claude,_run}`,
  `capabilities/{claude_code,code_tunnel}`, `claude_auth` (interim sync), `session`,
  `status`, `fsutil`, `claude_md` + `templates/CLAUDE.md.j2`. 43 unit tests.
- **Worker validated live** (all 7 worker.md acceptance criteria ✅): readyz gating,
  github wiring, **Claude unattended bypass launch + resume** (BANANA-7 survived restart),
  **shared-identity tunnel** (one device login → restart came up active), auth lockdown,
  map-in, status file, operator connect.

## Decisions made this session — read in `decisions.md`
D045 (controller clones, not worker), D046 (per-env `metadata.json` on ZFS), D047 (no repo
cache; paginate/sort; whitelist `kind`), D048 (no `gh`), D049 (resume by id only), D050
(placement), D051 (widened RBAC + node reads), D052 (80Gi/40Gi), D053 (uv workspace + CI),
D054 (Jinja2 `CLAUDE.md`), D055 (self-contained `/opt/kc` worker bundle), D056 (env pods run
as **uid 1000**; persist `~/.claude` by **mounting**, not redirecting HOME), D057 (**code
tunnel always-on**).

## Worker de-risk findings the controller must honor (Phase 3)
1. **Claude is NOT authed by the image** — it needs the claude.ai OAuth credential
   (`~/.claude/.credentials.json`). The chosen model: a **shared OAuth identity** projected
   into every env pod (operator's `.llmbox` uses the same). First-ever auth is a one-time
   interactive `/login`. (Test used a copy of the operator's credential.)
2. **Claude unattended launch** needs `~/.claude.json` seeded (`hasCompletedOnboarding`,
   `theme`, `numStartups≥1`, `projects[cwd].hasTrustDialogAccepted`) + settings.json
   `skipDangerousModePermissionPrompt:true`. The worker already does this; `~/.claude.json`
   is in **ephemeral `$HOME`**, re-seeded every start.
3. **VS Code tunnel name ≤20 chars** — env-ids are too long. **The controller MUST generate
   a short unique tunnel name** (the worker truncates as a safety net only).
4. **Placement (D050/D056)**: stamp env pods with `nodeAffinity` (storage + performance
   labels) + the `performance=high:NoSchedule` toleration, and `securityContext.runAsUser:
   1000`. HOME stays `/home/ubuntu`; mount the env's ZFS `claude/` folder at `~/.claude`.
5. **Shared-identity sync**: the worker's interim per-env watcher (`claude_auth.CredentialSync`
   + tunnel seed/writeback) is to be **replaced** by a **controller-mediated file-sync**
   (debounced file-watch → worker→controller → fan-out → atomic write) — **Trello card #6**
   (https://trello.com/c/VT4QiL7L). Note it adds a worker→controller channel (revisits D002).
6. **Tunnel always-on (D057)**: `autoStart` defaults true; the `claude-dev` profile sets it.

## The reference: `hack/phase2-worker-testpod/`
The hand-crafted test pod is the **template for what the controller's PodComposer builds**:
`seed-repo` init (clone → reset remote — the controller's job, D045) → `worker-app` init
(map `/opt/kc` into a shared emptyDir, run **as root** so `cp -a` preserves the tree) →
`kube-coder-dev` main as **uid 1000** running `/opt/kc/venv/bin/kubecoder-worker` via the
image's tini entrypoint, with the env vars (`KUBECODER_ENV_JSON`, `KUBECODER_CONTROL_PORT`,
`KUBECODER_CONTROL_TOKEN`, `KUBECODER_WORK_ROOT`, `KUBECODER_STATUS_FILE`, `GH_TOKEN`,
`VSCODE_CLI_DATA_DIR`, `KUBECODER_TUNNEL_AUTH_DIR`, `KUBECODER_CLAUDE_AUTH_FILE`,
`VSCODE_CLI_*`) + the mounts (`/work`, `~/.claude`, tunnel-shared, claude-shared, env.json
ConfigMap, per-env control-token Secret). Read `04-pod.yaml` + `README.md`.

## Phase 3 — the controller (scope, from the plan)
Async **FastAPI + uvicorn**; the **sync `kubernetes`** client (blocking → `anyio.to_thread`);
a daemon-thread **watch loop** (the only source of pod/env state — D002); `httpx` to the
worker; shell `git` for the shallow manifest clone; `rapidfuzz` for fuzzy repo search.
Components (one module each): `EnvironmentService`, `EnvironmentStore` + `MetadataStore`
(`metadata.json` on ZFS — D046), `K8sOrchestrator` (no exec), `WatchLoop`, `PlacementStamper`
(D050), `RepoService` (live GitHub pagination/sort/fuzzy — D047), `ManifestReader`
(clone `.kubecoder/config.yaml`), `CapabilitiesEngine`, **`PodComposer`** (compose env pod
per the test-pod template above + service sidecars as `restartPolicy:Always` init-containers
+ secretKeyRef projection + placement + the shared-identity mounts + short tunnel name +
`autoStart:true`), `SecretProjection` (ESO catalog + per-env control-token Secret rotated on
`/start`), `StorageManager` (mkdir/rm + clone on the mounted ZFS share; owns `metadata.json`),
`HistoryArchiver` (ZFS `claude/` → CephFS sink), `AdmissionGate` (live node-allocatable),
`EventEmitter` (fan-out POST, idempotent-by-id), `WorkerClient`. Startup asserts every
profile/service YAML has `resources.limits.memory` (acceptance #3). **Sub-gates 3a/3b/3c**
(see the plan). Surfaces: `api/controller-api.md` (①) + `api/controller-events.md` (②).

## Cadence
Worker-first is done; build the controller next, **commit small to `main`**, push via
`$GIT_TOKEN`, build via Jenkins (poll the registry), **pause at each sub-gate** (propose the
exact deploy command, hand back full output). Confirm before mutating; STOP AND ASK if access
is missing. Notify via `python3 scripts/send_message.py` on >10-min runs / completion / blocked.

## State at handover
- Phase 2 worker: complete, validated, merged to `main` (HEAD around `398fd60` / KubeCoder;
  `f10b17a` / KubeCoderSpecs).
- Test namespace `kubecoder-dev`: **torn down** (held a copy of the operator's Claude cred).
- Dangling: VS Code tunnel `kc-da-test` registration on the operator's GitHub account
  (operator to `code tunnel unregister` or let it expire).
- Open (optional) housekeeping: record dedicated decisions for tunnel-name≤20 and the interim
  shared-identity sync (currently captured here + Trello #6), if you want them in the log.
