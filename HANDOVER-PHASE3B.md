# KubeCoder — Handover: Phase 3a DONE (deployed + live) → finish Phase 3b

Continuation of [`HANDOVER-PHASE3.md`](HANDOVER-PHASE3.md). **Phase 3a (the controller's
read surface) is built, deployed to `kubecoder-prd`, and validated live.** The Phase-3b
**foundation + pure composition** are built, tested, and committed — what remains is wiring
the **live create/lifecycle flow** (an operator-gated step, since it creates real pods and
needs the one-time tunnel device login + the seeded shared credential).

## State (as of this session, 2026-06-18)
- **Deployed:** `kubecoder-controller` Running 1/1 on srvk8s4 (image `:latest`, build ≥17).
  `/readyz` 200 (`config`/`k8s`/`cacheSynced`/`watchAlive` all true). Helm release
  `kubecoder-prd` rev ≥9. Old skeleton replaced; bot still a skeleton.
- **Validated live** (port-forward + curl, api-token from `kubecoder-api-token`):
  `/healthz`, `/readyz`, `/environments` (401 no-auth → `{items:[]}`), `/capacity`
  (real srvk8s4), `/profiles` (claude-dev, 8Gi, autoStart true). All green.
- **Commits (pushed `main`):** KubeCoder `3e076f9` (3a) → `cb4de7e` (TLS fix) →
  `3b528aa` (repos resilience + naming + k8s CRUD) → `1ffb369` (PodComposer + storage).
  KubeCoderSpecs `b9e1837` (D058/D059). HelmCharts `1af296e` (config delivery) — **pushed**.

## ⚠️ Gotchas learned this session (saved to memory)
1. **HelmCharts must be pushed, not just `poetry run deploy`d.** A target-state pipeline
   reconciles `kubecoder-prd` from the **committed** HelmCharts on image-digest change and
   **reverts local-only chart edits** (+ pins image digests). It reverted the config-delivery
   ConfigMap mid-deploy → controller crash-looped "config not found". Fix: push HelmCharts.
   See memory [[helmcharts-target-state-pipeline]].
2. **Python 3.14 + microk8s CA:** the `registry:5000/python` base is now 3.14, whose strict
   X.509 verify rejects microk8s' API-server CA ("CA cert does not include key usage
   extension"). `k8s.py` disables in-cluster server-cert verify (token still authenticates;
   `KUBECODER_K8S_VERIFY_SSL=true` re-enables). A cleaner fix later: trust a proper CA.
3. **Deploy chain:** the OpenBao+setup-env+`poetry run deploy` chain works from the sandbox
   (the "5 missing" shared creds — S3/iac-provisioner — are **not** needed for the kubecoder
   deploy; its infra was already applied → terraform no-op). Don't pipe the `. source`s.

## Open findings to raise with the operator
- **GitHub `/repos` 403 on `netide`/`rustjs`:** the controller RO token (`kubecoder-github-token`)
  can't read those orgs → `/repos` now skips them (resilience landed) and returns `pvginkel`
  repos. Is the token meant to have org read, or should the whitelist drop those orgs?
- **srvk8s4 allocatable ≈ 9.3Gi** (`/capacity`), vs the claude-dev 8Gi profile → the admission
  gate allows only **~1 env**. Expected? (node memory / kube-reserved sizing.)
- **Env-pod `restartPolicy: Always`** (PodComposer) — my call for a long-running dev box;
  flag if you'd rather `Never` + controller-recreate.

## What's BUILT for 3b (committed, CI-green, ~94 controller tests)
- `naming.py` — env-id (`<slug>-<6hex>`) + derived object names.
- `k8s.py` — imperative CRUD (apply config-map/secret, create service/pod, delete*, get*),
  404/409-tolerant. No exec.
- `podcomposer.py` — **`PodComposer.compose()`** → env ConfigMap (worker `env.json`),
  control-token Secret, LoadBalancer Service, env Pod. Faithful to
  `hack/phase2-worker-testpod/04-pod.yaml` minus the seed-repo init (D045), hostPath not PVC
  (D050), `secretKeyRef` projection (D031), placement + runAsUser 1000, short tunnel name.
  Golden-tested (`test_podcomposer.py`).
- `storage.py` — `StorageManager` mkdir/rm the env tree + `_shared` identity dirs.

## What REMAINS for 3b (the live create/lifecycle flow — operator-gated)
Wire these, then sub-gate 3b is `curl`-drivable create→ready:
1. **`WorkerClient`** (`httpx`) — reach the worker on pod-IP:9000 with the per-env control
   token; proxy tunnel start/status/stop; read `/status`. Treat unreachable as `502`.
2. **Manifest clone at create** — shallow `git clone` (controller's RO token) into
   `<zfs>/<env-id>/work/<RepoName>` for the synchronous `422 no-config`/`validation-error`;
   reuse the on-disk read for reconstitution (`manifest_reader` already does the parse).
   **Never `git pull` an existing checkout** (D045). NB: CI's python image has **no git** →
   mock git in tests.
3. **`EnvironmentService.create`** — validate (403 whitelist → 422 no-config/validation →
   409 admission via `CapacityService.check_admission`) → `new_env_id` → write `metadata.json`
   (op=create) → `StorageManager.ensure_shared/ensure_env` → clone repos → `PodComposer.compose`
   → `K8sClient.apply_*`/`create_*` → `202` + `Environment` + record recent. Async bring-up;
   the watch drives convergence; emit events (3c).
4. **stop/start/delete** — stop: delete pod, op=stop, keep folder+Service+IP. start: rotate
   control token (new Secret), recompose, recreate pod, op=start. delete: delete pod→Service→
   Secret/ConfigMap→`rm -rf` folder, op=delete (keep CephFS archive).
5. **Routes** (`app.py`) — `POST /environments`, `/stop`, `/start`, `DELETE`, and the tunnel
   proxy (`POST/GET/DELETE /environments/{id}/tunnel`). Wire `EnvironmentService` into
   `context.py`. (Today these paths 404 — safe; the bot isn't deployed.)
6. **Create-flow prerequisites for a live test:** seed `<zfs>/_shared/claude-shared/.credentials.json`
   (a copy of the operator's claude.ai cred) and do the one-time `code tunnel` device login;
   author `pvginkel/DesignAssistant`'s `.kubecoder/config.yaml` (Phase 5). The interim
   shared-identity mount is hostPath; Trello #6 replaces it with a controller-mediated sync.

Then **3c:** `HistoryArchiver` (ZFS `claude/`→CephFS on pod-terminate watch + startup
reconcile) + `EventEmitter` (fan-out POST to `KUBECODER_CALLBACK_URLS`, idempotent-by-id).

## Cadence
Commit small to `main`; **push HelmCharts when the chart changes** (else the pipeline reverts).
Pushing KubeCoder auto-builds (Jenkins `KubeCoder/KubeCoder`) and the target-state pipeline
auto-deploys the new controller image — so keep every push startup-clean (CI lint+tests gate
it). Pause before driving a live create (needs the device login + seeded credential).
