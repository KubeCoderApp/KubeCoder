# KubeCoder — Handover: remainder of Phase 3 (3b create/lifecycle + 3c archival/events)

Starter for a **fresh session**. **Phase 3a (the controller's read surface) is built,
deployed to `kubecoder-prd`, and validated live.** The Phase-3b **building blocks** (pod
composition, storage, naming, k8s CRUD, per-node admission, default-manifest) are built,
tested, committed, and pushed — but **not yet wired to any route**, so nothing creates pods
yet. What remains: wire the **live create/lifecycle flow** (3b), then **archival + events**
(3c).

## Read first
1. This doc.
2. [`CLAUDE.md`](CLAUDE.md) — project rules (commit-to-main, ESO secrets, ask-before-mutating,
   push notifications).
3. `/work/KubeCoderSpecs`: `slices/controller.md`, `api/controller-api.md` +
   `api/controller-events.md`, and **`decisions.md` — read D045–D060** (D058–D060 are this
   session's: config delivery, read-first sub-gating, private-repo enumeration + default
   manifest).
4. `hack/phase2-worker-testpod/04-pod.yaml` + its `README.md` — the **validated env-pod
   template** the controller's PodComposer reproduces.
5. Auto-loaded memories: **homelab-access-map**, **helmcharts-target-state-pipeline** (NEW —
   read it), **pushing-to-github**, **kubecoder-trello-board**, **phone-notifications**.

## Current deployed state (verify before changing anything)
- `kubecoder-controller` **Running 1/1** on srvk8s4, image pinned to **`:22`** (I set it
  manually to test a fix; the target-state pipeline will reconcile it to the latest build —
  build **23** is the current `:latest`). Bot still a skeleton.
- Verify (writable admin kubeconfig `~/.kube/config-prd`; api-token from `kubecoder-api-token`):
  ```sh
  export KUBECONFIG=/home/ubuntu/.kube/config-prd
  T=$(kubectl -n kubecoder-prd get secret kubecoder-api-token -o jsonpath='{.data.token}' | base64 -d)
  kubectl -n kubecoder-prd port-forward deploy/kubecoder-controller 8080:8080 &
  curl -s localhost:8080/readyz | jq                          # 200, all checks true
  curl -s -H "Authorization: Bearer $T" localhost:8080/environments | jq   # {items:[]}
  curl -s -H "Authorization: Bearer $T" "localhost:8080/repos?perPage=5" | jq
  curl -s -H "Authorization: Bearer $T" localhost:8080/capacity | jq
  ```

## Git HEADs (all pushed)
- KubeCoder `1c5fdd1` · HelmCharts `706fb1f` · KubeCoderSpecs `7e91517` (decisions) — note the
  operator also pushed `9778a80` to KubeCoderSpecs.

## Operational gotchas (learned this session — don't relearn them)
1. **HelmCharts must be PUSHED, not just `poetry run deploy`d.** A target-state pipeline
   reconciles `kubecoder-prd` from the **committed** HelmCharts on image-digest change and
   **reverts local-only chart edits + pins the deployment image to a digest**. See memory
   [[helmcharts-target-state-pipeline]].
2. **Testing a just-pushed image:** the deployment is **digest-pinned to the previous build**
   until the pipeline reconciles, and `:latest` ≠ what's deployed. To test new code now:
   `kubectl -n kubecoder-prd set image deploy/kubecoder-controller kubecoder-controller=registry:5000/kubecoder-controller:<build#>`
   then `rollout status`. The pipeline converges to the latest later.
3. **Python 3.14 + microk8s CA:** the `registry:5000/python` base is 3.14; its strict X.509
   verify rejects microk8s' API-server CA. `k8s.py` disables in-cluster server-cert verify
   (token still authenticates; `KUBECODER_K8S_VERIFY_SSL=true` re-enables).
4. **Deploy chain** (from `/work/HelmCharts`, ONE shell, don't pipe the `. source`s — see
   homelab-access-map): export `ANSIBLE_VAULT_PASSWORD_FILE`+`BAO_CACERT`, build the combined
   CA bundle → `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`, `. /work/Ansible/scripts/bao-login.sh`,
   `. scripts/setup-env.sh prd`, `poetry run deploy prd/kubecoder`. The "5 missing" shared
   creds setup-env reports are **not** needed for the kubecoder deploy (its infra is applied →
   terraform no-op).
5. **ESO secret edits** (e.g. rotating the GitHub token in OpenBao) don't reach a running pod
   until: force ESO sync (`kubectl -n kubecoder-prd annotate externalsecret <name>
   force-sync=$(date +%s) --overwrite`) **and** restart the controller (env vars from
   `secretKeyRef` are injected at pod start).
6. **CI image has no `git`** — never shell out to real `git` in tests; mock it.

## What's BUILT (controller, ~102 tests, CI-green)
Modules in `controller/src/kubecoder_controller/`:
- **Read path (deployed, 3a):** `config.py` (config + `Settings` + the startup memory-limit
  guard + `nodes`/`defaultManifest`), `metadata.py` (`metadata.json` + recents MRU),
  `manifest_reader.py` (`read_manifest` + **`ensure_manifest`/`build_default_manifest`**, D060),
  `live.py` + `k8s.py` + `watch.py` (watch-fed cache; `k8s.py` also has the imperative CRUD +
  `list_nodes`), `status.py` (pure status), `store.py` (Environment reconstruction),
  `repos.py` (live GitHub w/ **private-repo + classic-token** enumeration, D060; pagination;
  fuzzy; recents), `capacity.py` (**per-node count-cap admission** + informational `/capacity`),
  `quantity.py`, `auth.py`, `errors.py`, `app.py`/`context.py`/`main.py`.
- **Compose path (built, NOT wired):** `naming.py` (env-id + object names), `podcomposer.py`
  (`PodComposer.compose` → env ConfigMap + control Secret + LB Service + Pod; golden-tested),
  `storage.py` (`StorageManager` mkdir/rm + `_shared`).

## What REMAINS — Phase 3b (the live create/lifecycle flow)
Wire these; then sub-gate 3b is `curl`-drivable create→ready. Order:

1. **`WorkerClient`** (new module, `httpx`) — reach the worker at `pod-IP:9000` with the
   per-env control token: `POST/GET/DELETE /capabilities/code-tunnel`, `GET /status`. Map
   unreachable → `502 worker-unreachable`. The controller learns pod/env state from the watch,
   not by polling the worker (D002).
2. **A git clone helper** — shallow + working clone using the controller's RO token
   (`KUBECODER_GITHUB_TOKEN`). Primary repo → `<zfs>/<env-id>/work/<RepoName>`; extra repos →
   `<zfs>/<env-id>/work/<path>`. **Never `git pull` a present checkout** (D045, preserve
   in-flight work). Reset the remote to the clean URL after clone (the test pod did this).
3. **`EnvironmentService.create`** — the orchestration:
   - **Validate (sync):** `403 namespace-not-whitelisted` (owner not in whitelist). Then the
     manifest: with D060 there is **no `422 no-config`**; only a *present-but-malformed*
     manifest is `422 validation-error`. **Decision point for the implementer:** do a shallow
     `.kubecoder/config.yaml` peek at create for the sync `422` (D045), OR drop the shallow
     clone and let a malformed manifest surface as an async `environment.error` (simpler, one
     clone) — the operator is open to either; option 3 (default manifest) removed the main
     reason for the shallow clone. Then `409 admission-blocked` via
     `CapacityService.check_admission()` (per-node count cap).
   - **Execute (async):** `new_env_id` → write `metadata.json` (op=create) →
     `StorageManager.ensure_shared()/ensure_env()` → clone repos → `ensure_manifest()` (drops
     in the default if absent) → `PodComposer.compose()` → `K8sClient.apply_*/create_*` →
     return `202` + `Environment` + `metadata_store.record_recent(repo)`. The watch drives
     convergence to `running`.
4. **stop / start / delete** — stop: delete pod, op=stop, keep folder+Service+IP. start:
   rotate the control token (new Secret) + recompose + recreate pod (Claude `--resume`),
   op=start, re-check admission. delete: delete pod → Service (releases IP+DNS) →
   Secret/ConfigMap → `StorageManager.remove_env` (`rm -rf`), op=delete (keep the CephFS
   archive).
5. **Tunnel proxy** — `POST/GET/DELETE /environments/{id}/tunnel` → `WorkerClient` (`409` if
   not running, `502` if unreachable).
6. **Wire routes + context** — add the mutating routes to `app.py`; build `EnvironmentService`
   + `WorkerClient` in `context.py`. (Today these paths 404 — safe; no bot is deployed.)

**Highest-value tests:** `PodComposer` golden manifest (done), `EnvironmentService` create
state-transitions with a fake k8s + temp ZFS, the clone helper (git mocked), admission on
create/start.

**Prereqs for a LIVE create test (operator-gated):** seed
`<zfs>/_shared/claude-shared/.credentials.json` (a copy of the operator's claude.ai cred); one
device login for the shared tunnel; add the service catalog container YAML to
`controllerConfig.services` (still `{}`) for any env using sidecars (a bare claude-dev env
needs none). `controllerConfig.defaultManifest.github` defaults to `rw`.

## What REMAINS — Phase 3c
- **`HistoryArchiver`** — mounts both ZFS + CephFS; on the watch seeing an env pod terminate,
  archive `<zfs>/<env-id>/claude/` → `<cephfs>/<env-id>/`; on startup, reconcile (archive any
  env whose ZFS `claude/` is newer than its sink copy, via the worker status file + mtimes).
- **`EventEmitter`** — surface ② (`api/controller-events.md`): fan-out `POST` the lifecycle
  events to `KUBECODER_CALLBACK_URLS` with `Authorization: Bearer <callback-secret>`,
  at-least-once, retried, idempotent-by-`id`, full-`Environment` snapshots. Wire emissions on
  the watch's status transitions (`environment.ready`/`started`/`stopped`/`deleted`/`error`).

## Open items / observations
- **Spec doc sync:** `controller.md` / `controller-api.md` still describe the old `422
  no-config` + repo enumeration; the decision log (D058–D060) is authoritative but the
  slice/API docs lag. Sync them when convenient.
- **`rustjs` org** still returns GitHub 404 (the controller skips it) — confirm the org name.
- **Fuzzy `/repos?q=` ranking** is deferred polish (the operator is iterating on the algorithm
  separately) — not part of the Phase-3 remainder; leave it.
- The env-pod `restartPolicy: Always` and the interim **shared-identity hostPath** mount model
  (Trello #6 replaces it with a controller-mediated sync) are PodComposer assumptions worth a
  glance.

## Cadence
Commit small to `main`; **push HelmCharts whenever the chart changes** (else the pipeline
reverts it). Each KubeCoder push auto-builds (Jenkins `KubeCoder/KubeCoder`) and the pipeline
auto-deploys the new controller image — keep every push startup-clean (CI lint+tests gate it;
mutating routes only run when called). Pause before driving a live create (needs the seeded
credential + device login). Notify via `python3 scripts/send_message.py` on >10-min runs /
completion / blocked.
