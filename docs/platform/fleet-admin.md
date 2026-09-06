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

`ControllerConfig` forbids extra keys, so a new config key is the four-step, two-repo sequence of
[config-key-rollout.md](../operations/config-key-rollout.md) with a `Deploy-PRD` in the middle,
and a chart push reconciles every stage at once. An environment variable an older image simply
ignores is inert on both stages in either push order, which is why the chart hands these two the
same way it already hands over the namespace and the catalog Secret name. A stage whose chart
predates the values composes every environment exactly as it always did.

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
  ([claude-launch.md](../../worker/docs/setup/claude-launch.md)).
- **Both launchers passing it.** The tmux launch line and the headless engine each hand Claude
  `--mcp-config` naming that file, so an interactive session and a headless one reach the fleet
  alike. A headless session created with `strictMcpConfig` gets none of it, mirroring how strict
  already drops the worker's loopback server
  ([headless-engine.md](../../worker/docs/sessions/headless-engine.md)).
- **A `## KubeCoder fleet access` section in the rendered preamble**, so the agent is told what it
  holds and that another environment is someone else's workspace
  ([claude-md-template.md](../../worker/docs/setup/claude-md-template.md)).
- **`capabilities.fleetAdmin.enabled` on the env snapshot**, the resolved answer rather than the
  repository's ask, rendered by `kc env describe`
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

## Restarting on a change

Both halves are read at composition: the manifest key when the pod is built, the deployment's
variables at controller start. So turning the key on or off reaches an environment at its next
[restart](../../controller/docs/lifecycle/restart.md), and a chart change carrying the deployment
half reaches environments composed after the controller rolls.
