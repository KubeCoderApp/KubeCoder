# MCP server documentation

Design and conventions for the north-facing MCP adapter. This page is a pure fan-out: one line per
doc — read the entry for the area you are changing.

## The adapter

- [adapter-shape.md](adapter-shape.md) — what it is and what it must never become: a second client
  of controller surface ① (D151), who its callers are — including a `fleetAdmin` environment's own
  Claude — the no-logic/no-state/no-worker rules, the polling-only promise, and the four-constructor
  startup graph.
- [controller-client.md](controller-client.md) — the one place HTTP-to-controller logic lives: wire
  models passed through verbatim, the three paths that produce a `ControllerError`, the SSE
  response consumer, and why it is a copy of the bot's rather than a shared one.
- [http-timeouts.md](http-timeouts.md) — the four `httpx` clients and why riding the wrong one is a
  correctness bug: 15s buffered, 630s for the project run verbs, a 60s read with no ceiling for the
  response stream, and 3960s for an env call held on a `wait`.

## The tool surface

- [tool-surface.md](tool-surface.md) — how a tool is declared: schemas derived from the contracts
  models or the adapter's own reply models and never re-declared, docstrings as the model-facing
  interface, the five families and the equality test pinning every name, the file family's
  gitblit vocabulary, the explicit-target rule
  (D153: an `env`, or a `repo` or timer id for the timer family), and the reply-shape rule (D265) —
  gets carry everything, lists carry headlines beside `unprojectable` (D248), operations report
  their own result — with every tool's reply, `wait_ended` and the blanked setup-output tails among
  them.
- [session-tools.md](session-tools.md) — the family that actually translates: the name-not-UUID
  handle, the two meanings of `status`, `project`/`cwd` collapsed to one launch directory, the
  interactive start's first-turn seed, the headless start's four launch knobs and the `env_vars`
  refusal beside them, its sandbox and fleet opt-out knobs that only narrow and the worker refusals
  they can meet, the headless-only guard, the send's opt-in to join a busy turn, and the long-poll
  that delivers a turn on the surface's shared 15/60-minute wait budget.
- [session-conversation.md](session-conversation.md) — the second identity beside the handle (D259):
  `conversation_id` on both readers, `resume` carrying a conversation across a pod restart, and the
  opt-in `expect_conversation_id` assertion that refuses a handle now naming a stranger.
- [error-mapping.md](error-mapping.md) — every attributable failure reaches the caller as a tool
  error carrying the problem `type` slug; what is deliberately *not* an error; where a tool refuses
  before calling ①.

## Serving and running it

- [transport.md](transport.md) — the Streamable-HTTP surface at `/mcp`: why stateless, why a tool
  call answers as an event stream that pings until its result (D267), why DNS-rebinding protection
  is off, the mechanics of the three inbound gates, of which
  a running adapter installs exactly one, and the five paths beside them that take no credential
  under any gate — the root page and both favicon paths (D256), and the two Kubernetes probes.
- [authorization.md](authorization.md) — the two asymmetric legs: the unrestricted client credential
  the adapter holds southbound, the two principals it admits northbound — a static bearer and a JWT
  from an optional authorization server (D242) — how that issuer's signing keys are fetched, cached
  and shared by concurrent misses, and why the north leg is the whole boundary.
- [configuration.md](configuration.md) — the eleven environment variables, their defaults, and the
  three that behave unusually.
- [deployment.md](deployment.md) — the image (built from the workspace root, carrying the repo's
  one copy of the logo), the intranet Service and the optional internet-reachable one beside it, why
  it keeps RollingUpdate where the control plane does not, its bounded shutdown drain and the tool
  error it answers a call still in flight with, the HTTP probe
  pair it carries, and what an authorization server owes the north leg.

## Testing

- [testing.md](testing.md) — the two faithful boundaries, the four-transport harness that proves
  which controller client a tool used, what "covered" means per change type, and the assertions that
  exist to pin design.

## Maintaining this index

One line per doc, and nothing that belongs inside the doc itself. Add a line when a doc is added,
delete it when a doc is removed — no stale links, no tombstones.
