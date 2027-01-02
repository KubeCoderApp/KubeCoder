# The test harness is a shipped module

The fakes, builders and sample data that stand a realistic controller up are **not** test-local.
They live in `src/kubecoder_controller/testing.py`, an importable module of the installed package;
`tests/conftest.py` is a re-export shim over it. How the suite that consumes it is organized is
[testing.md](testing.md).

Shipping in `src` is deliberate: a **sibling subproject can drive the real controller app
in-process**. The bot does exactly that — it declares `kubecoder-controller` as a *dev-only*
dependency (never a runtime one; at runtime it only ever talks HTTP) and drives its own real
`ControllerClient` against the real controller ASGI app over an httpx `ASGITransport`, catching a
one-sided route, method or status rename that a suite mocking the transport structurally cannot. So
this module is a public contract: renaming a symbol here breaks another subproject's suite.

## The front door: `build_controller_app`

It returns a `ControllerApp` dataclass bundling everything a driver needs to seed and drive: the
wired FastAPI `app`, its `context`, the in-memory `core`, the `metadata_store`, and the `config` and
`settings` the app runs with. Exactly one of two modes must be selected — passing both or neither
raises `ValueError`:

- **`metadata_store=`** — the caller brings its own store, and usually its own config and settings.
- **`root=`** — the helper synthesizes a `MetadataStore(root / "zfs")` plus a sample config and
  settings, so a caller outside the controller needs nothing but a `tmp_path`.

`config`, `settings` and `core_v1` are independent overrides in either mode; anything else forwards
to `make_context`.

## Building the runtime

- **`make_context(config, settings, metadata_store, …)`** wires a complete `ControllerContext` out
  of fakes, composed **identically to the production root** — including the single `on_change` hook
  in its real order (pod-alive observation, last-Ready watermark observation, departure detection,
  reconcile, notification subscription). It re-aligns the config's ZFS mount path to the metadata store's temp root so
  storage and metadata write to the same tree, and seeds the catalog Secret unless the caller
  supplied one. Every optional seam — `core_v1`, `metrics_v1`, `repo_items`, `git`,
  `watch_factory`, `clock`, `exit_fn`, `notifications_stream`, `stuck_env_clock`, `executor`,
  `fleet_hub`, `reclaim_client`, `enrollments`, `timer_clock`, `webhook_transport`, `usage_clock` —
  falls through to the production default when omitted, so a test overrides one seam without opting
  out of the real composition. `registry` and `usage_transport` are the exceptions: omitted, the
  digest lookups run against an empty `FakeRegistry` and every call of the usage poll fails as
  unreachable, so no test reaches the network.
  The `K8sClient`'s waits run on a `VirtualClock`, which only a sleep moves, so a wait that reaches its
  cap costs no real time. KubeCoder's [own address](architecture/own-address.md) is the sample
  config's; over a config whose `externalBaseUrl` is empty a test makes it come, change or go with
  `context.own_address.observe(...)`.
  `timer_clock` is the one clock of the timers, the prompt runner, the timer scheduler and the
  prompt runs: the moment a create stamps, the `now` a pass reads, which a test drives through
  `timer_scheduler.tick_once()`, and a run's `endedAt`. `webhook_transport` is the transport the
  webhook client rides, so a test answers a prompt run's deliveries in process; omitted, a delivery
  rides httpx's own transport, as in production. `usage_transport` answers the
  [usage poll](surfaces/usage.md)'s call to the endpoint in process, and `usage_clock` is the poll's
  clock — the `now` a token's `expiresAt` is held against and a reading's `takenAt`; the poll calls
  out only once a test has written a credential into the temp share's shared home, since none is
  seeded. `enrollments`
  is how a test narrows the pending enrollment set — a fake clock to age a request past its TTL, a
  capacity of one to reach the cap —
  and it is assigned onto the fleet hub here exactly as the production root does, so a recording hub
  sees the same connect seed a real subscriber gets. The usage poll is wired onto the hub the same
  way — its `publish=` the hub's `publish_usage`, the hub's `current_usage` its reading — so a
  composed `/stream` connect opens with the usage frame, `no-reading-yet` until a poll has run. **`booting=`** is not one of those seams: it
  picks which *moment* of the lifespan is composed. The default composes a **booted** controller,
  closing the [departure detector](lifecycle/departure.md)'s boot window exactly where the
  lifespan closes it, because a test driving the composed hook has no lifespan to close it and a
  disarmed detector answers every departure test with silence; `booting=True` composes the context as
  the process has it *during* boot, window still open, which is what the boot-race tests drive.
- **`make_store(...)`** builds just an `EnvironmentStore` and its `DeadWeightDetector` against the
  same aligned config, for a projection test that needs no app; **`storage_aligned_config`** is that
  alignment on its own.
- **`sample_settings(root)`** is a `Settings` rooted under `root`, carrying the two named surface-①
  clients in `SAMPLE_CLIENT_TOKENS` — `bot` holding `test-token` and `mcp` holding
  `mcp-test-token` — so a driver authenticates as the `bot` client with
  `Authorization: Bearer test-token`, and a second credential is on hand for asserting that two
  clients resolve to different names.

The sample corpus is `SAMPLE_CONFIG` (a `claude-dev` profile, a `postgres`/`minio` service catalog,
a toolchain, a whitelist, placement, a node cap), `SAMPLE_MANIFEST`, `SAMPLE_CATALOG_KEYS`,
`CATALOG_SECRET_NAME`, `PLACEMENT_NODE_LABELS` and `SAMPLE_DEPLOYMENT_ID`. Its container `resources`
blocks deliberately carry **both** shapes the composer's request handling must distinguish —
limits-only and an explicit request ([pod-composition.md](kubernetes/pod-composition.md)). Its exposure
annotations name `{host}`, so a deployment without a DNS suffix is the sample with an empty `exposure`
block, and the sample less its suffix alone is refused.

## Seeding state

- **`write_env(store, env_id, repo, *, op=, manifest=, created_at=, op_set_at=, managed_by=)`** materialises a
  full env folder on the temp share: `metadata.json`, plus the on-disk manifest inside the primary
  repo checkout when one is given. This is how an existing env is seeded for read and lifecycle
  tests. It writes **no worker detail** — the record carries none, and the projection reads session,
  tunnel and setup from in-memory cache presence, so that is a separate seam.
- **`write_corrupt_env(store, env_id, raw=)`** is its counterpart for the poison record every reader
  of the share has to survive ([metadata-repair.md](state/metadata-repair.md)): it materialises an
  env folder whose `metadata.json` does not validate. `raw` is written verbatim so a test picks which
  half of the fault it drives — bytes that still parse as JSON, which the repair salvages identity
  from, or bytes that do not.
- **`git_checkout(repo, *, commit=, stage=)`** makes a real git repository at `repo`, or adds to
  one: each `commit` path written unless already there, added and committed under a fixed identity
  — no `commit`, no commit — then each `stage` path written and added. Paths are repo-relative and
  never globs. git runs with the test's own environment, so a test that keeps the host's git
  config out of the code under test keeps it out of the layout too; a missing git raises.
- **`session_entry(name, *, title=, status=, cwd=, session_id=, last_activity_at=)`** and
  **`write_session_registry(store, env_id, rows)`** are the other side of the session set: they
  build rows of the worker's own `runtime-state.json` and write the file where the worker would, so
  a test can drive the no-cache-entry branch a stopped env reads through
  ([state/status-derivation.md](state/status-derivation.md)). `title` is left **absent** by default
  — the shape of a row written before the field existed and of one whose derivation resolved no
  label, both of which the reader falls back to the name for. The state dir is the worker's, so the
  helper creates it; its absence is the fresh-env case, which answers no sessions.
- **`seed_worker_status(cache, env_id, *, tunnel_state=, tunnel_url=, sshd_state=, sshd_opens=,
  sshd_certificate_not_after=, editor_state=, editor_opens=, editor_port=, https_state=,
  https_certificate=, setup=, setup_final=, sessions=, in_use=, last_used_at=)`** is that
  seam: it builds
  a `WorkerStatus` and puts it in the `WorkerStatusCache`, which is what makes worker-derived detail
  appear in the projection. `in_use` defaults to `False`, so a seeded env projects its recorded last
  activity unless a test says otherwise. `sessions` is the one field here a test reads back through
  the fleet stream rather than through `Environment`; `session_view(...)` builds a row for it.
- **`seed_pod(core, env_id, *, phase=, ready=, deleting=, reason=, deployment_id=, uid=,
  container_statuses=, init_container_statuses=, disrupted_by=)`** puts a pod in
  the fake cluster as the apiserver would hold it — labelled `homelab.local/env-id` and named after
  the env — so it is visible to **both** the watch's list and an imperative read. Use it whenever a
  test needs the pod to be *real* rather than merely cached, since a confirming read against the
  apiserver is exactly what a cache entry alone must not satisfy. The two status lists are the
  status subresource verbatim, which is where a per-container restart position is read from; `uid`
  defaults to one derived from the pod name, so re-seeding an env's pod is the **same** pod observed
  again and only an explicit value makes it a replacement
  ([ready-watermark.md](state/ready-watermark.md)). `disrupted_by` adds the pod-level
  `DisruptionTarget` condition under that reason — `EvictionByEvictionAPI` is what makes a departure
  read as planned, `TerminationByKubelet` what keeps a node-pressure eviction an error
  ([lifecycle/departure.md](lifecycle/departure.md)).
- **`read_back_pod(body)`** turns a pod body the composer wrote into the `V1Pod` the real `kubernetes`
  client makes of it, through that client's own deserializer. `FakeCoreV1` serves a body as it was
  written, in the API's own spelling (`secretKeyRef`), so a test of code that reads a pod's **spec**
  passes its pod through this one first; otherwise it never meets the client's spelling
  (`secret_key_ref`), which is the one production reads.
- **`seed_secret_catalog(core, keys, *, name=)`** and **`fake_secret_catalog(...)`** stand up the
  catalog Secret, and their `keys` argument separates two failures that must never
  be confused: `keys=None` seeds no Secret, so the read 404s and the catalog is *unreadable*, while
  `keys=()` seeds a readable Secret with no keys, which fails the required-key check instead.

## The fakes

- **`FakeCoreV1`** stands in for `CoreV1Api`: the read paths plus the recording per-env CRUD the
  lifecycle and tunnel flows exercise. A read of an absent object raises a 404 `ApiException`, so
  the real `K8sClient`'s create-or-replace and tolerant-delete logic runs against it. Created
  objects land in `config_maps` / `secrets` / `services_named` / `pods_named`; deletions append
  `(kind, name)` to `deleted`, and each pod delete records its kwargs in
  `pod_delete_kwargs`. Pods are held as **one collection with two views**, so the fake cannot show
  the watch a pod an imperative get then 404s on. `linger_delete_polls` opts into modelling the real
  grace period: the deleted pod stays present and Terminating for that many reads while a recreate
  hits the "object is being deleted" 409.
- **`FakeMetricsV1`** stands in for the `CustomObjectsApi` the two `metrics.k8s.io` reads go through.
  Usage is seeded as k8s quantity strings, so the controller's parsing runs rather than being
  bypassed: `node_usage` maps a node name to its memory quantity (defaulted for the node
  `FakeCoreV1` serves allocatable for), `pod_usage` maps a pod name to its **per-container**
  quantities, since a `PodMetrics` object carries no pod-level total. A node or pod left out of
  those has no sample. `node_error=` and `pod_error=` are the unavailable metrics API, which must
  surface as *absent* rather than an exception
  ([kubernetes/imperative-client.md](kubernetes/imperative-client.md)); they are two arguments
  because the two tiers degrade independently, so one erroring while the other answers is a state a
  test has to be able to seed — and an empty `pod_usage` cannot express it, being an *available*
  read with no samples. Each read
  appends `(method, positional args, kwargs)` to `calls`, so a test can pin the group/version/plural
  asked for and the request deadline carried.
- **`FakeRepoFetcher`** returns a fixed `list[RepoItem]` for repo-discovery tests.
- **`RecordingGit`** records clone and checkout requests without touching git. Its one knob,
  `materialize=True`, makes `clone_if_absent` create a real `.git` directory and answer False on a
  second call, so the dedup and no-op paths are exercised; the default never touches disk and always
  reports a clone.
- **`RecordingReclaimClient`** records every unregister payload and answers with a configurable
  verdict — the reclaim sidecar is an external HTTP actuator, so a fake is correct at that boundary.
- **`FakeRegistry`** stands in for the registries a bring-up's digest lookup asks (D274), served
  through `httpx.MockTransport`: a `HEAD /v2/<repository>/manifests/<tag>` answers the digest
  `tags` maps `<host>/<repository>:<tag>` to, and 404 for anything else. `down = True` makes every
  request fail to connect, and `asked()` lists each request as the reference it asked for. Pass it
  as `make_context(registry=…)`, or hand its `http` to `ImageDigestResolver`; `sample_digest(seed)`
  mints a well-formed `sha256:` digest per seed.

## Executors: which one you pick is a claim about timing

**`InlineExecutor`** runs submitted work synchronously, so a test can assert on the result of an
async bring-up or teardown deterministically. It is the default, and it is **not** the production
shape. **`DeferredExecutor`** queues the work and runs it only on `run_pending()`, which models what
really happens: the job slot is acquired on the *worker* thread, so between `submit` and a pool
thread picking the work up there is an unbounded window during which nothing is in flight. An
argument that some event stays suppressed during that window cannot rest on the slot being held —
`InlineExecutor` would "prove" it by construction. Submit, assert nothing is in flight, feed the
events that must stay quiet, *then* `run_pending()`. The slot semantics themselves are
[lifecycle/gate.md](lifecycle/gate.md).

## What stays test-local, and why

The module holds what a consumer outside the controller could need; a helper that exists to make one
file's assertion possible stays beside it. In between sits `conftest.py`, which keeps what only this
suite uses, however many of its files share it: the three pytest fixtures (`config`, `settings`,
`metadata_store`), the store-race harness (`SlowReadStore` + `race`), `parked_watch` (the
watch-teardown contextmanager) and the autouse watch-thread guard beside it
(`no_watch_thread_outlives_the_test`, over `watch_thread_leak_guard` / `live_watch_threads` /
`assert_no_watch_thread_leaked` — [testing.md](testing.md)), `MovingStore`, `CountingCoreV1`,
`RecordingFleetHub`, `UnreadableSecretCoreV1`, `drive_sse` (the ASGI driver an endless SSE route
needs — [testing.md](testing.md)), and the opt-in samba and toolchain config blocks held out
of `SAMPLE_CONFIG` so they don't grow every composed pod a sidecar; `WritingGit` is local to
`test_environment_service.py`.

`RecordingFleetHub` is how a test asserts what reached a subscriber. It subclasses the real hub
rather than standing in for it, so the real change gate still runs: `handed` is every projection the
reconciler passed in, `published` the subset that rode a frame, plus `forgotten`, `notifications`,
`session_sets` — the sets that passed the session channel's own gate —
`errored()` — the envs whose published projection reached `error` — and `transitions(env_id)`, the
statuses that env's frames passed through with consecutive repeats collapsed, which is the list a
client would read lifecycle moments off. Pass it as `make_context(fleet_hub=…)` to record what the
*composed* hook publishes. The line matters
in one direction: pulling a single suite's helper into the shipped module hands it a public contract
and an external consumer it never needed.
