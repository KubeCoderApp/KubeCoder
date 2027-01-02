# Controller documentation

Design and conventions for the KubeCoder controller. This page is a pure fan-out: one line per doc,
naming the subjects and the `DNNN` decisions it holds — read the entries for the area you are
changing. Plan-writers assemble a slice's required reading from here.

## Process

- [code-style.md](code-style.md) — the ruff ruleset and why it is the only style gate, what stands in
  for a type checker, the `ProblemException` raise pattern, and the logging conventions.
  *Required reading for every plan.*
- [testing.md](testing.md) — one test module per source module, driving the real app through
  `TestClient`, the `parked_watch` rule for a test that starts a real `WatchLoop` and the autouse
  guard that enforces it for every test, what "covered" means, and the settled
  fake-k8s-vs-live-verification policy.
- [test-harness.md](test-harness.md) — `kubecoder_controller.testing` is a **shipped** module, not
  test-local: `build_controller_app` / `ControllerApp` (the bot drives the real controller
  in-process through it), the builders and seeders, the two k8s API-group fakes (`FakeCoreV1` /
  `FakeMetricsV1`) and the registry fake (`FakeRegistry`), the two executors and what choosing one asserts about timing, and
  what deliberately stays test-local.

## Architecture (`architecture/`)

- [architecture/api-boundary.md](architecture/api-boundary.md) — surface ① is the only way anything
  orchestrates an environment (D043): the three classes of caller (D102), why routes stay thin
  (validate synchronously → 202 + `Location` → async), the opt-in `wait` that moves only *when* a
  lifecycle call answers, and the status-code contract.
- [architecture/route-inventory.md](architecture/route-inventory.md) — the complete surface-① table:
  every route with its auth class and whether it answers synchronously or 202s, which five take the
  optional `wait`/`waitMs` pair, including the two state streams, the headless-drive and
  project-command proxies, the editor-token route, the client-credential and enrollment routes, the
  two timer families and
  a timer's run log, the prompt-run route, the env file routes, the usage route, KubeCoder's own
  address and its root certificate, `kill`, `restart`, `manifest-check`, `rename` and `repos/cleanup`.
- [architecture/auth.md](architecture/auth.md) — the principal model (D102): the two halves of the
  named-client set and their opaque per-client credentials (D224), how a bearer resolves and reaches
  a handler, the default-deny self-action guard, why the open surface is wider than the routes this
  API declares, the unauthenticated `/catalog` (D182), the env self-read whitelist (D184), the
  `timers` self-action scoped to the env's own project and the `check` one that is not open (D302),
  plus the per-hop outbound tokens (D004).
- [architecture/client-credentials.md](architecture/client-credentials.md) — the named-client
  credential lifecycle (D227): the chart-provisioned half beside the durable hashed store on the
  share, why a minted credential resolves and a revoked one stops without a restart, one record per
  name and what replacing it costs, the two refusals a static name earns, the write path a file that
  is present and unreadable closes for the life of the process, and the wire-level name
  rule the routes apply before the store sees it.
- [architecture/client-enrollment.md](architecture/client-enrollment.md) — how a machine holding no
  credential gets one (D228): the two open routes and why they are acceptable, the request id as the
  handoff's only secret and the verification code as the operator's check, the static-name refusal at
  request time, the pending set's TTL and cap, the mint-once / collect-once pair, and the refused
  mint that leaves its request pending rather than spent.
- [architecture/redirect-routes.md](architecture/redirect-routes.md) — the three open 307s a browser
  follows from Telegram with no bearer: `tunnel/open` and `ssh/open` (D089) and the root-level
  `/logs/{envId}` (D171), why none may emit problem+json, why the controller builds the SSH deep link
  and reads it off the caches rather than a service, and why the logs link is derived by the
  controller and surfaced as `Environment.logsUrl` rather than configured on the bot.
- [architecture/own-address.md](architecture/own-address.md) — what KubeCoder itself is reached at
  (D325): `externalBaseUrl`, or the address that the load balancer gave its own Service, followed
  without a restart; no link while there is neither; and the open `GET /address` that tells it.
- [architecture/errors.md](architecture/errors.md) — the problem+json envelope: the full
  `ProblemType` slug catalog with each slug's status and the condition that raises it, `title` /
  `detail` as operator-facing copy, and validate-synchronously-then-record-async.
- [architecture/wiring.md](architecture/wiring.md) — the composition root: `build_context` as the
  only place collaborators are constructed, the request → service → infrastructure layering with the
  current module inventory — the held-response `EnvWaitService` among them — the seven async `httpx`
  clients across four timeout regimes, the webhook client among them, and the two synchronous ones.
- [architecture/startup-and-daemons.md](architecture/startup-and-daemons.md) — the lifespan: the
  startup sequence and why each step sits where it does (the usage poll first, then the watch,
  tunnel reaper, stuck-env then the departure detector's arming and the stop of every env on a timer overflow lease, notifications,
  the SSH host-identity and HTTPS certificate loops, then the upgrade roll
  spawned behind the socket bind, and the timer loop behind the roll, its boot pass over both kinds
  of lost run), the three kinds of
  concurrency, the bring-up executor and `BRINGUP_WORKERS`, the shutdown mark armed at the signal,
  the bounded connection drain, and the shutdown order.

## Configuration (`config/`)

- [config/config-model.md](config/config-model.md) — the chart-delivered values ConfigMap (D058):
  why config models are not wire models, `extra="forbid"` and what it couples — including the
  standing optional-with-default rule for a chart-delivered key (D191) and the order in which a key and
  its value land — profiles and the
  raw-YAML dev container (D030), why a profile lists no capabilities and every composition gate is
  deployment-wide (D161), the Samba block (D139), the SSH transport and code-tunnel blocks and why
  `enabled` rather than presence is their switch (D219), the image-builder block and its required
  `executorFlags` (D199), the `exposure` block's own place in the file, the optional
  `sandboxAppArmorProfile`, and the startup guards.
- [config/catalogs.md](config/catalogs.md) — the two reusable catalogs: services as raw container
  YAML with per-env `dataPath` (D029/D065) and the `mountWork` key that gives one `/work` (D289),
  the `secrets:` map a service entry may declare and the
  capability-ungated sidecar projection it gets (D196), toolchains and the manifest's `{use:}`
  selector (D115), the load-time validators, and `description` (operator-facing) vs `instructions`
  (agent-facing, D183).
- [config/settings.md](config/settings.md) — the operational values delivered as environment
  variables rather than in the config file, including the step-ca root path (D247), the Service whose
  address is KubeCoder's own and `KUBECODER_DEPLOYMENT_ID` and how the deployment identity reaches the process.
- [config/repo-discovery.md](config/repo-discovery.md) — live GitHub enumeration with no repo cache
  (D047), sorting and paging, the deliberately forgiving matcher behind confirm-every-create (D076),
  and recents.

## Lifecycle (`lifecycle/`)

- [lifecycle/operations.md](lifecycle/operations.md) — the six operations (create / start / stop /
  delete / reset / kill, D111), the managing client a create records from its caller and never
  from the body (D296), rename and the optional display name, which a create may give too (D112),
  and the record-don't-raise failure rule.
- [lifecycle/gate.md](lifecycle/gate.md) — the per-env lifecycle gate (D127): the generation token
  that cancels a bring-up without blocking, the four safe points and the compensating delete, the
  single job slot, the outstanding-job count a held `wait` anchors on and the `on_settled` wake that
  goes with it, the file-op count that keeps an env file write or delete and a bring-up or teardown
  off the tree together, and the lock-ordering rule that makes the gate's short lock a leaf.
- [lifecycle/admission.md](lifecycle/admission.md) — the per-node environment **count** cap (D066,
  the successor to summed memory D013), the one predicate for which envs occupy a slot — a counting
  status **or** a pod (D209) — the capacity-exempt env that holds none and whose create is still
  counted (D290), a scheduled timer run's overflow allowance above the cap (D283), the
  target node and the two failures to find it that surface as a 500, the default cap of a node nobody
  named (D319), the fail-closed refusal on a node with no cap at all (D140), refusals as a synchronous
  409 (D023), and `/capacity` as a measured-usage + committed-limits view carrying the gate's own
  count-against-cap, overflow and exempt figures (D190) — and why its node needs no resolution of its
  own.
- [lifecycle/manifest-guards.md](lifecycle/manifest-guards.md) — what the controller enforces about
  a repo's `.kubecoder/config.yaml`: the two seams that must agree, which faults take a bring-up
  into recovery mode and where they are caught, why an extra repo may not land on the primary
  checkout (D197), the one validator over the eight names a manifest draws from what the deployment
  offers and the transition a dangling one refuses (D208) — the uncarved-out add race included —
  why a decision sits ahead of the dereference it governs, the catalog keys the deployment declares
  for itself, and the one catalog resolution a bring-up or restart makes.
- [lifecycle/recovery-mode.md](lifecycle/recovery-mode.md) — what a refused configuration costs
  (D205): the two modes, the constant floor and why config- and catalog-independence is the property
  rather than a detail, the durable mode's single writer and the paired refusal that validates with
  it, the projection as a table lookup (no services, `github: none`, one derived `error`), the
  dead-weight passes reading the mode, and the bring-up that is the only way out.
- [lifecycle/provisioning.md](lifecycle/provisioning.md) — bring-up: the controller clones and
  reconstitutes the env (D045), the optional `repos[].path` and its git-clone default (D160), the
  manifest / `ref:` redirect / default-manifest resolution (D038/D064/D060), the one-host PAT rule on
  the configured `github.cloneHost` (D135), and compose-and-apply order with token-stable re-drive
  (D128).
- [lifecycle/restart.md](lifecycle/restart.md) — the one verb that applies a running env's on-disk
  config (D206): the body-less route and its always-`202`, why a caller that wants the new pod
  passes a `wait`, the step order that puts every refusal ahead of the stop, the hoisted admission
  pre-check that ignores a timer overflow lease, the start refusal that is recorded rather than
  left as a silent `stopped`, and the manifest check that runs the composition step alone on a sent
  manifest through the same seam (D302).
- [lifecycle/stuck-env.md](lifecycle/stuck-env.md) — an env with no pod long past grace: the pod-alive
  marker splits it into the env that was up, which is **started again, once** (D215) — whether its
  pod vanished unseen or was read as a planned eviction — and the one nothing ever saw, which is
  recorded with no cause claimed; the whole pass standing down once this process has been signalled;
  why a slow bring-up is not fought and an error never goes sticky; interrupted deletes resumed,
  durable teardown and the orphan-folder sweep (D131); and the loop.
- [lifecycle/departure.md](lifecycle/departure.md) — an env whose pod goes away **uncommanded**
  (D154): driven to `error` within seconds, loudly, and re-driven by nothing here; the one departure
  Kubernetes explains as planned, which records nothing and is remembered for its op instance so the
  pod's own delete records nothing either; the boot window that keeps every verdict off the watch's
  opening re-delivery of what already exists; the corpse an eviction leaves behind; the rule any
  controller-initiated pod delete must obey; and writing a verdict back under the lock against the
  op instance it was decided from.
- [lifecycle/upgrade-roll.md](lifecycle/upgrade-roll.md) — a new KubeCoder version restarts every
  running env, and a changed secret the envs that hold it (D156): the deployment-id stamp and the boot
  compare (missing = stale) run as a background pass behind the socket bind, the five-gate predicate
  that picks exactly which envs roll (including the repaired record it declines) and why the secrets
  are compared ahead of the record, the env on a timer overflow lease that is stopped at
  startup and never rolled, why the roll goes through `stop` → `start`, the
  missing-id fail-soft, and why `Recreate` leaves exactly one controller running the pass.
- [lifecycle/upgrade-roll-failures.md](lifecycle/upgrade-roll-failures.md) — the invariant-first
  posture when an env cannot be rolled: the force-Kill escalation, what "record the failure" has to
  write so the env never lands in a silent `stopped`, why a refusal on an at-cap node takes the rest
  of the pass with it, and the three bounded conditions behind the never-*quietly*-stale invariant.
- [lifecycle/tunnel-reservations.md](lifecycle/tunnel-reservations.md) — the persisted
  `code_tunnel.json` files **are** the ledger, capped by `maxTunnels` (D188): the reclaim sidecar as
  actuator, the reaper owning all timing (delayed delete, orphan sweep), the on-start recycle and
  its degrade-over-refuse warning, and the reclaim both folder wipes (delete and reset) run first.

## State — the no-DB reconcile family (`state/`)

- [state/reconcile-from-cluster.md](state/reconcile-from-cluster.md) — no database (D019/D046): the
  four sources an `Environment` is rebuilt from, the samba capability as a deployment-wide mirror
  (D170), how the on-disk file's divergence from the running pod is resolved in the pod's favour —
  the profile fallback and the service list filtered against the pod's own containers — where a
  manifest-less env's `github` grant comes from, why a read fault leaves an env in the list's
  `unprojectable` class rather than out of the answer, and `env-id` as the join key.
- [state/watch.md](state/watch.md) — the Kubernetes watch (D002): list → watch → relist into the
  cache, the both-kinds warm-up against the per-kind reconnect relist and its replay over the
  caches ∪ the durably-known env-ids (D132), the boot burst of synthetic `ADDED`s the opening
  list-and-watch drives the change hook with, the crash-only watchdog, what `stop()` leaves running,
  and KubeCoder's own Service, watched by name on a third thread.
- [state/status-derivation.md](state/status-derivation.md) — the pure truth table (D012), the rules
  that a wedged-Pending pod and a crash-looping one both derive `error`, the two crash loops one
  predicate tells apart (the pod that never served and the one that did) and the single threshold
  they share, `LivePod.deleting` consumed elsewhere (D154), the curated `status_reason` rider (D092),
  how a Failed-phase pod is explained, why worker-derived detail is **presence**-based with no
  suppression step (D092/D099), and the one value that does not degrade with the cache entry — the
  session set, read off the worker's own registry where no worker can answer (D234).
- [state/issues-channel.md](state/issues-channel.md) — the controller side of the issues channel
  (D165): `error` means the environment can't start, the stored and live producers, the four
  SSH-transport warnings and the web editor's one, the grace that keeps bring-up quiet, how a `detail`
  is written to the budget that clamps it and where that is measured, the
  `status == error` always-explains-itself invariant, why `errored` does not read the projected
  channel, and the clear rules.
- [state/storage-and-metadata.md](state/storage-and-metadata.md) — the on-disk layout: the pool
  nested per project (D122), the env folder's `home/` / `sidecars/` / `work/` tiers (D096),
  `ensure_env` and the per-tier chown policy, enumeration under the nested layout, and the small
  deployment-wide files beside it — KubeCoder's CA, the repo MRU, the notification cursors, the minted
  client credentials and the timers.
- [state/ssh-host-identity.md](state/ssh-host-identity.md) — the controller-owned SSH host key and
  its step-ca certificate (D218): a key per env with a `stepCa` and one shared by all without
  (D324), where they live and why a key raises where the certificate re-signs, the `step` call with
  the root the deployment must name and the password that leaves with its scratch dir, the pod-start
  poke and the renewal tick that share one path, and what each failure costs.
- [state/certificate-authority.md](state/certificate-authority.md) — KubeCoder as its own CA where the
  deployment has no HTTPS proxy (D326): the root that people install and the second certificate that signs
  in its place, the limit both carry, why the root's key is gone once it has signed, one root for each DNS
  suffix, where they are kept, and why a read that fails makes no new one.
- [state/https-certificates.md](state/https-certificates.md) — the certificate that this CA makes for each
  env with a port that asks for HTTPS: for the one host the env is reached at, seven days long, its key kept
  nowhere, the waiting worker and the 60 s tick that share one path, and what a failure costs.
- [state/shared-home-provisioning.md](state/shared-home-provisioning.md) — what the controller
  creates and owns in `<zfs>/system/home`: the reconciling top-directory chown, the per-env overlay
  mountpoints pre-created there, the empty-root-owned stub sweep, and why a mountpoint that cannot
  be created is logged rather than raised.
- [state/metadata-record.md](state/metadata-record.md) — the per-env `metadata.json`: its fields,
  how `opSetAt` turns an op into an op *instance*, the atomic write and its fixed temp name,
  per-env serialization of mutations (D129), and the forward-only last activity (D287).
- [state/metadata-repair.md](state/metadata-repair.md) — a record that does not validate is
  quarantined and reseeded rather than raised (D129): why the seam is the read, corruption vs an IO
  failure, what the reseed salvages and what it refuses to invent, the one consumer that may not
  read an unreadable record as an absent one, why the repair publishes for
  itself, and the `quarantinedAt` marker that keeps the boot roll off it.
- [state/pod-alive-marker.md](state/pod-alive-marker.md) — `podAliveAt`: what counts as alive, who
  stamps it and from what evidence, why both exclusions are load-bearing, that `set_op` clears it
  and nothing else does, and its binding to the op instance — the invariant the stuck-env pass and
  the departure detector both rest on.
- [state/ready-watermark.md](state/ready-watermark.md) — `restartsAtLastReady`: the per-container
  restart position recorded at the last observed Ready and the pod uid it names, why it is a durable
  *input* to a live crash-loop verdict rather than a stored one, why it re-stamps where the pod-alive
  marker is one-shot, why pod **identity** invalidates it where `set_op` does not, and the gates that
  keep a steady-state Ready env off the apiserver and the disk.
- [state/shared-repos.md](state/shared-repos.md) — shared project repos as state (D122): clone-once
  into `repos/<repo-slug>/`, what makes a copy dead weight, why the primary checkout never is (D197)
  and why a recovery env's copies are neither reported nor deleted, the project-wide index built once
  per request that fails safe, bulk cleanup as the only deletion path, and why git in the pod is the
  collector (D198).

## Kubernetes (`kubernetes/`)

- [kubernetes/imperative-client.md](kubernetes/imperative-client.md) — `K8sClient`: why every per-env
  object is created here and not by the chart (D022/D051), the Role's shape and the RBAC-authoring
  verbs it deliberately lacks, the 30 s per-call
  deadline, the idempotent applies, `create_pod`'s keep-live / replace-dead rule and its two distinct
  name-not-free failures, the `metrics.k8s.io` reads as the one **tolerant** pair (why an unanswered
  read is absent rather than an error, and never retried), and one log line per mutating operation.
- [kubernetes/pod-composition.md](kubernetes/pod-composition.md) — the env Pod: the dev container as
  the profile's raw spec (D030), every container running as the configured home uid (D056) and the
  three root carve-outs, the sandbox AppArmor profile stamped over an authored one on the dev
  container and every tool sidecar (D294), stamped placement, the pod-level fields (`shareProcessNamespace`,
  `enableServiceLinks: false` D105, D136), its controller-internal annotations, the timer overflow
  lease among them, the memory-request zeroing that
  makes the count cap the only scheduling gate (D124), and the two image classes: facility images
  composed by digest with a recorded-digest fallback, and no pull policy forced (D274).
- [kubernetes/env-configmap.md](kubernetes/env-configmap.md) — the per-env ConfigMap as the worker
  input contract (D003): `env.json` as a serialized `WorkerEnvConfig`, what composition resolves
  rather than copies — including the deployment-gated `codeTunnel` and `sshd` blocks and the composed
  ports, services, host, DNS name and memory limit, and the sandbox profile the pod was stamped with — why
  the file is a compose-time snapshot rather than a
  live view (D260), the per-in-use instruction projection (D147), and the `tool-activation.json`
  second key.
- [kubernetes/worker-delivery.md](kubernetes/worker-delivery.md) — the worker reaches the pod as a
  read-only `scratch` ImageVolume with no staging init (D121), the image root that *is* `bin` and
  the two paths it lands at, the VS Code extension as a second dev-container-only ImageVolume
  (D095), and both references as the app's pins, composed as written.
- [kubernetes/mounts.md](kubernetes/mounts.md) — the volume inventory: the dev container's base
  mounts and which are shared onward, its two conditional dev-only ones (the builder socket and the
  memory-backed sshd volume) and the `secretFiles` one shared onward, shared runtime scratch, where
  its `/tmp` sticky bit comes from and the exec sockets in it, service data, the shared-repo
  overmounts (D122) and the four container classes that carry them, why no container holds a
  Kubernetes credential (D136), and disjoint-by-construction volume names.
- [kubernetes/home-and-overlays.md](kubernetes/home-and-overlays.md) — the home stack as mounted: the
  three tiers and which dirs persist (D096/D115) — system, profile, manifest and toolchain, each list
  its owner's (D308) — the per-pod `.kube` the kubeconfigs land inside and the stubs it exists to
  prevent, what is rejected and what is a silent dedup, a profile's list held to it at config load,
  the home-seed init's once-if-absent dotfiles (D116) and the sticky bit it sets on the shared
  `/tmp`, and the managed Claude policy the policy-render init renders outside the home, read-only to
  the agent (D137).
- [kubernetes/pod-env.md](kubernetes/pod-env.md) — environment variables: the dev container's
  platform block, plain `env` declared at two levels and merged (D167), the deployment-wide catalog
  secrets and plain values every env's dev container receives and the repo's precedence over them
  (D275, D280), the
  `KUBECODER_*` block
  projected natively onto tool sidecars and how an existing env picks it up (D181), the env id
  alone on a service sidecar, and the trust boundary that draws.
- [kubernetes/sidecars.md](kubernetes/sidecars.md) — sidecar composition and the init order: service
  sidecars as raw container YAML (D029) and what is composed onto them — `/work` for a `mountWork`
  service, the env id on every one (D289), a selector's own `resources` laid over the catalog's — the
  two tool-sidecar authoring forms (D078/D115) and the controller-authored exec-daemon command
  neither of them declares, tool-container parity (D117),
  the samba sidecar, and the image-builder sidecar (D199) — its two-key gate, its two-mount set and
  the `workingDir` pin that survives `--cleanup`.
- [kubernetes/secrets-and-kubeconfig.md](kubernetes/secrets-and-kubeconfig.md) — catalog secrets
  projected by reference, never minted (D031/D018), the one read of the per-env control Secret under
  its two postures (only an absence mints; an unreadable Secret fails the bring-up), the manifest's
  `secretFiles` keys as whole-mounted `0440` files at `/run/secrets` on the dev container and every
  tool sidecar, never also the manifest's own variable (D279), and the kubeconfig files the
  deployment declares, with their tri-state grants (D085) and what the config load
  refuses about a declaration.
- [kubernetes/secret-checksums.md](kubernetes/secret-checksums.md) — how a changed secret reaches a
  running env (D312): the values a pod reads only at its start (variables, `envFrom`, `subPath`
  kubeconfigs; never `secretFiles`), the keyed checksum of each on the pod and why a plain hash would
  not do, the one place a catalog value is read, stamping ahead of the create, what the starting
  controller takes for a change, and what it cannot compare and leaves up.
- [kubernetes/env-exposure.md](kubernetes/env-exposure.md) — how an environment is named and
  exposed: the one host it is reached at, its name or its IPv4 address, worked out in one place
  (D323), the `exposure` block's DNS suffix and its two annotation-template maps, all three optional
  (D245), what is refused without a suffix, the load-time validation that refuses an
  out-of-bounds suffix, a malformed annotation key or a template that does not render, why both
  Service kinds are re-stamped by **merge** on every reconcile (D246), and why the read model's
  `dnsName` is derived and never read back off a live object.
- [kubernetes/https-offload.md](kubernetes/https-offload.md) — HTTPS for a port that asks for it
  (`sslOffload`, D086): the one condition that says who ends it, an HTTPS proxy or the env's worker, and
  what each way makes of the link, the env Service's target and plain HTTP; the worker's numbers and the
  limit of 40; the front Services, their marker label, and
  why they are reconciled as a set, by bring-up alone.

## Surfaces (`surfaces/`)

- [surfaces/change-reconciler.md](surfaces/change-reconciler.md) — the change chokepoint:
  `ChangeReconciler` as the single answer to "did this env change?" and the seven producers that
  call it, why the controller publishes state and no display decision (D225), the one
  whole-`Environment` change gate each hub holds instead of per-field triggers (D166) and the
  in-use instant the reconciler holds back from it (D287),
  derive-and-publish as one unit under the single global lock and the one-way lock-ordering
  invariant it rests on (D130), and the two vanish paths — the reconcile one confirming the record is
  off the share before it announces a departure — plus the two publishes reached from outside the
  transition machinery and the one wake that publishes nothing.
- [surfaces/fleet-stream.md](surfaces/fleet-stream.md) — surface ①'s fleet-wide client stream,
  `GET /stream`: how it differs from the per-env one, no environment on connect and the client's own
  fetch as the reconcile (D024), per-env coalescing latest-wins and the departure that rides once
  (D025), the bounded in-memory notification log, the controller-held per-client cursor on the share
  with the three cases it degrades through rather than refusing a connect (and the one of them that
  is a fault and says so), the enrollment channel
  that is env-less, coalesced by request id and seeded on connect so no parked request is stranded,
  the session channel that carries an env's whole session set on a frame of its own rather than on
  the projection (D233), the timer channel fed from the timer store's commits, and the usage channel
  every poll feeds, ungated, seeded from the poll's own reading.
- [surfaces/usage.md](surfaces/usage.md) — the Claude subscription's usage poll behind `GET /usage`
  and the fleet stream's usage channel: a fixed 10-minute poll of the OAuth usage endpoint on the
  shared credential's access token, never refreshed and never from session frames (D299), what a
  poll reads of the credential and keeps out of every log, the body it accepts, the backoff and
  `Retry-After`, and the endpoint's whole answer carried raw and sent after every poll (D311), with
  what is done to one that would not serialise.
- [surfaces/env-state-stream.md](surfaces/env-state-stream.md) — surface ①'s per-env pushed
  environment state (D216): the SSE route an in-pod client holds instead of re-reading, the hub fed
  from the reconciler's chokepoint and its own whole-`Environment` change gate, the rename and
  repo-cleanup routes driving the reconcile nothing else would (D222), the coalescing slot that
  keeps a publish non-blocking under the reconciler's lock, the connect snapshot as the whole
  recovery path, the second consumer that takes the subscription and writes no frames — a held ①
  `wait` — and the connect refusal that tells an absent env from an unreadable record.
- [surfaces/worker-client.md](surfaces/worker-client.md) — surface ③ outbound: what the control
  client is for and what it is not, stateless per-call re-resolution, sessions, the headless drive
  proxy (D149/D150), the project-command proxy (D152), the editor-token read that keeps and logs
  nothing of the token, the two pushes and what a failed one costs,
  and the error mapping, with the headless create's relayed refusals.
- [surfaces/project-list.md](surfaces/project-list.md) — `GET …/projects` answered off the share in
  every env status, no worker call: a running env walks the repos its pod was composed with (the env
  ConfigMap's `repoDirs`, shared clones found through the pod's mounts), every other env its declared
  repos, and a `project.yaml` reader that follows `kc`'s.
- [surfaces/launch-cwds.md](surfaces/launch-cwds.md) — `GET …/sessions/cwds` computed off the share
  in every env status, no worker call, by the worker's rule (D309): the inputs per status as the
  project list reads them, a repository found in pod-path space and never outside `/work`, and git
  run on the git directory found that way, its fsmonitor off and each run under a timeout.
- [surfaces/env-files.md](surfaces/env-files.md) — an env's `/work` read, listed, found, written and
  deleted straight off the share, never through the worker, so a stopped env answers alike (D288):
  the pod's view built from pod composition's own mount derivation and the on-disk manifest, links
  resolved in pod-path space then re-walked `O_NOFOLLOW` at use, the bounded glob walk, and writes —
  held on the lifecycle gate, refused where bring-up clones, atomic by same-directory rename, owned
  by the home uid.
- [surfaces/notifications.md](surfaces/notifications.md) — the worker's server→client SSE stream
  (D074): the two forwards and the refresh's one further consumer (the pod-start SSH host-identity
  push), this channel's ownership of the worker-status cache entry (D097/D099), the env's last
  activity it records on every pull and in-use eviction (D287), and the per-env subscriber and its
  manager.

## Timers (`timers/`)

- [timers/store.md](timers/store.md) — how the controller holds per-project scheduled prompts: the
  project named by `repo` and compared by slug, the env-scoped family resolving it from the env's
  record, the one `system/timers.json` read once and written under one lock, the two run logs kept
  beside it in `system/timer-logs/` and read through the timer (D281), the unreadable file
  that refuses writes, the create rule shared with repo and rename validation and held at the read,
  the deployment zone `cron` is read in and how a cron crosses a DST change as Vixie cron does
  (D272), the fields an older file reads without and the stored-only `runningScheduled`, and the
  commit observer that feeds the fleet stream.
- [timers/schedule.md](timers/schedule.md) — the timer loop: the minute tick behind the boot upgrade
  roll, the pass that consumes the latest due occurrence (at most one missed), the overlap consume
  that records nothing, run now and its in-lock `409`, one-off retirement a week after the last run,
  a one-off's failed run retried hourly three times and then held in the error state (D304), the
  timers' boot pass over runs a restart lost, each guarded apart, as the first of the prompt
  runner's passes, and what shutdown cancels.
- [timers/runs.md](timers/runs.md) — one run, the `PromptRunner` timers and prompt runs share: an
  owner's request, label and progress reports, the boot-pass gate, an environment or a skip, never
  retried by the runner (D268), a scheduled run's start above the cap on an overflow lease (D283)
  and its first-in, first-out wait for a slot (D284), the pick over the environments no client
  manages (D297) in visible-name order and the live session read rather than the cache, per-run
  claims, starting a stopped env with the start's own admission check as the capacity probe, the
  in-process headless turn and its reason mapping and result clamp, the conversation id and whole
  log read before the session ends, the stop at the run's end — guarded for an env the run started,
  forced and recorded for one on a lease — the end as a timer's record, and a run that raises:
  settled from how far it got, ending `controller-error`.
- [timers/prompt-runs.md](timers/prompt-runs.md) — a timer's run on demand with no timer
  (`POST /prompt-runs`), which never takes an overflow slot or waits: the shared validation and
  random run id, the in-flight file in
  `system/prompt-runs/`, the standalone boot pass, the outcome as `PromptRunOutcome`, and its
  best-effort webhook delivery held in memory only (D282) with the fixed retry schedule.

## Design owned by adjacent scopes

Controller-relevant design that deliberately lives outside this scope, because it spans subprojects
or describes the system as a whole:

- [controller-ingress.md](../../docs/platform/controller-ingress.md) — the nginx sidecar shipped in
  `controller/ingress/`, whose `proxy_buffering off` carries the SSE relay, whose `proxy_redirect
  off` lets the tunnel `vscode://` 307 through untouched, and whose timeout ladder outlasts both a
  long `kc project` command and a held `wait`.
- [node-placement.md](../../docs/platform/node-placement.md) — the taint, the toleration and the
  labels the composed pod is stamped with (D044), or the controller's own node without any (D318).
- [shared-home.md](../../docs/platform/shared-home.md) and
  [samba-work-share.md](../../docs/platform/samba-work-share.md) — the shared-home and work-share
  features end to end; this scope owns only their controller-side composition.
- [pod-internal-trust.md](../../docs/platform/pod-internal-trust.md) — what a process inside an env
  pod is trusted with, and what it is not.
- [kubecoder-contracts](../../packages/kubecoder-contracts/docs/index.md) — the wire models, the
  `.kubecoder/config.yaml` parse-time rule set, and the surface-③ route fixture.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. An entry has to let the right doc
surface for a change **without being opened**, so name the actual subjects and decisions, not the
folder. Add a line when a doc is added, delete it when a doc is removed — no stale links, no
tombstones. A doc that is not linked here is a doc that will not be read.
