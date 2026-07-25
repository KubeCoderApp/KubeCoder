# The controller client (surface ①)

`ControllerClient` (`controller_client.py`) is the only place HTTP-to-controller logic lives.
Handlers call typed methods; nothing else touches `httpx`.

It wraps one shared `httpx.AsyncClient` created at boot with a **15 s** timeout
(`CONTROLLER_TIMEOUT_SECONDS`), prefixes `settings.controller_url`, and sends
`Authorization: Bearer <api_token>` when a token is configured.

## Wire models pass through verbatim

Every method returns the shared `kubecoder_contracts` model — `Environment`, `TunnelStatus`,
`SessionView`, `CapacityView`, `SyncResult`, `RepoItem` — with no remodelling. Envelope-shaped
responses are unwrapped to the thing the caller wants (`list_environments` returns the `items` list,
`list_sessions` and `list_session_cwds` unwrap their response models), and that is the extent of it.
This is what keeps `render.py` a function of the contract rather than of a bot-local view type.

## Every failure becomes a `ControllerError`

`ControllerError(status, problem)` carries the parsed `Problem`, which is what lets the handler layer
render a refusal inline instead of raising. Three sources feed it:

- **A non-2xx with a `problem+json` body** — parsed straight through.
- **A non-2xx with something else** (a proxy error page, say) — a `Problem` is synthesised from the
  reason phrase and status, so rendering can never crash on a surprise body.
- **A transport failure** — connection refused, DNS failure, or a read timeout on the 15 s client
  timeout. `httpx.RequestError` never produced a status, so `_transport_error` synthesises a
  `controller-unreachable` `Problem` (503, with operator-facing detail). A controller that is simply
  down therefore renders through the same refusal path as a deliberate refusal, never as a bare
  traceback.

## The two deliberate special cases

- **`delete_environment` swallows a 404** and returns `None`. The controller treats delete-of-a-gone
  env as success, and the bot follows; the caller renders the terminal deleted line.
- **`sync_environment` swallows nothing.** A `409 restart-required` is a genuine `ControllerError`
  that the dispatcher branches on by **problem type slug**, never by status, to raise the
  needs-restart dialog. Every other refusal from a sync propagates to the generic refusal path.

`cleanup_repo` is worth noting for the same reason in reverse: an env with nothing left to remove is
a `200` with the env unchanged, so "nothing to do" is success, and only a genuine `409` — a copy
whose location the controller refuses to delete — raises.

## Bodies

Request bodies are built from the contract's request models and dumped `by_alias=True`
(`CreateEnvironmentRequest`, `RenameEnvironmentRequest`, `SyncRequest`, `SessionStartRequest`); the
bot never hand-writes a JSON dict. `sync_environment` always sends `mode` explicitly.
`start_session` sends **no body at all** when no cwd was chosen, which is byte-for-byte the
cwd-less request the worker already handled; a chosen cwd is sent as a `SessionStartRequest`.
`rename_environment` sends the operator's text verbatim, including the empty string for a clear —
trimming and the whitespace-only-means-clear rule are the controller's.
