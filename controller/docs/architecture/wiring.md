# The composition root

How the controller is assembled: one function builds every collaborator, one dataclass holds them,
and everything downstream reads its dependencies off that dataclass. What *runs* those collaborators
— the lifespan, the daemon threads, the concurrency rules — is
[startup-and-daemons.md](startup-and-daemons.md). The boundary the API layer presents is
[api-boundary.md](api-boundary.md).

## `build_context` is the only place collaborators are constructed

`build_context(settings, config, k8s)` (`context.py`) constructs each collaborator exactly once and
returns a `ControllerContext` dataclass holding them. `main.py` builds it at startup after loading
and validating config and connecting to the cluster; `create_app` closes over it and shares it
across every request. Tests build the same shape from fakes
([test-harness.md](../test-harness.md)).

To add a dependency, thread it through `build_context` and add a field to `ControllerContext`. Never
reach for a module-level global or a lazily-initialised singleton: a second instance of the live
cache, the metadata store or a worker-status cache would silently split state that the design
assumes is shared. The wiring is explicit about that in one place — the same `WorkerStatusCache`
instance is handed to the notification manager that writes it and to the store that reads it, so the
projection reads exactly what the SSE path wrote (D044). `OwnAddress` is shared the same way, between
the watch that feeds it and every reader of a link to KubeCoder ([own-address.md](own-address.md)).
So is the `CertificateAuthority`, between the route that gives out the root and the service that signs the
environments' certificates, or two could each make a root
([certificate-authority.md](../state/certificate-authority.md)). It is `None` where the deployment has an
HTTPS proxy.

`ControllerContext`'s fields fall into five groups, and it is worth recognising the group rather
than memorising the roster:

- **ambient inputs** — `settings`, `config`, and the `K8sClient`;
- **state** — the metadata store, the live pod/Service cache, KubeCoder's own address, its certificate
  authority, the worker-status cache, the `EnvironmentStore` projection over them, the two
  state-stream hubs and the notification cursor store;
- **services the routes call** — environment, rename, sessions, projects, tunnel, repos, repo
  cleanup, capacity, timers, prompt runs;
- **background subsystems and their loops** — the watch, the stuck-env pass, tunnel reservations, the
  SSH host-identity service and its loop, the HTTPS certificate service and its loop, the prompt
  runner every run goes through, the timer scheduler and its loop, the upgrade roll, the pod-alive
  observer, the last-Ready watermark observer, the departure detector, the notification manager and
  the usage poll;
- **the process's shutdown mark** — one `ShutdownMark` per context, armed from uvicorn's signal
  handler and read by the stuck-env pass ([startup-and-daemons.md](startup-and-daemons.md));
- **owned resources the lifespan must close** — the bring-up executor and the `httpx` clients.

Everything from the environment service onward defaults to `None`, so a read-only context is
constructible without the lifecycle half; the lifespan and the routes that need one check for it
rather than assuming.

## Request → service → infrastructure

The layering is strict in one direction: a route calls a service, a service calls infrastructure,
and nothing calls back up.

**API layer** — `app.py` (routes, status codes, the `Location` header), `auth.py` (the bearer
dependency), `errors.py` (the problem+json handlers). Routes touch no cluster and no disk.

**Service layer** — the lifecycle and projection logic. `environment_service.py` (create / stop / kill
/ start / delete / reset / restart), `env_gate.py` (the per-env lifecycle gate, D127),
`rename_service.py`, `repo_cleanup_service.py`, `repos.py`, `capacity.py`; the credential lifecycle
`client_credentials.py` (the minted-credential store on the share) and `client_enrollment.py` (the
parked enrollment requests, process state); the timers `timers.py` (`TimerService`) over
`timer_store.py` (the timer store on the share); the prompt runs `standalone_runs.py`
(`StandaloneRunService`) over `standalone_run_store.py` (their in-flight files on the share), and
`prompt_run.py` (`PromptRunner`), the one run both they and the timers go through; the worker proxies
`sessions.py`, `projects.py`, `tunnel.py`; the env files `file_service.py` (`FileService`) and the
launch-cwd list `launch_cwds.py` (`LaunchCwdService`), both over `pod_paths.py` (an env's `/work` as
its pod sees it, on the share); the state derivations `store.py` (the `Environment` projection),
`storage.py`, `pod_alive.py`, `ready_watermark.py`, `departure.py`, `dead_weight.py`; the periodic
services `stuck_env.py`, `upgrade_roll.py`, `tunnel_reservations.py`, `ssh_identity.py`,
`https_certificates.py`, `timer_scheduler.py` and `usage.py` (`UsagePoller`, the subscription's usage
poll), beside `shutdown.py` — the one-way mark the first of them reads; and the outbound `webhooks.py`
`WebhookSender`, which delivers a prompt run's outcome, and the `change_reconciler.py`
`ChangeReconciler` plus the `NotificationSubscriptionManager` (`notifications.py`) and the two hubs
the reconciler feeds — `EnvStateHub` (`env_state_stream.py`) and `FleetStreamHub` (`fleet_stream.py`),
the latter over `NotificationCursorStore` (`notification_cursors.py`). `env_wait.py`
(`EnvWaitService`) reads the first of those hubs from the other side: it holds a lifecycle route's
response open, as a subscriber, until the env answers the caller's `wait`. `podcomposer.py` sits here
too — it turns config plus manifest into the Kubernetes objects the environment service applies.

**Infrastructure layer** — `k8s.py` is the *only* module that touches the `kubernetes` client;
`gitclient.py`, `worker_client.py`, `metadata.py`, `live.py` (the cache the watch feeds),
`own_address.py` (`OwnAddress`, fed by it too), `certificate_authority.py` (KubeCoder's CA on the
share), `watch.py`, `manifest_reader.py` and `image_digests.py` (the bring-up's registry digest lookup
and its cache ConfigMap, D274). Beside them sit the pure derivations that carry no I/O and are shared
across services: `status.py` (the op × pod truth table), `layout.py` (the single on-disk env-layout
derivation, D122), `naming.py` (env-id generation and every derived object name), `path_glob.py` (the
env file find's glob automaton), `constants.py` (the labels stamped on every per-env object, D046),
and `quantity.py` (Kubernetes memory arithmetic).

That last group is where a reinvented helper is most likely to appear. A path under the ZFS root, an
object name, a label selector or a memory comparison already has exactly one derivation — use it,
because a second one drifts and the drift only shows up on a live cluster.

## Seven `httpx` clients, four timeout regimes

The controller keeps long-lived clients on the context rather than opening one per call, and the
split between them is **timeouts**, not tidiness. A single shared client cannot serve a 15-second
request and a ten-minute build.

| Client | Used by | Timeout |
| --- | --- | --- |
| `http_client` | the GitHub API, for repo discovery | `GITHUB_TIMEOUT_SECONDS = 15.0` |
| `worker_http_client` | every buffered worker call — sessions, tunnel, rename push | `WORKER_TIMEOUT_SECONDS = 15.0` |
| `sessions_stream_http_client` | the headless response SSE passthrough | `STREAM_TIMEOUT` — 5 s connect, **60 s read** |
| `notifications_http_client` | the per-env worker notification SSE subscriptions | `STREAM_TIMEOUT` |
| `project_worker_http_client` | `kc project setup/build/test/lint` | `PROJECT_COMMAND_TIMEOUT` — 5 s connect, **600 s read** |
| `webhook_http_client` | a prompt run's webhook delivery ([prompt-runs.md](../timers/prompt-runs.md)) | `ATTEMPT_TIMEOUT` — 10 s, passed on each attempt |
| `usage_http_client` | the usage poll's call to the OAuth usage endpoint ([usage.md](../surfaces/usage.md)) | `USAGE_TIMEOUT_SECONDS = 15.0` |

The two long regimes exist for opposite reasons. **`STREAM_TIMEOUT`'s 60 s read** is roughly three
times the worker's 20-second heartbeat, so a quiet-but-alive stream survives the gap between
heartbeats while a genuinely stalled one still dies. **`PROJECT_COMMAND_TIMEOUT`'s 600 s read** is
there because a project command is the one buffered worker op that blocks for the full runtime of a
user command — a cold-pod `setup` or a real test suite runs for minutes. The worker holds the
connection idle and returns one buffered JSON body, so this read timeout is the *only* ceiling on a
command's duration. Both keep a short connect timeout, so an unreachable worker still fails fast to
a `502` instead of hanging for the read window. The webhook client is its own, built with httpx's
defaults: each attempt passes its own timeout, and it follows no redirects, so a `3xx` counts as a
failed attempt.

Two more clients are not on this list, and both are **synchronous**, which is why the lifespan
closes them without awaiting: the tunnel-reclaim sidecar actuator's, and the bring-up's registry
digest lookup's (`ImageDigestResolver`), whose timeout is set per request — each lookup gets what
is left of its bring-up's 5 s budget, `LOOKUP_BUDGET_SECONDS`
([pod-composition.md](../kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274)).
