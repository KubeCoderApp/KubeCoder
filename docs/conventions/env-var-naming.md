# Env-var naming

Every environment variable KubeCoder defines for its own purposes carries one prefix,
**`KUBECODER_`** — no underscore between `KUBE` and `CODER` (D106). It is a naming **rule**, not a
registry: a variable minted tomorrow is KubeCoder-owned the moment it takes the prefix, with no list
to update. `PLATFORM_ENV_PREFIX` in `packages/kubecoder-contracts/src/kubecoder_contracts/manifest.py`
is its definition for everything that can import contracts.

The rule holds at every level the platform sets a variable: the controller's own process settings
(`KUBECODER_CONFIG`, `KUBECODER_CATALOG_SECRET`, `KUBECODER_NAMESPACE`, `KUBECODER_NODE_NAME`,
`KUBECODER_DEPLOYMENT_ID`, …), the chart's deployment env for the bot and the MCP adapter
(`KUBECODER_BOT_TOKEN`, `KUBECODER_ALLOWED_CHAT_IDS`, `KUBECODER_MCP_AUTH_TOKEN`, …), and the block
the controller projects onto an env pod (`KUBECODER_ENVIRONMENT_ID`, `KUBECODER_CONTROL_TOKEN`,
`KUBECODER_ENV_TOKEN`, …), and the names the worker sets on a process it starts
(`KUBECODER_SESSION_NAME`, `KUBECODER_SANDBOX_SCOPE`). A name KubeCoder code merely *reads* is set at none of those levels and
stays outside the rule — the `claude` stand-in the worker's suite drives names its log file that way
([introspection-log.md](../../worker/docs/claude-shim/introspection-log.md)), and an author-supplied
name is what the two `env:` levels below accept while a prefixed one is what they refuse.

## The seven exempt names

A variable carrying a **required upstream name** is exempt by definition: it is named by the tool that
reads it, not by KubeCoder, so prefixing it would simply stop it working. Because such names cannot be
derived from a rule, they are enumerated once, as `PLATFORM_ENV_NAMES` beside the prefix — `HOME`,
`TZ`, `PATH`, `GH_TOKEN`, and the three VS Code tunnel variables `VSCODE_CLI_DATA_DIR`,
`VSCODE_CLI_USE_FILE_KEYCHAIN` and `VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT`.

The set tracks exactly what the controller's `PodComposer._dev_env` projects. Contracts is the lower
layer and cannot import the controller, so that tie is held by a controller-side test that composes a
real dev container and asserts every emitted name is either covered by the prefix rule or listed
here — a platform variable added without being reserved fails the suite rather than becoming
shadowable.

## The rule is enforced, not merely documented

`is_platform_env_name(name)` — prefix match **or** membership in that set — is the one predicate both
`env` authoring levels validate against: a repo manifest's `env:` block and the controller profile's
setup-wide `env:` (D167). Declaring a platform-owned name is refused at both, which is what lets the
composer concatenate the two sets with no defensive filtering. The deployment-wide
`controllerConfig.env` and `controllerConfig.secrets` names are refused on it too, at controller load
(D280, D275), because the composer appends them below the platform block just the same. The match is
**exact-case**, because environment-variable names are: `home` is not `HOME` and is accepted.

A repo manifest's own `secrets` keys are author-chosen names, not platform-owned, and are deliberately
absent from the set.

The worker enforces the prefix at a third point, on the far side of the wire: `kc session
create-headless -e NAME=VALUE` refuses a NAME under it before any request, and the headless-create
route — the one `kc` posts to and the one ① relays a create to — refuses it again, `400
validation-error` with no session created. So neither `kc` nor a client posting the route directly
can hand the spawned Claude its own `KUBECODER_SESSION_NAME` or a forged token
([headless-cli.md](../../worker/docs/sessions/headless-cli.md),
[worker-api.md](../api/worker-api.md)). Both checks are the **prefix alone** — the seven exempt
names are not consulted, and `-e HOME=…` passes — and both hold the prefix as the worker's own Go
constant, because the generated `internal/contracts` projection carries the wire models, not the
authoring rules.

Which names land on which container is
[pod-env.md](../../controller/docs/kubernetes/pod-env.md); the controller's own process settings are
[settings.md](../../controller/docs/config/settings.md).
