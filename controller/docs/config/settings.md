# Operational settings

`Settings` (`config.py`) — the per-deployment values the controller reads from its **pod
environment** rather than from the config file ([config-model.md](config-model.md)). The split is
deliberate: versioned, controller-owned definitions belong in the file, while secret-backed and
per-deployment bits belong in env vars, where a Secret and the Downward API can supply them without
the ConfigMap being re-rendered around them.

`load_settings` reads the whole set once into a frozen dataclass at process start — before the
config file is parsed, since it supplies that file's path. Every name takes the `KUBECODER_` prefix
([env-var-naming](../../../docs/conventions/env-var-naming.md)).

| Variable | Carries |
| --- | --- |
| `KUBECODER_CONFIG` | Path to the config file. Default `/etc/kubecoder/controller.yaml`. |
| `KUBECODER_NAMESPACE` | The namespace whose `homelab.local/env-id`-labelled objects the controller reconciles. Default `kubecoder-prd`. |
| `KUBECODER_NODE_NAME` | Downward API `spec.nodeName` — the node `/capacity` reports on ([admission.md](../lifecycle/admission.md)), and the one every environment runs on where `placement` has no labels ([node-placement.md](../../../docs/platform/node-placement.md#without-labels-the-controllers-own-node-d318)). |
| `KUBECODER_CLIENT_TOKEN_<NAME>` | One per **chart-provisioned** surface-① named client: the value is that client's credential, the normalised suffix its name. The other half of the set is minted rather than delivered ([client-credentials.md](../architecture/client-credentials.md)). |
| `KUBECODER_GITHUB_TOKEN` | The controller's read-only GitHub token, for enumeration ([repo-discovery.md](repo-discovery.md)) and cloning. |
| `KUBECODER_CATALOG_SECRET` | Name of the catalog Secret. Default `kubecoder-secret-catalog` ([secrets-and-kubeconfig.md](../kubernetes/secrets-and-kubeconfig.md)). |
| `KUBECODER_STEP_CA_PROVISIONER_PASSWORD` | The step-ca provisioner password `step` reads when the controller signs an env's SSH host key ([ssh-host-identity.md](../state/ssh-host-identity.md)). |
| `KUBECODER_STEP_CA_ROOT` | Path to the root certificate `step` is handed as `--root` when it signs an env's SSH host key — a file the deployment mounts into the controller pod, never one the image carries. A configured `sshd.stepCa` requires it, naming a readable file (below) ([ssh-host-identity.md](../state/ssh-host-identity.md)). |
| `KUBECODER_EXTERNAL_SERVICE` | Name of the Service that publishes KubeCoder outside the cluster, whose address KubeCoder's links to itself take where `externalBaseUrl` is empty ([own-address.md](../architecture/own-address.md)). Blank names none, as unset does. |
| `KUBECODER_MCP_URL` | The in-cluster endpoint of KubeCoder's own north MCP adapter — the deployment half of the `fleetAdmin` capability (below) ([fleet-admin.md](../../../docs/platform/fleet-admin.md)). |
| `KUBECODER_MCP_AUTH_SECRET` | The **name** of the Secret holding that adapter's static bearer, under key `token`. The controller hands the bearer over by reference (below), and reads the value only to make its checksum ([secret-checksums.md](../kubernetes/secret-checksums.md)). |
| `KUBECODER_DEPLOYMENT_ID` | This controller deployment's identity (below). |

The config path, the namespace and the catalog Secret name carry
literal defaults; every other name resolves to `None` when unset, and the surface
that needs it answers for itself — a client registry with nothing in it over an empty minted store
denies every client bearer rather than opening surface ① ([auth.md](../architecture/auth.md)).

**The two adapter names resolve to one value, not two.** `_resolve_fleet_adapter` folds them into
`Settings.fleet_adapter: FleetAdapter | None` at load, so every site downstream — the composer that
projects the pair onto a granted env's dev container, and the projection that warns an env which
asked when there is nothing to hand it — reads one answer rather than re-deriving the pair. Either
variable absent **or blank** is `None`: a chart rendering one from an empty value names no endpoint
and no Secret, and a `secretKeyRef` composed against `""` would fail the pod at apply, so an emptied
variable reads exactly like an unset one. `None` is a legitimate deployment rather than a startup
failure — a stage whose chart predates the values composes every environment as it always did — and
the load logs which state it is in, so the gap is visible before an environment asks for the
capability and gets the warning instead.

One `KUBECODER_*` name the controller reads is deliberately **not** in this table.
`KUBECODER_K8S_VERIFY_SSL` never reaches `Settings`: it is read straight from the process
environment at the point the Kubernetes client is built, which is also where what it switches — and
why every value but an explicit opt-out verifies — is documented
([imperative-client.md](../kubernetes/imperative-client.md)).

The client family is read by **prefix**, not by name: `load_settings` scans the same environment
mapping for `KUBECODER_CLIENT_TOKEN_*` and registers each non-blank one under its suffix in the
canonical spelling `auth.normalize_client_name` gives — stripped and lowercased, the one spelling
every comparison in the credential lifecycle uses. So the set of chart-provisioned clients is a
property of the deployment rather than of this table, and adding one costs no controller change. Absent **or blank** is a client that is not registered rather than a startup
error — blank is how a Secret key that materialised empty arrives — and a registry that ends up empty
logs a warning naming the prefix. Reading by prefix means the bare `KUBECODER_CLIENT_TOKEN_` matches
too, leaving no suffix to name the client; that variable is skipped with a warning naming it, because
the name is what the guard logs and what per-client state keys by, so a principal called `""` is the
one thing the scan must not produce. The prefix carries its trailing underscore, so the
`KUBECODER_CLIENT_TOKEN` the bot and the MCP adapter each carry — one client's own credential,
presented rather than registered — is not a member of this family; it is also set on their pods and
never on the controller's, which is the environment this scan reads. The registered names log at startup; a credential never does.

**Two of them can refuse startup, and it is a *pairing* that does so, not the variable.**
`load_config` takes the same environment mapping and `assert_sshd_config` refuses a config whose
`sshd.stepCa` block has no `KUBECODER_STEP_CA_PROVISIONER_PASSWORD` beside it — an empty string
counts as absent, which is how an empty Secret key arrives
([config-model.md](config-model.md)). `KUBECODER_STEP_CA_ROOT` is refused the same way and one step
further: blank counts as absent, and a non-blank value must name a file the controller can read.
Both are inputs to the same signing call, so a `stepCa` missing either would sign nothing and every
environment would come up on an uncertified host key. Missing either with no `stepCa` configured is
a deployment that signs nothing, which is a supported mode and boots.

## `KUBECODER_DEPLOYMENT_ID` — the controller's deployment identity

`deployment_id` is *this* deployment's identity, resolved once by `_resolve_deployment_id` at
settings load and carried as a per-process constant that nothing re-reads. The chart stamps the
controller pod template with a `deployment` annotation, the checksum of the rendered config file, and
hands it back to the container by Downward API
(`fieldRef: metadata.annotations['deployment']`) — a pod-environment value like
`KUBECODER_NAMESPACE`, not a config-file key.

The value is **opaque — compared, never parsed.** Two processes of the same pod (a crash-restarted
container) see the same id, and so do two renders that come to the same file. What consumes it — the
stamp on every composed env pod and the boot-time compare that rolls stale envs — is
[upgrade-roll.md](../lifecycle/upgrade-roll.md).

**Missing or blank yields a fresh per-process id, logged at `warning`.** A `fieldRef` to an
annotation key that is not there resolves to the *empty string* and the pod still starts, so a
dropped or renamed chart annotation reaches the controller as a blank value — which, taken at face
value, would compare equal to every other deployment's blank id and roll nothing, ever. Minting a
per-process id instead degrades the guarantee to "roll every env on every controller start":
wasteful, never stale. The warning names the env var and the consequence; a sourced id logs at
`info` and never warns.

`Settings.deployment_id` has **no dataclass default** for the same reason. There is no safe static
one — a shared literal would make two different deployments compare equal — so every construction
site, production and test alike, states an id of its own.
