# The error model

A failure the controller **raises** is an RFC 9457 `application/problem+json` body with a stable
`type` slug, matching the other KubeCoder surfaces (the cross-surface contract is
[`api/README.md`](../../../docs/api/README.md)) — and so is an exception no handler
maps, which the backstop below renders identically. What is outside the model is the answer no
handler ever sees: Starlette's router refuses a path or a method no route matches before any of
this runs, and that leaves as `application/json` `{"detail": …}` with no slug. This doc is the
controller's slug catalog and the rules for writing a problem; which routes can produce which is
implicit in [route-inventory.md](route-inventory.md).

## Raising one

Raise `errors.ProblemException(status, ProblemType.<slug>, title, detail=..., extensions=...)`; the
registered `problem_exception_handler` renders it with the `application/problem+json` content type.
Never return an ad-hoc error dict and never raise FastAPI's `HTTPException` — either one leaves the
surface answering two different error shapes. Extension members ride along via `extensions`, since
`Problem` allows extras.

FastAPI's own `RequestValidationError` handler is overridden for the same reason: a pydantic
body/query/path failure renders as problem+json with a top-level `errors` extension instead of the
framework's `{"detail": [...]}`. That projection carries `loc`, `msg` and `type` only —
`input`/`ctx`/`url` are dropped so a validation failure never reflects the caller's raw payload back
onto the wire.

Nothing else needs its own handler. An exception no other handler maps reaches
`unhandled_exception_handler`, registered on `Exception`, which renders a `500 internal` through the
same `problem_exception_handler` the other two delegate to — so an unmapped failure is byte-shaped
like a mapped one, and no client's problem+json decode path has a plain-text case to survive. Its
`title` and `detail` are **fixed prose** (`errors.INTERNAL_TITLE` / `INTERNAL_DETAIL`), never
`str(exc)`, which could carry an on-disk path or catalog contents onto an operator-facing surface;
the traceback goes to the log at exception level, tagged with the request's method and path, so a
real bug still announces itself where a `500` on the wire no longer does. Registering on `Exception`
puts the handler on `ServerErrorMiddleware`, which sends the response and then **re-raises** — a
`TestClient` therefore needs `raise_server_exceptions=False` to read the body.

The slug is never stringly-typed: it comes from `kubecoder_contracts.ProblemType`. Pick an existing
member; a new one is a contract change ([changing-a-model.md](../../../packages/kubecoder-contracts/docs/changing-a-model.md)).

## The catalog

All nineteen slugs the controller raises, with the status each is raised at:

| Slug | Status | Raised when |
| --- | --- | --- |
| `unauthenticated` | 401 | no bearer, a malformed `Authorization` header, or a bearer that resolves to no principal |
| `forbidden` | 403 | a recognized env principal on a non-whitelisted self-action, or on another env's route |
| `path-outside-work` | 403 | an env file path, link resolution or find pattern that leaves the env's `/work` |
| `namespace-not-whitelisted` | 403 | a create whose repo owner is not a whitelisted namespace |
| `not-found` | 404 | unknown env id — on the env resource's two `read` routes narrowed to an id the share holds **no record** for, the present-but-unreadable case answering the `503` below; unknown session; an unknown project verb or component; a client name the credential store holds no record for; an enrollment request that is no longer pending; an unknown timer, and on the env-scoped timer routes an env with no record or a timer of another project; nothing at an env file path |
| `conflict` | 409 | the env is in the wrong state for the operation — not running, deleting, a `reset` outside `stopped` — a repo cleanup that could not remove every copy; a chart-provisioned client name offered to mint, revoke or enrollment; a mint, revoke or enrollment approval refused because the minted client store's file is present and this process read no record set from it ([client-credentials.md](client-credentials.md)); a full pending-enrollment set; a timer create, delete or run now while the timer store's file is present and unreadable ([store.md](../timers/store.md)); a timer run now while its run is in flight; on the [env file routes](../surfaces/env-files.md), an env whose present manifest is invalid, a path the pod changed during the call or one past 40 links, an expected hash that does not match, a write that would create an uncloned repo's checkout, and a write or delete while a bring-up or teardown is outstanding or the env is deleting |
| `admission-blocked` | 409 | the target node already holds `maxEnvironments` (plus `timers.overflowSlots` for a scheduled timer run's start) — carrying `node`, `runningEnvironments`, `maxEnvironments`, `overflowEnvironments`, `overflowSlots` and `exemptEnvironments` extensions — or it has no cap at all, neither an entry of its own nor a default, which is refused too (D140) and carries `node` alone |
| `not-a-file` | 409 | an env file read or write of something that is not a regular file, or a delete of a directory |
| `not-a-directory` | 409 | an env file listing of something that is not a directory, or a write that needs a directory where something else stands |
| `name-conflict` | 409 | a rename or a named create whose casefolded display name matches another environment's |
| `session-busy` | 409 | a headless send the session refuses: a plain one while it has an in-flight turn, an opted-in one while that turn is ending or being interrupted |
| `capability-unavailable` | 409 | a worker-origin `409` on one of the three code-tunnel ops — the deployment composes no tunnel, so the env's worker config carries no `codeTunnel` block, and the worker's own slug is kept; a worker-origin `409` on the editor-token read — the editor holds no token yet, its start still ahead or its token unwritable; a headless create the worker refused as sandboxed on a pod composed without the sandbox profile, relayed with the worker's title |
| `file-too-large` | 413 | an env file read or write over 16 MiB, carrying a `maxBytes` extension |
| `validation-error` | 422 | request-model validation; a repo that is not `owner/Name`; a display name over the length cap or carrying control characters; a client name that fails the charset or length rule; a timer create that breaks one of its rules; a restart whose configuration the composer refused (a name the deployment does not offer — a catalog key it lacks, or a `capabilities` grant it declares no `kubeconfigs` entry for — included), or whose `.kubecoder/config.yaml` is gone from the checkout; a headless create the worker refused with its own `400` — a `KUBECODER_` env NAME, a sandbox scope it cannot hold — relayed with the worker's title — one slug, told apart by `title` |
| `internal` | 500 | a controller invariant broke — no node matches the configured placement, no controller node name, a node reporting no allocatable memory, an env whose record could not be read back after its own write — a worker-origin status with no mapping, or **any exception no handler maps**, through the backstop above |
| `worker-unreachable` | 502 | the env pod has no IP yet, its control token is unavailable — absent **or** unreadable, since the proxies' reader fails closed — or the worker call failed at the transport level |
| `github-unreachable` | 502 | every whitelisted namespace failed to enumerate |
| `environment-unreadable` | 503 | the env's record is still on the share and the controller could not read it — the answer the env resource's two `read` routes give in place of a `404` for a present record ([reconcile-from-cluster.md](../state/reconcile-from-cluster.md#a-read-fault-is-a-degradation-not-a-departure)) |
| `secret-catalog-unavailable` | 503 | the catalog Secret is unreadable, or readable but missing one of the keys the **deployment** declares for itself — the catalog keys its `kubeconfigs` entries and its deployment-wide `secrets` map name. A key the *manifest* names and the catalog does not hold is the operator's file at fault, so it is a `422` instead ([manifest-guards.md](../lifecycle/manifest-guards.md)) |

`name-conflict` is a canonical member of the shared enum like any other, raised by the rename path.
It is deliberately **distinct** from `conflict` so a consumer can tell "that name is taken" — which
the operator fixes by choosing another — from "the environment is busy", which it cannot.

`environment-unreadable` splits the `404` of the env resource's two `read` routes, and only theirs:
`GET /environments/{envId}` and the `/state` stream that pushes the same snapshot answer `not-found`
for an env-id with no record on the share — which a client may act on terminally — and
`environment-unreadable` where the record is there and the read failed, which is retryable and never
a departure. Every other route that looks an env up still resolves both cases to `not-found`, because
none of them is the answer a client buries an environment on.

The clients routes carry the opposite trade: their two refusals — a chart-provisioned **name**, and
an **unreadable store file** — share `conflict` and are told apart by `title` alone. The remedies
differ (choose another name, versus fix the permissions and restart the controller), so the
distinction is real; it is carried in operator-facing copy rather than a slug because the operator
reads the title in the bot, and an ① driver that wanted to branch on the pair would have to match on
`title` — copy, not contract.
`capability-unavailable` originates on surface ③ — it is what the worker answers a tunnel route on
an env with no tunnel capability, and a sandboxed headless create on a pod with no sandbox profile —
and the tunnel proxy and the headless create keep that slug rather than inventing one, so the same
meaning reads the same on both surfaces.

Three mappings are worth knowing because they are not one-to-one. A worker `409` on a headless send
becomes `session-busy`, not the controller's own env-not-running `conflict`, so a driver can tell
"busy, re-poll" from an internal failure. A worker `409` on a **tunnel** op becomes
`capability-unavailable` — a third meaning for the same status, and the reason the three proxies map
worker-origin errors separately rather than behind one shared helper: the gate's own not-running
refusal is a 409 too, so only the slug tells an ① driver "this env has no tunnel to start" from
"start the env first". And an unreadable catalog Secret is `503`, not `422`: it
is an upstream dependency failure — nobody has made it, or the read failed — so a `422`
would keep pointing at a request that is fine. It is fleet-wide by construction, hitting every
running env's next restart, which is why it names the catalog rather than riding the manifest
mapping.

## `title` and `detail` are operator-facing copy

A problem's `title` and `detail` are **written for the operator**, not for whoever reads the pod
log: the bot renders them straight into the banner it sets above the operator's view, printing the
`title` in bold and the `detail` as its own line under it, HTML-escaped and otherwise unchanged. So a raw library exception must
never be passed into either. A `detail=str(exc)` on an `httpx` error reflects the env pod's IP, the
internal worker URL and an MDN status link into a Telegram message.

The `detail` is where the **next step** goes. A refusal whose cause the controller cannot narrow
still says what to do about it — wait and retry, stop the environment and start it again — rather
than nothing, because a title naming the failure leaves the operator with no move. The remedy stays
**surface-neutral**: one problem is read on Telegram, through the MCP adapter and at the `kc`
prompt, so it names an action ("stop the environment and start it again"), never a bot button or a
`kc` verb. One type is read differently on one surface: the bot replaces an `internal` problem's
detail with a generic retry line ([refusals.md](../../../bot/docs/ux/refusals.md)).

A `title` asserts only what the raise site can **attribute**. A refusal that joins several checks
into one message cannot say which of them failed, so its title names the outcome and leaves the
`detail` to name what is wrong. A title that blames the operator's file is reserved for a fault that
genuinely is one — that file being absent
([manifest-guards.md](../lifecycle/manifest-guards.md)).

Copy raised from more than one module is **shared, not copied**. The worker-proxy modules
(`sessions.py`, `projects.py`, `tunnel.py`) refuse through `errors.ENV_NOT_READY_*`,
`ENV_UNREACHABLE_*` and `ENV_REQUEST_FAILED_DETAIL`, because three byte-identical guards with three
drifting wordings would tell one person three things about one environment. Only the `500`
fall-through's **title** stays per module, each naming the request that failed.

The raw text is still the pod log's only diagnostic for a worker-origin failure, so it is **logged,
not dropped**. Two things make that log line worth reading:

- **The level follows the outcome.** A failure the operator-facing copy cannot explain — the `500
  internal` fall-through and the `502 worker-unreachable`, whose curated words say the environment
  failed but never why — logs at `warning`, above the production `INFO` threshold. A *mapped*
  `404`/`409` keeps a curated title that already says what happened, so its raw text logs at
  `debug`: a busy-session `409` is ordinary traffic, and routing it to `warning` would bury the real
  failures.
- **The line names the environment.** An `httpx.HTTPStatusError` message embeds the worker URL, but
  a *transport* error stringifies to a bare "All connection attempts failed" — no env, no pod IP.
  Since the operator-facing half names no environment, an unattributed log line would identify the
  failing env less well than the leak it stands in for. So these lines carry `env=<env-id>`, and the
  tunnel proxy — where `start`, `status` and `stop` share one helper — also names the op.

`str(exc)` is not itself the smell; surfacing a *library* exception is. An internal exception type
whose message is already operator-facing prose passes through fine: `repos.py` raises
`GithubUnavailable("all whitelisted namespaces failed to enumerate")` and the `/repos` route puts
that text in the `github-unreachable` problem's `detail`.

## Validate synchronously, record async failures

The mutating operations validate **synchronously** in the request path so the caller gets an
immediate 4xx — `create` checks repo format, then the namespace whitelist, then admission, and only
then schedules the async bring-up. A failure in the **async** half has no request to answer and no
pod to read a Failed phase from, so it is not raised: it is *recorded* on the env's `metadata.json`
with status `error`, which reaches a subscribed client as a state frame for the operator to inspect
and retry ([operations.md](../lifecycle/operations.md),
[status-derivation.md](../state/status-derivation.md)).
