# The surface-① route table

Every route `create_app` declares — 66 of them — with its authorization class and its success shape.
The principle behind the surface is [api-boundary.md](api-boundary.md), which also explains why each
operation shape carries the code it does; the guard that enforces the auth column is
[auth.md](auth.md); the three open redirects have their own doc,
[redirect-routes.md](redirect-routes.md).

The **auth** column names the principal class a route admits (D102). *operator* is any named
client's credential only. *operator · env `<action>`* additionally admits **that** environment's own
self-action token. *open* declares no guard at all and answers without a bearer.

The contracts package ships a route inventory of its own
([route-inventory.md](../../../packages/kubecoder-contracts/docs/route-inventory.md)). That one
covers **surface ③**, the controller→worker contract, and is fixture-checked from both sides.
Different surface, different table — nothing here is cross-checked against it.

## Health

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /healthz` | liveness; a constant body | open | `200` |
| `GET /readyz` | the bring-up truth: config, k8s reachable, cache synced, watch threads alive | open | `200`, or `503` when any check fails |

## Environments

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments` | list, optionally filtered by `status`, `repo` and `managedBy`, in the fleet's own envelope — `items` plus the `unprojectable` env-ids it could not project ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md#a-read-fault-is-a-degradation-not-a-departure)) | operator | `200` |
| `GET /environments/{envId}` | one environment snapshot; optional `wait=ready\|settled` + `waitMs` hold it until the env is there | operator · env `read` (D184) | `200`, `404` only where the share holds no record, `503 environment-unreadable` where it holds one that would not read |
| `GET /environments/{envId}/state` | that snapshot **pushed**: an SSE stream carrying the whole `Environment` on connect and on every change ([env-state-stream.md](../surfaces/env-state-stream.md)) | operator · env `read` | `200` `text/event-stream`, or before the first byte `404` only where the share holds no record, `503 environment-unreadable` where it holds one that would not read |
| `GET /environments/{envId}/image-drift` | the live pod's digest-composed images — each container's, and the local-home image volume's — whose tag now resolves to another digest (`stale`) or got no answer (`unchecked`), one `{kind, name, image}` row for both lists, asked of the registry at the call under the bring-up's 5 s budget, nothing cached (D274) | operator · env `read` | `200` `ImageDrift`, both lists empty with no pod; `404` / `503 environment-unreadable` as the snapshot |
| `GET /stream` | the whole fleet **pushed**: one SSE stream of `state` / `gone` / `sessions` / `notification` / `enrollment` / `timer` / `timer-gone` / `usage` frames, no env snapshot on connect — though the enrollment, session, timer and usage channels are seeded ([fleet-stream.md](../surfaces/fleet-stream.md)) | operator | `200` `text/event-stream`, always — nothing is looked up |
| `POST /environments` | create from an `owner/Name` repo, optionally managed by the caller and named, and schedule bring-up; optional `wait`, `waitMs` | operator | `202` + `Location` |
| `POST /environments/{envId}/stop` | tear the pod down, keep folder/Service/IP | operator · env `stop` | `200` if already stopped, else `202` |
| `POST /environments/{envId}/kill` | force-tear the pod down at zero grace — the wedged-env escape hatch (D111) | operator | `200` if already stopped, else `202` |
| `POST /environments/{envId}/start` | bring the pod back up under the existing folder; optional `wait`, `waitMs` | operator | `200` if already running, else `202` |
| `DELETE /environments/{envId}` | schedule full teardown | operator | `202` |
| `POST /environments/{envId}/reset` | clear the env folder down to `metadata.json` and re-provision under the same env-id; `stopped` only; optional `wait`, `waitMs` | operator | `202` |
| `POST /environments/{envId}/restart` | apply the env's on-disk config by recreating its pod, refusing before any mutation if it does not compose; `running` only; body-less; optional `wait`, `waitMs` | operator · env `restart` | `202` `Environment`, always |
| `POST /environments/{envId}/manifest-check` | restart's composition check on a sent `{repo, manifest}`, composed as this env with `repo` as the primary; any status, nothing read off the checkout, nothing written ([restart.md](../lifecycle/restart.md#step-2-on-its-own-the-manifest-check-d302), D302) | operator · env `check` | `204`; restart's `422` / `503 secret-catalog-unavailable`; `404` |
| `POST /environments/{envId}/repos/cleanup` | delete every dead-weight repo copy the detector found; body-less | operator | `200` `RepoCleanupResult` — the `Environment` plus the `removedCopies` it removed; `409` when a copy was left in place |
| `POST /environments/{envId}/rename` | set the display name, then best-effort push it to a live worker (D112) | operator · env `rename` | `200` `Environment` |

## Files

An environment's `/work` as its dev container sees it, answered off the share whether or not a pod
exists ([env-files.md](../surfaces/env-files.md)).

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments/{envId}/file` | read one file by its absolute pod `path`, at most 16 MiB | operator | `200` raw bytes, header `KubeCoder-Content-Sha256` |
| `PUT /environments/{envId}/file` | write one file from the raw body — overwrite, or create with missing parents; optional `expectedSha256` | operator | `204`, header `KubeCoder-Content-Sha256` |
| `DELETE /environments/{envId}/file` | delete one file; never a directory | operator | `204` |
| `GET /environments/{envId}/files` | one page of a directory, directories first; `path`, `offset`, `limit` | operator | `200` `FileListing` |
| `GET /environments/{envId}/files/find` | one page of the files whose pod path matches a glob; `pattern`, `offset`, `limit` | operator | `200` `FileFindResult` |

## Code tunnel

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `POST /environments/{envId}/tunnel` | start the worker's tunnel | operator | `200` `TunnelStatus` |
| `GET /environments/{envId}/tunnel` | poll it | operator | `200` `TunnelStatus` |
| `DELETE /environments/{envId}/tunnel` | stop it | operator | `204` |
| `GET /environments/{envId}/tunnel/open` | redirect to the worker's `vscode://` deep link (D089) | open | `307`, or a bare `404` |

The three guarded routes are a per-env proxy to the worker; the surfaced `url` is rewritten to the
open redirect above at this route layer and in the projection, never in the service
([redirect-routes.md](redirect-routes.md), [worker-client.md](../surfaces/worker-client.md)).

## SSH transport

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments/{envId}/ssh/open` | redirect to the env's `vscode://…/ssh-remote+ubuntu@<host>/…` deep link, which the controller builds (D089) | open | `307`, or a bare `404` |

The transport carries no guarded route at all: it is deployment-wide with no start/stop, so the only
thing surface ① offers is this redirect and the `capabilities.sshd` block on the env snapshot
([redirect-routes.md](redirect-routes.md), [ssh-host-identity.md](../state/ssh-host-identity.md)).

## Web editor

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments/{envId}/editor/token` | the env's editor token, read from its worker on every call | operator | `200` `EditorToken` |

The editor has no start, stop or open route: the worker runs it in every env, and surface ① offers
its token here and where it is in the `capabilities.editor` block on the env snapshot
([worker-client.md](../surfaces/worker-client.md)). Operator-only, so the env's own self-action token
is refused it.

## Sessions

Every route here but the launch-cwd list is a stateless proxy to the worker; that one the controller
computes off the share, in every env status ([launch-cwds.md](../surfaces/launch-cwds.md)). `mode`
rides through the response models, so
interactive and headless sessions share the list, status and end operations. An env's session **set**
also reaches fleet-wide clients without a route at all, on the fleet stream's
[session channel](../surfaces/fleet-stream.md#the-session-channel-d233).

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments/{envId}/sessions` | list the env's sessions | operator | `200` |
| `GET /environments/{envId}/sessions/cwds` | the launch-cwd candidates + the env's configured launch folder | operator | `200` |
| `POST /environments/{envId}/sessions` | start an interactive session at an optional `cwd` (D104), optionally seeded with its first instruction (D257) | operator | `200` `SessionOpResult` |
| `GET /environments/{envId}/sessions/{name}` | unified status snapshot; optional `waitMs` wake-on-idle | operator | `200` `StatusSnapshot` |
| `DELETE /environments/{envId}/sessions/{name}` | end it | operator | `204` |
| `POST /environments/{envId}/sessions/headless` | create a headless session; the create fields forward verbatim | operator | `200` `StatusSnapshot` |
| `POST /environments/{envId}/sessions/headless/{name}/messages` | send a turn | operator | `202`, no body |
| `GET /environments/{envId}/sessions/headless/{name}/response` | SSE passthrough of the turn's output; `waitMs`, `offset`, `format` | operator | `200` `text/event-stream` |
| `GET /environments/{envId}/sessions/headless/{name}/log` | read the session log; `head`, `tail` | operator | `200` `SessionLogResponse` |
| `POST /environments/{envId}/sessions/headless/{name}/interrupt` | interrupt the in-flight turn | operator | `204` |

## Projects

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /environments/{envId}/projects` | the env-wide project list | operator | `200` |
| `POST /environments/{envId}/projects/{verb}` | run `setup`/`build`/`test`/`lint`, optionally for one `project` (D152) | operator | `200` `ProjectCommandResult` |

The `{verb}` is proxied one-for-one rather than validated here, so an unknown verb is the worker's
404. A command that runs and fails is still a `200` — see [api-boundary.md](api-boundary.md).

## Clients — the named-client credential lifecycle

Both halves of the named-client set ([client-credentials.md](client-credentials.md)), plus the
bootstrap a machine holding no credential uses to obtain one
([client-enrollment.md](client-enrollment.md)).

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /clients` | list every named client, each carrying the `source` that says whether it is chart-provisioned or store-minted | operator | `200` |
| `POST /clients` | mint a credential for a named client and return it — the one time anything sees it | operator | `200` `MintedClientCredential`, `409` on a static name or an unreadable store |
| `DELETE /clients/{name}` | revoke a minted record, effective on the next resolve | operator | `204`, `404` with no record, `409` on a static name or an unreadable store — the store refusal lands ahead of the `404` |
| `POST /clients/enrollments` | park a request from a machine holding no credential; returns its id and verification code | open | `200` `ClientEnrollmentTicket` |
| `GET /clients/enrollments/{requestId}` | the poll: `pending` / `approved` (carrying the credential, once) / `denied` / `gone` | open | `200`, always |
| `POST /clients/enrollments/{requestId}/approve` | mint against a parked request | operator | `204`, `404` when it is no longer pending, `409` on an unreadable store — which leaves the request pending |
| `POST /clients/enrollments/{requestId}/deny` | refuse it; nothing is minted | operator | `204`, `404` when it is no longer pending |

The `409` the three write routes share is the minted store's file being present and unreadable, which
refuses every write for the life of the process ([client-credentials.md](client-credentials.md)).
`GET /clients` is unaffected and still answers, listing the minted half as empty for as long as the
fault stands.

Minting is route-only: no `kc` command and no bot control mints, so a credential is never written
into Telegram history. The bot offers list and revoke
([../../../bot/docs/runtime/handler-topology.md](../../../bot/docs/runtime/handler-topology.md)).

## Timers

Per-project scheduled prompts ([store.md](../timers/store.md)): two families over one store. The
fleet's names any project by `repo`; the environment's serves only the project that env's record
names, so another project's timer is a `404` there. Every timer write answers `409` while the store's
file is present and unreadable, ahead of any `404`.

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /timers` | every timer, in creation order; an optional `repo` narrows it to one project, compared by slug | operator | `200` |
| `POST /timers` | create a timer for `repo`'s project | operator | `200` `Timer`, `422` on a rule of the create, `409` |
| `GET /timers/{timerId}` | one timer | operator | `200` `Timer`, `404` |
| `DELETE /timers/{timerId}` | delete it; a run past its pick finishes, a scheduled run before it ends unstarted ([runs.md](../timers/runs.md)) | operator | `204`, `404`, `409` |
| `POST /timers/{timerId}/run` | run it now, leaving its schedule alone ([schedule.md](../timers/schedule.md)) | operator | `202` `Timer`, `404`, `409` also while its run is in flight |
| `GET /timers/{timerId}/log` | the condensed log of the run behind its last success or last failure; `record` names which, else the later ([store.md](../timers/store.md)) | operator | `200` `TimerLog`, `404` also for a timer that never ran or a named record it lacks, `422` on another `record` |
| `GET /environments/{envId}/timers` | the timers of the env's project | operator · env `timers` | `200`, `404` with no env record |
| `POST /environments/{envId}/timers` | create one for the env's project; the body names no repo | operator · env `timers` | as `POST /timers`, plus `404` with no env record |
| `DELETE /environments/{envId}/timers/{timerId}` | delete one of the env's project's timers | operator · env `timers` | as `DELETE /timers/{timerId}`, the `404` also for another project's timer or no env record |

## Prompt runs

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `POST /prompt-runs` | run one prompt now, as a timer's run, with no timer; its outcome goes to the optional `webhookUrl` alone ([prompt-runs.md](../timers/prompt-runs.md)) | operator | `202` `PromptRunAccepted`, `422` on a rule of the request |

## Repos, profiles, capacity, usage, catalog, logs, own address, root certificate

| Route | What it does | Auth | Answer |
| --- | --- | --- | --- |
| `GET /repos` | discover repos; `q` searches, otherwise `sort`/`page`/`perPage` list | operator | `200` |
| `GET /repos/recent` | the operator's recents MRU | operator | `200` |
| `GET /profiles` | the configured profiles with their dev-container memory limit | operator | `200` |
| `GET /capacity` | the node's allocatable, measured and committed memory, each env's share, and the admission count against the node's cap | operator | `200` `CapacityView` |
| `GET /usage` | the Claude subscription's five-hour and weekly usage as the controller's poll last read it, and the endpoint's whole answer raw beside it; the route never calls the endpoint ([usage.md](../surfaces/usage.md)) | operator | `200` `UsageReading`, always |
| `GET /catalog` | the deploy-time services/toolchains/secret-names/profiles view `kc catalog` reads, the secrets every env already receives marked (D182) | open | `200`, always |
| `GET /logs/{envId}` | redirect to the env's container logs in Headlamp (D171) | open | `307`, or a bare `404` |
| `GET /address` | what KubeCoder is reached at, and the manual's address under it, both null while it has none ([own-address.md](own-address.md)) | open | `200` `ControllerAddress`, always |
| `GET /ca.crt` | KubeCoder's root certificate as PEM, made when it is first asked for ([certificate-authority.md](../state/certificate-authority.md)) | open | `200`, a bare `404` where the deployment has an HTTPS proxy, or a bare `503` when it could not be made or read |

Repo discovery's own rules are [repo-discovery.md](../config/repo-discovery.md); the catalog's
sources and its degrade-to-empty rule are [catalogs.md](../config/catalogs.md) and
[auth.md](auth.md).

## What the table does not cover

FastAPI serves `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and `/redoc` on its own, and the
app factory overrides none of them, so the LAN-exposed unauthenticated surface is larger than the
ten *open* rows above. [auth.md](auth.md) accounts for the whole of it, and
`test_unauthenticated_surface_is_exactly_the_known_routes` pins both sets by probing every declared
route without a token.
