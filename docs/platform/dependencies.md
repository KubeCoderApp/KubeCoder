# Runtime dependency inventory

What a KubeCoder deployment actually needs in order to run — for an installer standing one up, and
for anyone judging what an isolated deployment or a CI environment has to provide. The frame is a
**single-node k3s deployment on one VM**: everything below is scored against that, and what a
running deployment plugs into a slot is *one implementation* of it, never a dependency. Build,
deploy and test dependencies are separate and live in
[pipeline-dependencies.md](../operations/pipeline-dependencies.md).

## Categories

- **Required** — no switch and no seam. KubeCoder does not run without it.
- **Optional** — there is a documented switch. Absent means that one feature is absent and nothing
  else changes.
- **Pluggable** — the *role* is required, the *product* is not. **seam: yes** means swapping is
  configuration or chart-side; **seam: aspirational** means it needs a code change at a named site.

A **gap** note marks a row whose binding today is tighter than it should be. What KubeCoder's own chart
makes of these rows when every setting is left alone, and which gaps are still open, is
[k3s-deployment.md](../operations/k3s-deployment.md).

## Cluster

| Dependency | Category | Switch / seam | Where |
| --- | --- | --- | --- |
| A Kubernetes API server; the state model *is* the cluster (D019/D046) | Required | none | `k8s.py`'s `K8sClient.connect` |
| Namespaced create/read/list/delete on pods, services, secrets, configmaps, in the controller's own namespace | Required | none | `k8s.py`'s `K8sClient` |
| Cluster-scoped read/list on nodes — placement and the capacity gate | Required | none | `k8s.py`, `capacity.py` |
| **ImageVolume** — three per env pod (`worker`, `vsix`, `home-local`) | Required | none | `podcomposer.py`'s `PodComposer._volumes`; needs the feature on — beta-by-default from 1.35, GA 1.36 |
| **Native sidecars** — `initContainers` with `restartPolicy: Always` | Required | none | `podcomposer.py`'s `_service_sidecar`, `_samba_sidecar`, `_tool_sidecar`, `_toolchain_sidecar`, `_image_builder_sidecar` |
| Downward API — namespace and node name into the controller | Required | none | chart `controller-deployment.yaml`'s `KUBECODER_NAMESPACE`/`KUBECODER_NODE_NAME` `fieldRef` env entries |
| metrics-server | Optional | reads return `None` when absent | `k8s.py`'s `K8sClient.read_node_memory_usage`, `list_pod_memory_usage` |
| In-cluster API certificate verification | Optional | `KUBECODER_K8S_VERIFY_SSL`, **on unless the deployment opts out**; chart `controller.verifyApiCertificate` | `k8s.py`'s `verify_api_certificate`, applied in `K8sClient.connect` — the opt-out is for a cluster whose API-server CA carries no keyUsage extension, as microk8s' does not |
| CRDs, Ingress objects, PVCs for env pods, `pods/exec` | **not used** | — | `k8s.py`'s module docstring |

## Node and storage

| Dependency | Category | Switch / seam | Where |
| --- | --- | --- | --- |
| A filesystem meeting the G1–G11 guarantees | Required | any local storage that meets them | [storage-requirements.md](storage-requirements.md) |
| An AppArmor profile that lets a container mount inside a user namespace it owns, loaded on every node an env pod can land on, and env pods allowed to create user namespaces (no runtime-default seccomp) — what a sandboxed headless session's write scope is built under | Optional | `controllerConfig.sandboxAppArmorProfile` names it, unset by default: unset stamps nothing and every sandboxed headless create is refused (`409 capability-unavailable`); set, a pod on a node that has not loaded it fails to create | `config.py`'s `ControllerConfig.sandbox_app_armor_profile`, `podcomposer.py`'s `PodComposer._confine`; the `kubecoder-sandbox` text and how a node loads it: [k3s-deployment.md](../operations/k3s-deployment.md#the-sandbox-apparmor-profile) |
| `controllerConfig.storage.zfsHostPath` — the node path env pods mount | Required, no default in the controller | config key; `/srv/kubecoder` in the chart | `config.py`'s `StorageConfig.zfs_host_path` |
| One node — the one that holds the share, where the controller and every env pod run | Required today | which one is `placement.nodeAffinity`, or the controller's own where that is empty | [storage-requirements.md](storage-requirements.md#the-single-node-coupling), [node-placement.md](node-placement.md) |
| ZFS specifically | **not a dependency** | no `zfs`/`zpool` call exists | [storage-requirements.md](storage-requirements.md) |

## Exposure — Services, ingress, DNS

| Dependency | Category | Switch / seam | Where |
| --- | --- | --- | --- |
| A Service per env that declares ports; none is composed when there are no ports | Required | none | `podcomposer.py`'s `PodComposer._service` |
| A load balancer that gives each Service an IP address of its own — an env's is `type: LoadBalancer` with `externalTrafficPolicy: Local` | Required | no Service-type key; any product that does this will do, MetalLB for one | `podcomposer.py`'s `PodComposer._service`. k3s's ServiceLB won't do: it binds node ports, so **two env Services cannot share a port on one node** |
| HTTP front end + TLS termination via annotations on per-port ClusterIP front Services | Optional | manifest port `sslOffload` selects a port into it; the keys and their value templates are `exposure.frontServiceAnnotations` (`config.py`'s `ExposureConfig.front_service_annotations`), `{host}` and `{port}` substituted, default empty: a front Service then carries no annotation. Without them, or without a DNS suffix, the env's worker ends the TLS itself with a certificate of KubeCoder's own CA, and whoever opens such a port installs its root ([https-offload.md](../../controller/docs/kubernetes/https-offload.md)) | `podcomposer.py`'s `PodComposer._front_services`, `env_shape.py`'s `_offloaded_port_url`; the per-port front Service is the only shape, so a proxy that needs an `Ingress`, Traefik for one, can't be this front end |
| DNS resolving `<env-id>.<suffix>` to the env | Optional — without it an env is reached at its Service's IPv4 address, and so are its links | `exposure.dnsSuffix` (`config.py`'s `ExposureConfig.dns_suffix`), default empty: no env has a name, and HTTPS on a port takes an address of the load balancer's in a private range. `sshd.stepCa` and an annotation that names `{host}` need it, and the controller refuses to start on either without it | `env_shape.py`'s `reached_at` picks the name or the address; the name is joined at `naming.py`'s `dns_name`, `offload_host`, which every minting site goes through; the providers are [below](#what-can-resolve-an-environments-name) |
| An annotation on the env Service — the only thing that mints a DNS name today | Optional | `exposure.serviceAnnotations` (`config.py`'s `ExposureConfig.service_annotations`), an `annotation-key: value-template` map with `{host}` substituted, default empty: nothing is stamped and no name is minted | `podcomposer.py`'s `PodComposer._service`; re-stamped by merge on every bring-up (`k8s.py`'s `_merge_service_annotations`, `K8sClient.create_service`) and never read back |
| Controller REST API exposure | Optional | chart `service.controller.{type,annotations}`, default `LoadBalancer`, over plain HTTP on port 80; `ClusterIP` keeps it inside the cluster, and KubeCoder then has an address for its links to itself only where `externalBaseUrl` is set | chart `templates/services.yaml`'s `kubecoder-controller-external`, beside the `ClusterIP` one that everything in the cluster dials; `own_address.py`'s `OwnAddress` ([own-address.md](../../controller/docs/architecture/own-address.md)) |
| MCP adapter exposure | Optional | chart `service.mcp.{type,annotations}`, on the same terms | chart `templates/services.yaml`'s `kubecoder-mcp-external` |

### What can resolve an environment's name

KubeCoder needs none of these, and each will do:

- **A wildcard `A` record** `*.<suffix>` → the node IP: one static record, needs a zone you control.
- **`nip.io` / `sslip.io`**: zero setup, but the node IP becomes part of every hostname.
- **dnsmasq on the node**: self-contained, but every client must be pointed at it as its resolver.
- **A DNS controller that watches Service annotations**, external-dns for one: what
  `exposure.serviceAnnotations` is for, and needs that controller.

## Secrets

The product consumes ordinary `secretKeyRef`s and Secret volumes **by name** and holds no identity at
any secret store (D031). Neither KubeCoder nor its chart makes one of the Secrets in the first two rows.

| Dependency | Category | Switch / seam | Where |
| --- | --- | --- | --- |
| A Secret holding every catalog key the deployment's `controllerConfig.kubeconfigs` and `controllerConfig.secrets` declare — missing any is `CatalogUnavailable`; `github-rw` is required only of an env whose manifest asks for `github: rw` | Required | name from `KUBECODER_CATALOG_SECRET`, default `kubecoder-secret-catalog`; **the required key set is configuration** — `controllerConfig.kubeconfigs`, one entry per file under `~/.kube`, and the values of `controllerConfig.secrets` | `podcomposer.py`'s `required_catalog_keys`, `SecretCatalog.names`, `config.py`'s `KubeconfigConfig`, `ControllerConfig.kubeconfigs`, `ControllerConfig.secrets` |
| The named Secrets the deployment supplies — bot token, the surface-① client tokens, the MCP auth token, the GitHub token, the step-ca provisioner password, the samba credential | Required (each with its feature) | the chart's `secrets.*`, and `controllerConfig.samba.credentialSecret` | [secrets.md](../conventions/secrets.md) |
| Per-client tokens `KUBECODER_CLIENT_TOKEN_<NAME>` | Optional for the controller, which registers no client for an absent one | the chart sets the bot's and the MCP adapter's, and its pods need both | `config.py`'s `CLIENT_TOKEN_ENV_PREFIX`, `_load_client_registry` |
| What makes those Secrets — `kubectl`, or a secret operator such as External Secrets | Pluggable, **seam: yes** | KubeCoder sees the Secret alone | [secrets.md](../conventions/secrets.md#what-makes-the-secrets-is-the-deployments) |

## External services

| Dependency | Category | Switch / seam | Where |
| --- | --- | --- | --- |
| An OCI registry the node can pull from | Required | all refs come from chart values | `config.py`'s `ImagesConfig` |
| The manifest endpoint of each `digestRegistries` registry, reached **from the controller pod** — an anonymous `HEAD /v2/<repository>/manifests/<tag>` for each facility image at every environment start | Optional | `digestRegistries`, default empty, which looks nothing up; a registry that does not answer, or answers 401, costs a start up to the 5 s lookup budget and falls back to the last recorded digest, then to the tag pulling `Always` | `image_digests.py`'s `ImageDigestResolver`, `config.py`'s `DigestRegistryConfig`; [pod-composition.md](../../controller/docs/kubernetes/pod-composition.md#facility-images-are-composed-by-digest-and-no-pull-policy-is-forced-d274) |
| **Telegram** — the bot is the only enrollment-approval UI | Required | none: the chart always runs the bot and has no switch for it | `bot/src/kubecoder_bot/app.py`'s `create_app` (the `lifespan` token-less-boot branch): without a token it serves its probes and no chat |
| MCP consumers of the adapter — including a `fleetAdmin` environment's own Claude, which holds the static bearer ([fleet-admin.md](fleet-admin.md)) | Optional | the static bearer `KUBECODER_MCP_AUTH_TOKEN`, a JWT from the row below, or neither; the adapter refuses to start without `KUBECODER_CLIENT_TOKEN` | `mcp-server/src/kubecoder_mcp/server.py`'s `NorthGate`, `select_north_gate`, `main.py`'s `_require_client_token` |
| **An OAuth 2.1 authorization server** for the adapter's north leg — any product issuing JWT access tokens | Optional | chart `mcp.oidc.*` — **five values, all-or-nothing**: issuer, key set, audience, the adapter's public URL, and the one scope it advertises and requires. Unset by default, and unset keeps the static-bearer gate; a partial set is a startup failure naming what is missing, and so is a scope carrying more than one token | chart `values.yaml`'s `mcp.oidc`, `mcp-server/src/kubecoder_mcp/config.py`'s `_parse_oidc`, `token_verifier.py` |
| **Microsoft dev-tunnel relay** — `code tunnel`, shared device login (D110) | Optional | `codeTunnel.enabled`, default **off** (D219) | `config.py`'s `CodeTunnelConfig.enabled`, `worker/internal/capability/codetunnel.go`'s `CodeTunnel.osSpawn` |
| **VS Code Remote-SSH** server download from Microsoft | Optional | `sshd.enabled` | `config.py`'s `SshdConfig.enabled` |
| **step-ca** — signs each env's SSH host certificate; absent means every env shows one shared key and clients fall back to TOFU, once per address | Optional, smallstep-specific | `sshd.stepCa`, which needs `exposure.dnsSuffix`; the CA's root certificate arrives by path in `KUBECODER_STEP_CA_ROOT`, which a configured block requires and startup refuses unless it names a readable file | `config.py`'s `StepCaConfig`, `assert_sshd_config`, `ssh_identity.py`'s `StepCaClient.sign_host_key` |
| **Headlamp** — the pod-log deep link | Optional | `headlampLogsUrl` | `config.py`'s `ControllerConfig.headlamp_logs_url`, `headlamp_logs_link` |
| Public registry egress — only for catalog services and the kaniko executor image | Optional | follows the catalog and `kaniko` block | chart `controllerConfig.services` / `kaniko` |
| **Anthropic's OAuth usage endpoint** — the subscription's five-hour and weekly usage, which the controller polls on the shared credential's token | Optional — unreachable or refusing, `GET /usage` answers a stale reading | none: the URL is a literal | `usage.py`'s `UsagePoller`, `USAGE_URL` |
| **GitHub** — repo enumeration over the API, HTTPS clones, a classic PAT | Required; Pluggable, seam: aspirational | **the controller's host is configuration, not a literal**: `github.apiBaseUrl` retargets enumeration and `github.cloneHost` (a bare host name, default `github.com`) the clone, so a GitHub Enterprise deployment sets both; the PAT is embedded only for `https://<cloneHost>/` and every other host is refused. The worker's in-pod credential store is not configurable — *gap*: it writes a literal `github.com` entry, so an env pod's own git authenticates against github.com whatever the controller cloned from. Generic git hosting is what remains aspirational | `repos.py`'s `RepoFetcher`, `GithubRepoFetcher`, `config.py`'s `GithubConfig.api_base_url`, `GithubConfig.clone_host`, `gitclient.py`'s `_clone_url_prefix`, `parse_github_repo`, `GitClient._with_token`; `worker/internal/setup/github.go`'s `WireGithubAuth` |
| **Anthropic / Claude Code** — the agent itself | Required; Pluggable, seam: aspirational | none | `worker/internal/headless/process.go`'s `osSpawn`; the credential is seeded by hand into the shared home |

**Those last two rows are deliberately last.** Making the agent pluggable (an LLM seam) and making
repo hosting generic git are aspirations with no prework and no plan; neither is part of the
single-node k3s target, which still assumes Claude Code and still needs a GitHub PAT. The device
login the tunnel drives is already provider-agnostic in code — only the stdout regex assumes
GitHub's device URL (`worker/internal/capability/codetunnel.go`'s `deviceURIRe`).

## Requirements on operator-owned images

KubeCoder states **requirements** on the dev container, the toolchain sidecars and the local-home
image, and never asserts what they contain (D217). The list, with each conditional requirement
marked by its switch, is [image-requirements.md](image-requirements.md).

## Explicitly not dependencies

None of these appears anywhere in the product, and adding one would be a design change rather than a
configuration: **cert-manager**, **Argo CD** or any other tool that rolls the chart out
(nothing running calls it), **a database** ([no-database.md](../conventions/no-database.md)), **a
Docker daemon**, the **`gh` CLI**, **Prometheus** or any metrics endpoint, **host Samba or NFS**
(samba is a pod sidecar, [samba-work-share.md](samba-work-share.md)), a **GPU**, and **`pods/exec`**
(replaced by the exec socket, D125).
