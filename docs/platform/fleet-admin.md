# Fleet reach — the `fleetAdmin` capability

An env pod's Claude normally acts on its own environment and nothing else. The **`fleetAdmin`**
capability hands it KubeCoder's own north MCP adapter instead, so an agent in that environment
drives the whole fleet — listing, creating, starting, stopping and deleting environments, running
their projects' entry points, and holding sessions inside them (D258).

The capability is a **built-in**, not a deployment kubeconfig grant: it is part of the stack rather
than something a deployment declares, so `capabilities.fleetAdmin` is a declared field on
`ManifestCapabilities` beside `capabilities.github`, and its authoring key is reserved against
grant names for free ([secrets-and-kubeconfig.md](../../controller/docs/kubernetes/secrets-and-kubeconfig.md)).

## Two halves, both required (D258)

The switch has a deployment half and an environment half, and either alone gives no fleet reach:

- **The adapter reference the controller's own Deployment carries** — `KUBECODER_MCP_URL`, the
  adapter's in-cluster endpoint, and `KUBECODER_MCP_AUTH_SECRET`, the *name* of the Secret holding
  the static bearer its north gate admits (key `token`, the same Secret and key the adapter's own
  Deployment reads). Both non-blank ⇒ this deployment *can* provide fleet reach; either absent or
  blank ⇒ no environment gets it whatever its manifest says, and an environment that asked carries
  a `warning` on its issues channel naming the deployment as the half that cannot provide it
  ([issues-channel.md](../../controller/docs/state/issues-channel.md)) — the repo's file is right,
  so the entry does not send anyone to it. That is the image builder's behaviour (D199), not the
  refusal a missing `github-rw` gives (D208): a missing adapter is not the operator's file being
  wrong.
- **`.kubecoder/config.yaml`'s `capabilities.fleetAdmin: true`** — the repo's opt-in, a boolean and
  off by default.

The controller resolves the pair once, at settings load, into `Settings.fleet_adapter` — so the
composer, the `env.json` flag and the snapshot leaf read one answer rather than three expressions
that must agree ([settings.md](../../controller/docs/config/settings.md)).

### Why the deployment half is a Deployment variable, not a `controllerConfig` key

`ControllerConfig` forbids extra keys, so a new config key is the ordered, two-repo sequence of
[config-key-rollout.md](../operations/config-key-rollout.md): the field first, then the value, then
a promotion. An environment variable an older image simply ignores is inert on both stages in either
order, which is why the chart hands these two the same way it already hands over the namespace and
the catalog Secret name. A stage whose chart predates the values composes every environment exactly
as it always did.

## What a granted environment gets

- **Two variables on the dev container only** — `KUBECODER_MCP_URL` as a plain value, keeping the
  controller Deployment's own name so one fact has one name on both hops, and `KUBECODER_MCP_TOKEN`
  as a `secretKeyRef` to the adapter's Secret, which resolves because env pods are composed into
  the controller's own namespace. Both present or both absent, and omitted entirely from an
  ungranted environment so the registration can never name a variable the pod lacks
  ([pod-env.md](../../controller/docs/kubernetes/pod-env.md)). Claude runs nowhere else, so no tool
  or service sidecar carries either (D136).
- **One MCP registration** at `/etc/claude-code/fleet-mcp.json`, written whole by the worker into
  the per-pod managed dir beside the preamble and the managed settings, registering the server key
  `kubecoder-fleet`. The bearer stays a `${KUBECODER_MCP_TOKEN}` reference the file never resolves,
  so the token is never written to disk
  ([claude-launch.md](../../worker/docs/setup/claude-launch.md)). Two more headers name the calling
  environment and session, and are what qualifies an interactive driver for a nudge — below. Its
  remaining key is a per-server call `timeout`, which is what makes a held call usable — below.
- **Both launchers passing it.** The tmux launch line and the headless engine each hand Claude
  `--mcp-config` naming that file, so an interactive session and a headless one reach the fleet
  alike. A headless session created with `strictMcpConfig` gets none of it, mirroring how strict
  already drops the worker's loopback server
  ([headless-engine.md](../../worker/docs/sessions/headless-engine.md)).
- **A `## KubeCoder fleet access` section in the rendered preamble**, so the agent is told what it
  holds, that another environment is someone else's workspace, that an interactive session sends and
  stops rather than polling for a headless response, and that `kc timer` serves its own project's
  timers where the adapter's `create_timer` serves any other
  ([claude-md-template.md](../../worker/docs/setup/claude-md-template.md)).
- **`capabilities.fleetAdmin.enabled` on the env snapshot**, the resolved answer rather than the
  repository's ask, which is what the fleet-facing surfaces read.
- **`fleetAdmin` on the pod's own mounted `env.json`** — the same gate resolved at compose time, and
  the one `kc env describe` renders, so the in-pod line reports the pod the agent is actually in
  rather than what the repository's file asks for today
  ([env-describe.md](../../worker/docs/env-describe.md)).

Not the registration file: it is deliberately **not** Claude Code's `managed-mcp.json`, which loads
its servers exclusively and would drop the worker's loopback server and the operator's own, and not
the fleet-shared `~/.claude.json` every pod merges into (D138). A per-pod `--mcp-config` file is the
only shape that adds a server without taking the others away.

## The credential is the boundary, not the route

Every env pod can already dial `http://kubecoder-mcp:8080/mcp` — there is no NetworkPolicy and this
capability adds none. What an ungranted environment lacks is the **bearer**; without it the adapter
answers `401`.

That bearer is the adapter's existing **shared static token** (D242), not a per-env credential: the
north gate admits a token rather than an environment, so a granted environment's reach is fleet-wide
and indistinguishable from any other holder's. Per-env identity and revocation for the adapter are
not built here.

So a granted pod holds **two** northward credentials, and they are not phases of one another: the
per-env self-action token, still bounded to its own environment's whitelisted verbs (D101/D102/D184),
and this bearer, which is bounded by nothing. The topology rule and the adapter's own shape state
both principals ([topology.md](../architecture/topology.md),
[adapter-shape.md](../../mcp-server/docs/adapter-shape.md)).

The consequence for the pod's trust model is that the fleet bearer joins `GH_TOKEN` and the control
token in the dev container's process environment, where the shared PID namespace already puts it
within reach of a compromised root co-pod container — the first of the accepted residuals, now with
a fleet-wide blast radius ([pod-internal-trust.md](pod-internal-trust.md)).

## Driving the fleet

The tools are the north adapter's, and their argument-by-argument schema is the tool descriptions'
([tool-surface.md](../../mcp-server/docs/tool-surface.md)); the wait's semantics are ①'s
([controller-api.md](../api/controller-api.md), § "The `wait` query"). What is a capability fact is
that an unattended driver in a granted pod asks the *controller* to wait instead of watching pods
from a sidecar, and that a granted pod is configured for the long calls that follow.

### Ask for a wait, and the call timeout that lets one land

Five environment tools take `wait` and `wait_ms`: `create_environment`, `start_environment`,
`restart_environment`, `reset_environment` and `get_environment`. **`ready`** is status `running` —
the worker-proxied gate is open and a session can start; **`settled`** is that plus the worker
having reported its setup sequence and that sequence having finished, succeeded or failed. `wait_ms`
defaults to 15 minutes and is clamped — never refused — at 60. The predicate is evaluated in the
controller, so the adapter stays wiring (D151), and the four operations answer from the bring-up
they scheduled rather than from the snapshot they started at. A wait ends three ways, and only the
first says the environment is there: the predicate holds; the env reads `error`, `stopped` or
`deleting`, all answered **at once** because none is coming without a new op; or the budget expires.
The last two are answers, not failure paths. An operation's reply names which came back — its
`wait_ended`, ①'s `KubeCoder-Wait` header mapped by the adapter
([tool-surface.md](../../mcp-server/docs/tool-surface.md), D265) — and an `expired` one is re-polled
with `get_environment`, because re-issuing the verb would run the operation again.
`get_environment`'s own reply marks nothing: `ready` is `status` reading `running`; `settled` is that
plus a `setup` block with `setupRunning` false, since `status` reads `running` under a setup still
going and `setupRunning` reads false before the environment has reported any.
`get_session_response`'s turn long-poll shares that same budget, for every caller but a granted pod's
interactive session, which is answered at once (below).

None of it reaches a caller by itself. Claude Code's per-server `timeout` sets two timers on a tool
call: the hard per-call timer is the value itself, and the idle watchdog, 300 s by default for an
http server, is lifted to it. The watchdog counts only responses and progress notifications, and
the adapter's keepalive pings are SSE comments, which are neither
([transport.md](../../mcp-server/docs/transport.md#a-held-call-never-goes-silent-on-the-wire-d267),
D267). So without a registration timeout every fleet call waiting past five minutes dies
client-side. The registration carries one: `fleetmcp.CallTimeoutMs`, **65 minutes**, a rung above
the adapter's 60-minute clamp, so what a caller meets is the clamp's predicate-unmet answer rather
than either timer (verified on Claude Code 2.1.261). Every hop between the adapter and the
controller is looser again — the [ingress ladder](controller-ingress.md).

### Whether a long call hands control back

Claude Code hands a session's **own** still-running tool call back after
`CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS` (2 minutes by default) and delivers it later as a task
notification. Three conditions decide whether that happens, and the fleet's usual shape fails the
first:

- **A call made from a sub-agent is never handed back** — the hand-back is guarded on the call
  carrying no agent id. Driving the fleet from a sub-agent is this repo's standing practice, so the
  common orchestrator blocks for the whole wait, with no hand-back and no notification.
- **An interactive session's own call is handed back**, unless background tasks are disabled — by
  `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS`, by the setting behind it, or by an IDE transport
  (`sse-ide`, `ws-ide`); each zeroes the timer.
- **A headless session backgrounds nothing** unless `CLAUDE_AUTO_BACKGROUND_TASKS` is set in its
  environment. KubeCoder sets that variable nowhere; a driver that wants it passes it through
  `start_headless_session`'s `env_vars`.

So a wait is sized as though it holds the caller's turn — in the shape this project drives the fleet
with, it does.

### An interactive driver is nudged instead of polling (D277)

An interactive session that drives headless sessions does not wait for their results. When the
result of its `send_session_message` is available, a short message arrives in its own Claude
session: `Headless session <name> on environment <env-id> has a response (turn <n>). Fetch it with
get_session_response.` It fetches the response then. Nothing changes at the headless side, and
claude.ai and headless callers keep the long-poll exactly.

- **Who is nudged.** The fleet registration sends two headers on every call: the environment id,
  written from `env.json`, and `${KUBECODER_SESSION_NAME:-}`, which only the tmux launch line
  exports. An interactive session therefore names itself, a headless turn sends an empty name, and
  claude.ai sends neither. The headers are self-asserted, like everything behind the shared fleet
  credential. A sub-agent runs in its session's Claude process and sends the same headers, so it is
  answered the same and the nudge reaches the main session: it reports back instead of waiting.
- **When a note is taken.** A note says: tell session S in environment A when headless session T in
  environment B has a response. The controller takes one when S's send is accepted, and again when S
  asks for a response that is not ready, so "you'll be notified" is true whenever it is said. One
  note is held per S and T, so one result yields one nudge. It fires exactly when
  `get_session_response` would stop waiting: on T's result, or on a final refusal such as T or B
  being gone. A worker that cannot be reached is read again.
- **No poll to make.** For such a caller `get_session_response` ignores `wait_ms` and answers at
  once: the result, a refusal, or `pending` — "Response not ready yet; you'll be notified in this
  session when it is available. Do not poll." An unreachable worker gets it `pending` and a note
  too, even when the adapter's own precheck is the call that met it.
- **Outside MCP.** The controller composes the text and calls A's worker's generic delivery route,
  which writes one cross-session message into S's Claude through its inbox socket
  ([worker-api.md](../api/worker-api.md#deliver-a-message-into-an-interactive-session)). The adapter
  still pushes nothing and has no notification tool (D151, amended in place): it forwards the
  headers and renders ①'s `KubeCoder-Nudge` answer
  ([controller-api.md](../api/controller-api.md#the-nudged-caller--send-and-response-d277)). The
  inbox line format is Claude Code's own and undocumented; no automated guard catches a change to
  it.
- **Durable.** Notes live in A's `metadata.json` and are re-armed when the controller starts. A
  controller restart loses none, and after a prd rollout each re-armed note fires, because the
  watched session died with its pod. A stop that leaves A stopped, and A's delete, drop A's notes. A
  restart or an upgrade roll keeps them, and the nudge is retried until S takes it.

The shapes weighed and ruled out: headless sessions messaging the driver with `SendMessage`,
interactive workers messaging over Remote Control, keeping the auto-backgrounded long-poll, a `kc`
waiter or Monitor script, and MCP channels.

### What comes back, and what a driven session starts with

- **Operations report their own result; `list_environments` rows are headlines** (D265). The rest
  of an environment — pod, services, setup steps — is `get_environment`'s, and its setup output only
  under `include_setup_output: true`: a suppressed `outputTail` reads `""` beside the step's name and
  status, so the failed-step signal survives on every call. The preamble teaches this, and of the
  reply fields only `wait_ended: expired` and `get_session_response`'s `pending`; the rest are in
  the tool descriptions, because every
  granted session pays for the preamble in context.
- **`start_headless_session` takes `agent`, `model`, `reasoning_effort` and `env_vars`** beside
  `cwd` and `resume`, so an unattended run chooses what its session drives with. `env_vars` is an
  ordered list of `NAME=VALUE` strings — not `env`, which names the environment on every fleet tool
  that acts on one — and a malformed token, or a NAME under the environment's reserved `KUBECODER_`
  prefix, is refused by the adapter before the ① call, as `kc session create-headless` refuses it in
  the pod. The reply carries the handle with the agent and model passed — null for one left to
  Claude's own configuration in that environment.
- **A turn's reply carries every text that turn produced**, joined in order, so a close-out written
  before the turn backgrounded a wait is not hidden behind a later, shorter result. The worker's own
  exchange with the session — its nudge about background tasks left running — stays out of it
  ([headless-engine.md](../../worker/docs/sessions/headless-engine.md)).

### When an environment restarts under a session being driven

There is no resume-once-it-is-back primitive; with the wait the hand-off is mechanical. A refusal
reaches the caller as `controller rejected the request [<slug>, status <N>]`, and the **slug**, not
the status code, is what branches it:

- **`worker-unreachable` (502)** from `get_session_response` — the pod is away. Re-poll. An
  interactive session gets `pending` instead and is nudged (above).
- **`conflict` (409)** — the environment is not running. `get_environment` with `wait: settled`;
  if that answers `error` or `stopped`, the environment did not come back and the recipe ends there
  — surface it rather than re-entering this branch. Otherwise
  `start_headless_session(resume=<conversation id>)`, then send `"continue"`.
- **`session-busy` (409)** — that session is mid-turn and the environment is fine, which is why a
  branch on the status code alone cannot tell this case from the one above.

## Restarting on a change

Both halves are read at composition: the manifest key when the pod is built, the deployment's
variables at controller start. So turning the key on or off reaches an environment at its next
[restart](../../controller/docs/lifecycle/restart.md), and a chart change carrying the deployment
half reaches environments composed after the controller rolls.
