# The env ConfigMap — the worker input contract

One ConfigMap per environment, mounted at `/etc/kubecoder` on the dev container and on every tool
and toolchain sidecar ([mounts.md](mounts.md)), carrying two data keys: `env.json` — the declarative
half of the controller→worker contract (D003) — and `tool-activation.json`. The worker reads them at
startup and fetches nothing; the HTTP control API is the contract's other half
([worker-client.md](../surfaces/worker-client.md)). The Pod that mounts them is
[pod-composition.md](pod-composition.md).

## `env.json` is a serialized `WorkerEnvConfig`

`_worker_env` builds the model and `_env_config_map` dumps it by alias, so the wire shape is the
contracts model's ([wire model conventions](../../../packages/kubecoder-contracts/docs/conventions.md))
and nothing here re-spells it. What composition resolves rather than copies:

- **`repoDirs`** — the primary repo's directory name followed by each extra's `path`, in clone order.
  It is the worker's `kc project` fan-out set outright, and the *ordered head* of its launch-cwd
  candidate list, which also picks up repos the controller never cloned
  ([launch-cwd-discovery.md](../../../worker/docs/sessions/launch-cwd-discovery.md)). The controller
  reads it back off a running env's ConfigMap, for the [project list](../surfaces/project-list.md)
  and, with `cwd`, the [launch-cwd list](../surfaces/launch-cwds.md), so both answer for the pod as
  composed. The primary
  entry — first, and relied on as such — comes from `repo_dir_name`, the same
  single derivation the controller actually clones into, so it cannot drift from the on-disk
  checkout. The worker still never clones (D045).
- **`codeTunnel`** — `{autoStart, tunnelName}` where the deployment enables the tunnel
  (`controllerConfig.codeTunnel`), and the JSON `null` otherwise, so the block is identical on every
  env of a deployment: neither a manifest nor a profile carries a tunnel setting
  ([config-model.md](../config/config-model.md), D161). `autoStart` is that same block's, and the
  tunnel name is shortened to `kubecoder-<6 hex>` to stay under the VS Code tunnel-name length cap.
  Absence is the wire signal for "capability not composed": the worker runs neither the
  `retain-vscode-server` nor the `start-tunnel` setup step and answers `409 capability-unavailable`
  on the tunnel routes.
- **`sshd`** — `{port: 44522, authorizedKeys}` where the deployment enables the SSH transport, and the
  JSON `null` otherwise — `codeTunnel`'s shape above, down to what its absence signals. `port` is the
  **in-pod** listener rather than the 22 the Service publishes, and `authorizedKeys` passes through
  verbatim — read once at env start, so an edited list lands on the next roll like everything else
  in this file ([ssh-transport.md](../../../docs/platform/ssh-transport.md)). The host key is not
  here: it is a secret, and this ConfigMap is not the place for one — the controller pushes it over
  surface ③ ([ssh-host-identity.md](../state/ssh-host-identity.md)).
- **`httpsPorts`** — one `{port, podPort}` entry per `sslOffload` port where the deployment has no HTTPS
  proxy, and empty otherwise: the program's number, and the worker's own one that the env Service leads it
  to ([https-offload.md](https-offload.md#the-workers-numbers)). It is a list and no nullable block, and
  empty is its signal for "capability not composed". The certificate is not here, for the host key's
  reason ([https-certificates.md](../state/https-certificates.md)).
- **`host`** and **`dnsName`** — what the env is reached at, and its DNS name, each `null` where there is
  none ([env-exposure.md](env-exposure.md)). Both are env-wide rather than leaves of the `sshd` block,
  because a pod without sshd has them too, and `host` is the authority every URL in this file is built
  on. Without a DNS suffix it is the address that the load balancer gave the env's Service, which
  exists only once that Service is applied. So `ComposedEnv.config_map` is a function of the address,
  and the bring-up calls it after it has waited for one
  ([provisioning.md](../lifecycle/provisioning.md#compose-and-apply)).
- **`memoryLimit`** — `resources.limits.memory` of the profile **this compose** sized the dev
  container with, so the file states the limit the pod runs under rather than the one its manifest
  asks for today (D030 — there is deliberately no CPU limit).
- **`ports`** and **`services`** — the application ports the manifest declares and the service
  sidecars the pod carries, each with the ports it publishes, in the `Port` / `ExposedPort` shapes
  surface ① projects rather than twins of them. They come out of the same fold and the same URL derivation the env card
  is projected from (`env_shape`), so the picture the pod holds of its own ports and the one the
  fleet reads cannot disagree about a type or a URL, D086's offload rule included. A `services` entry
  is the *catalog service's* own name — the key `instructionSections` is written under, never a
  container name a catalog entry overrides it with — and a service publishing nothing carries `[]`,
  because the list is the pod's sidecar set rather than only its published ports.
- **`kubeconfigs`** — one `{file, description}` entry per kubeconfig file the pod carries under
  `~/.kube`, in the deployment's declaration order. It is mapped from the very projection list the
  volume and mount builders were emitted from — resolved once per compose, never re-derived — so the
  worker cannot be told about a file the pod did not mount, and each `description` is the
  deployment's own words rather than anything the controller writes
  ([secrets-and-kubeconfig.md](secrets-and-kubeconfig.md), D085). An empty list is a deployment that
  declares none, and the worker's rendered CLAUDE.md then carries no kubeconfig section at all
  ([claude-md-template.md](../../../worker/docs/setup/claude-md-template.md)).

`cwd`, `github.level`, `packages`, `setup` and `controlPort` pass through from the manifest and the
composition constants. Three flags do not. `fleetAdmin` and `imageBuilder` are **present-flags**,
true exactly where composition put the adapter's endpoint and bearer, or the builder container, into
the pod — so the worker registers the adapter and teaches `kaniko` where the thing to reach exists
and never off the manifest key alone
([fleet-admin.md](../../../docs/platform/fleet-admin.md),
[image-builder.md](../../../docs/platform/image-builder.md)). `samba` is a present-flag on the same
footing but deployment-wide (D139): the controller composes the `/work` sidecar into every env pod or
into none, so the flag says the sidecar is composed, not that it is up.

`sandboxAppArmorProfile` is not a flag but the name itself — the very value `_confine` stamped on
this pod's dev container and tool sidecars
([pod-composition.md](pod-composition.md#the-sandbox-apparmor-profile-is-stamped-over-an-authored-one-d294)),
`null` when the key was unset at compose. The worker builds a sandboxed headless session's box only
where it is set, so it refuses one on exactly the pods whose containers carry no profile, and a key
set after a pod was composed reaches that pod only when it is composed again.

## The file is a compose-time snapshot (D260)

**The controller writes this ConfigMap only immediately before creating the pod that mounts it.**
Every write is `apply_config_map` inside `_bring_up`, a few lines above the `create_pod` that mounts
it; every path that reaches `_bring_up` — create, start, reset, and the stop→start a restart fronts
— either has no pod yet or has already deleted the prior one, and `stop`/`kill` write nothing. So
what a pod reads is what **that pod** was composed from, and an edit to the repo's
`.kubecoder/config.yaml` reaches this file on the next bring-up rather than behind a running pod's
back. So does an address that comes or changes while the pod runs.

That is an invariant, not an accident of the current call graph, and it is load-bearing: it is what
lets `kc env describe` treat every fact here as a true statement about the running pod
([env-describe.md](../../../worker/docs/env-describe.md)), where the controller's own projection
re-reads the on-disk manifest per read and answers for the file instead
([reconcile-from-cluster.md](../state/reconcile-from-cluster.md), D045). Nothing structural enforces
it — the mount is a plain non-`subPath` ConfigMap volume, which the kubelet would propagate live if
anything patched it in place, and no checksum annotation forces a roll — so a test pins it: every env
ConfigMap write is followed by the pod create that mounts it, and an on-disk manifest edit moves the
projection at once while the mounted file moves only on the restart. **A writer that patches this
ConfigMap without replacing the pod breaks the invariant**, however convenient it looks.

## The instruction projection (D147)

Free-text guidance reaches the agent through `kc env describe`, the in-pod rundown of what this
environment can do — **not** through the pod's CLAUDE.md, whose template carries no instruction slot
([env-describe.md](../../../worker/docs/env-describe.md)). Nothing authored in a catalog or a
manifest reaches the preamble; the two capabilities taught there instead are the image builder,
which has no catalog entry to carry an `instructions` field at all, and fleet reach, whose tools
arrive silently through `--mcp-config` and whose caution has to be unprompted
([claude-md-template.md](../../../worker/docs/setup/claude-md-template.md)). It is fed from two
fields:

- **`preamble.instructions`** — the env-level blurb, verbatim from `manifest.preamble.instructions`.
- **`instructionSections`** — one `{name, instructions}` block per **in-use** service or tool whose
  *resolved* `instructions` is non-empty. A service's and a toolchain's text comes from the shared
  catalog (`ServiceConfig.instructions` / `ToolchainConfig.instructions`), so the same blurb renders
  in every env that uses that entry; an inline `ManifestTool` carries its own.

The order is pinned and load-bearing — it is the order `kc env describe` prints the instruction
sections in: **services in manifest order, then tools in `tools` declaration order**, with inline tools and
toolchain selectors interleaved exactly as authored. A single ordered pass over the composed tool list
produces it, so a selector naming no catalog toolchain leaves no gap and shifts nothing. Empty (`""`)
instructions contribute no section at all.

The text is **static** — no parameterization, no templating — and it rides `env.json` on the
ConfigMap rather than the pod spec. The ConfigMap is written by the same bring-up that composes the
pod, so an edited blurb reaches the environment on its next
[restart](../lifecycle/restart.md), like everything else the manifest
declares. The catalog's sibling `description` field (D183) is
operator-facing and is **not** projected — the composer reads only `.instructions`
([config-model.md](../config/config-model.md)).

The worker reads both feeds back off the mounted `env.json` for **`kc env describe`** (D186) —
alongside every other compose-time fact this file carries — joining them with the env self-read for
what only the controller knows ([env-describe.md](../../../worker/docs/env-describe.md)).

## `tool-activation.json` is the second data key

The per-tool activation map the worker's `cexec` reads, delivered as a sibling **raw-JSON** file
rather than a `WorkerEnvConfig` field (D117) — deliberately, so it stays off the Go-codegen
closure and the CI contracts drift gate.

It is keyed by the exact Kubernetes container name `cexec` targets: an inline tool by its `.name`, a
toolchain by its selector's `.use` — the same effective-name convention every walk over `tools`
uses ([sidecars.md](sidecars.md)). Each value is an **object**, written for **every** inline tool and
selected toolchain rather than only for wrapper-declaring ones:

- `execSocket` is **always** present — where that container's exec daemon listens. The socket sits in
  the shared runtime scratch every parity container mounts at the same path
  ([mounts.md](mounts.md)), so one string serves a dev-container client and a sidecar one alike. It
  is what makes the container a `cexec` target at all, so the map's membership
  and the set of containers that get a daemon are the same set by construction
  ([sidecars.md](sidecars.md));
- `skipParityChecks` is **always** present — the operator-curated run property, folding to `false`
  for an inline tool, which has no catalog entry to carry it;
- `activationWrapper` appears **only** when the tool declares one — omitted entirely otherwise, never
  `null`, never `[]`.

The key itself is always present, and is `{}` when the manifest declares no `tools` at all. The dev
container finds the file through `KUBECODER_TOOL_ACTIVATION_JSON`, a plain path
pointer paralleling `KUBECODER_ENV_JSON` ([pod-env.md](pod-env.md)). A tool sidecar is projected
neither pointer and does not need one: both readers fall back to the `/etc/kubecoder` path, which is
where the sidecar mounts the same ConfigMap.
