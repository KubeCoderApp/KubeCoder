# The REST API as the boundary

Surface ① — the controller's inbound REST API — is the single way anything orchestrates an
environment (D043). This doc carries that principle, the shape every route holds to, and the status
codes the API answers with. The complete route table is [route-inventory.md](route-inventory.md),
the bearer mechanics are [auth.md](auth.md), the three unauthenticated redirects are
[redirect-routes.md](redirect-routes.md), and the problem+json body behind every non-2xx is
[errors.md](errors.md).

## Nothing orchestrates except by calling this API (D043)

The API exists to force all orchestration through one clean, testable boundary. It is not there to
enable extra frontends — the north MCP adapter (D151) being a cheap second client is a *consequence*
of the boundary, not its justification. Nothing mutates an environment's cluster objects, its disk
or its lifecycle except by calling a route here; a component that needs an environment changed calls
the API rather than reaching for the `kubernetes` client.

That rule is what makes the in-pod half of D101 work. An in-pod client — the worker's `kc` CLI, the
VS Code extension — reaches the controller over surface ① for its own environment, so the action
still crosses this boundary instead of mutating cluster state from inside the pod, while the worker
*server* never calls the controller at all
([topology.md](../../../docs/architecture/topology.md)).

## Three classes of caller (D102)

Authorization is a **principal** resolved from the presented bearer, not a per-route token list:

- a **named client** principal holds a credential of its own and is unrestricted — the
  chart-provisioned bot and MCP adapter, and any machine the controller minted one for
  ([client-credentials.md](client-credentials.md));
- an **env-scoped** principal holds one environment's self-action token and is authorized only on
  that environment's whitelisted self-actions, default-deny everywhere else;
- an **anonymous** caller reaches only the routes that declare no guard at all.

Which routes fall where is a column in [route-inventory.md](route-inventory.md); the token formats,
the constant-time compare and the guard's 401-vs-403 rules are [auth.md](auth.md).

## Routes stay thin

`create_app(context)` (`app.py`) declares every route, and each one validates its input through the
request model, delegates straight to a service on the `ControllerContext`, and returns a
`kubecoder_contracts` wire model. A route holds no business logic: no `kubernetes` call, no disk
read, no branching on environment state. The layering behind that is [wiring.md](wiring.md), and the
rule that keeps blocking work off the event loop is
[startup-and-daemons.md](startup-and-daemons.md).

Two mechanical consequences a reader touching a route needs. An optional body carries a **default
value**, not just an optional annotation — FastAPI treats a single Pydantic body param as required
otherwise, so a body-less `POST .../sessions`, `POST .../sessions/headless` or
`POST .../projects/{verb}` would 422 instead of taking its documented default. And **literal paths
are declared before their parameterised siblings**: `/sessions/cwds` and the whole
`/sessions/headless/…` block register ahead of `/sessions/{name}`, or the path param swallows them.

## The status-code contract

The mutating lifecycle operations are **asynchronous**: they validate in the request path, schedule
the work, and answer immediately. The terminal outcome reaches a subscribed client as a pushed state
frame ([change-reconciler.md](../surfaces/change-reconciler.md)) and is always observable by polling the environment.

`create`, `start`, `reset`, `restart` and the single-env `GET` additionally take an **opt-in**
`wait=ready|settled` ([controller-api.md](../../../docs/api/controller-api.md), `env_wait.py`), which
moves only *when* the answer is written: the validation and the scheduling are unchanged, and the
rules below then read the post-wait snapshot — so a `/start` whose wait was satisfied answers `200`.
An expired wait answers the route's own code carrying the current state, never a timeout status. A
held `create`, `start`, `reset` or `restart` also writes the `KubeCoder-Wait` header, `answered` or
`not-answered`, because its snapshot alone cannot say which (`hold_op` in `app.py`, over
`EnvWaitService.hold`'s `Held`); `GET`, whose wait is unanchored, writes none.

- **`create`, `delete`, `reset` and `restart` answer a fixed `202`** with the environment in its
  pending state; `create` also sets `Location: /environments/{envId}`. `restart` has no
  already-at-target case to answer, because it always schedules a bring-up.
- **`stop`, `kill` and `start` are idempotent**: `200` when the environment is already in the target
  state, `202` when a transition was scheduled.
- **A synchronous operation answers `200` with its result model** — `rename`, `repos/cleanup`,
  `POST /clients`, and the buffered worker proxies.
- **`204` means done with nothing to return** — `DELETE .../tunnel`, `DELETE .../sessions/{name}`,
  `POST .../sessions/headless/{name}/interrupt`, `DELETE /clients/{name}`, the enrollment
  approve/deny pair, and the env file write and delete (the write's content hash rides a header).
- **`202` with no body** is the headless message send: the turn is accepted and its output is read
  back from the response stream.
- **A command that runs and fails is not an HTTP error.** `POST .../projects/{verb}` answers `200`
  with `ok=false`; non-2xx is reserved for the controller failing to *run* the command.

Three responses stream. The headless response passthrough relays the worker's SSE; the
[per-env pushed state](../surfaces/env-state-stream.md) and the
[fleet stream](../surfaces/fleet-stream.md) are the controller's own. The first two verify before the
first byte — the passthrough its upstream status, the per-env state that the env projects at all —
so a failure is still a problem+json rather than a `200` empty stream. The fleet stream has nothing
to verify: it looks nothing up and opens carrying no environment, so attaching cannot fail. All three
keep their frames flowing only because the controller pod's nginx sidecar sets `proxy_buffering off`
([controller-ingress.md](../../../docs/platform/controller-ingress.md)).
