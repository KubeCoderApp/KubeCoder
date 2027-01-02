# Manifest parse-time validation

`manifest.py` — the parsed `.kubecoder/config.yaml` (D038) — fails a malformed manifest **at parse**,
when `Manifest.model_validate` runs, rather than at Kubernetes pod or Service admission. The
controller's reader turns the pydantic `ValidationError` into a `ManifestInvalid` carrying each
validator's message and an addressable `loc` (`repos[0].path`), and surfaces it as a
`422 validation-error` on a restart. At bring-up it stops nothing: the environment comes up in
[recovery mode](../../../controller/docs/lifecycle/recovery-mode.md), on a constant floor pod, and
the message reaches the operator on the env's issues channel.

The point of validating here is that the operator gets one crisp, located error instead of a
confusing late failure — a Pending pod, a rejected Service, or, for the filesystem-landing paths, a
root-privileged clone that escapes the env tree (D134).

## The rule set

Every rule is a `@model_validator` on the model it guards (the [code-style](code-style.md) validation
pattern), and each raises a **single** `ValueError` naming the offending value. Rules do not
aggregate.

| Rule | Where | Raised when |
| --- | --- | --- |
| `repos[].path` defaults from `url` by git-clone convention | `ExtraRepo` (before) | the url has no path segment to derive a folder from |
| **filesystem-landing path** shape — `ExtraRepo.path`, `Manifest.cwd` | `ExtraRepo` / `Manifest` | blank, absolute, or a `.`/`..` segment |
| `repos[].path` uniqueness — the *effective* path, compared as a directory | `Manifest` | two repos land the same checkout dir |
| tool / port `name` is an RFC 1123 DNS label | `ManifestTool` / `ManifestPort` | malformed, or longer than 63 chars |
| `resources.limits.memory` present and non-blank — required on an inline tool, and on a toolchain or service selector that sets `resources` | `ManifestTool` / `ToolchainSelector` / `ServiceSelector` | missing or empty |
| tool `shmSize` is a positive Kubernetes quantity | `ManifestTool` | malformed, or zero/negative |
| tool `activationWrapper` is a non-empty argv | `ManifestTool` | set but empty, or a blank `argv[0]` |
| `sslOffload` only on a `type: http` port | `ManifestPort` | requested on any other type |
| port number is 1–65535, and none of [KubeCoder's own](#kubecoders-own-ports) — `ports[].port` and every `expose` entry | `ManifestPort` / `ServiceSelector` / `ToolchainSelector` | a number outside the one range or inside the other |
| port number + L4-protocol uniqueness across `manifest.ports` | `Manifest` | two ports derive the same k8s Service port |
| tool / service / port name uniqueness | `Manifest` | a name repeats within its namespace |
| tool name does not collide with a service name | `Manifest` | tools and services share a pod-container namespace |
| `env` and `secrets` names are POSIX env-var names | `Manifest` | a name breaks the shape |
| `env` name is not platform-owned | `Manifest` | a `KUBECODER_*` or listed platform name |
| `env` name is not duplicated | `Manifest` | a name repeats — refused, not resolved last-one-wins |
| `secretFiles` key is not duplicated and is not also a `secrets` **value** | `Manifest` | a key repeats, or a `secrets` value names it — refused, not resolved either way |
| `homeOverlays` entry is a single home-relative dir name | `Manifest` | absolute, contains `/`, is `.`/`..`, or blank |
| every `capabilities.<name>` grant is a boolean | `ManifestCapabilities` (after) | a grant carries any other value — refused, never coerced |

Ports occupy a namespace **of their own**: a port name may equal a tool or service name, because
those are pod container names and a port name is a servicePort name and public subdomain.

`secrets` keys carry the name-*shape* rule but deliberately **not** the platform-owned rule — a secret
key is author-chosen, not platform-owned.

## KubeCoder's own ports

Every container of an env's pod shares one network namespace, so a repository's program on a number that
KubeCoder listens on collides with it, or has its port lead to KubeCoder's listener. So **44500 to 44599 is
KubeCoder's**, and a manifest that declares one of them is refused (`RESERVED_PORTS`, D134). It is a range and
not the numbers in use, so the next listener is covered by taking a number in it.

- **44560 to 44599** (`HTTPS_PORTS`) is for the repository's own ports: the controller hands one to each
  `sslOffload` port whose HTTPS the worker ends
  ([https-offload.md](../../../controller/docs/kubernetes/https-offload.md#the-workers-numbers)).
- **Below that** are KubeCoder's own listeners: sshd on 44522, and the worker's on 44555 to 44558. A test on
  each side holds them there, the worker's reading its own source and the controller's composing a pod that
  declares nothing.
- **The file share's 445 is outside**, and a file may declare it. Two entries of one number on the env Service
  then reach the API server, as those of a repository's own 22 do beside SSH's.

The model sees only what a file declares. A program that binds one of these numbers without a declaration
still collides, and the manual's `ports:` reference is what tells its author.

## The landing-path rule is multi-segment; `homeOverlays` is single-component

`ExtraRepo.path` and `Manifest.cwd` both land under the env's `/work` root — the controller joins each
onto the env's storage before it clones (`path`) or launches a session or `setup` (`cwd`). One shared
rule refuses a blank, absolute, or `.`/`..`-traversing value so the join cannot escape the env tree,
but it **allows a `/`**: a multi-segment `lib/vendor` is a legitimate nested checkout or launch dir.

`homeOverlays` is stricter — an overlay names a **single** direct child of the env home, so a `/` is
rejected outright. The two rules differ because the keys land different things. Both keep the value
**verbatim**: no trim, no normalization, since a backslash is a legal Linux filename character and
only `/` is a separator.

Only the `repos[].path` uniqueness comparison normalizes, and it normalizes nothing but its own
lookup key: the dedup compares the values **as posix paths**, so `lib` and `lib/` — or `lib/vendor`
and `lib//vendor` — are one landing directory and the second entry is refused, with the error naming
the path as authored. Case is significant, like the filesystem it decides about, and so is
whitespace, a leading or trailing space being part of a Linux filename. The controller-side guard for
the collision this one cannot see compares the same way (below).

`cwd` is optional. Absent (`None`) stays valid and means "the controller defaults it to the repo's own
directory name". A blank *string* is not absent, and is rejected.

## What the contract cannot see

Some invariants need sources outside the manifest and stay in the controller: the shared-repo
clone-pool slug collision and unparseable-URL checks, which grant **names** `capabilities` may carry,
the emitted Service-port **name** collision across sources, and the rule that no `repos[].path` may
land on the **primary** repo's checkout directory.

That last one is the sharpest illustration of the boundary. It is a `repos[].path` collision like the
uniqueness rule above, but the thing it collides *with* — the environment's `owner/Name` create
reference, which the controller clones into `work/<last segment>` — is not part of the manifest and is
reachable from no model here. So the check lives in `podcomposer` instead
([manifest-guards.md](../../../controller/docs/lifecycle/manifest-guards.md), D197).

The grant names split the same way, which is what leaves `ManifestCapabilities` open
(`extra="allow"`, [base-classes.md](base-classes.md)): a grant is named by a
`controllerConfig.kubeconfigs` entry, so the admissible *name* set is the deployment's and no model
here can hold it, while the *value* rule above needs nothing but the value. The name check sits with
the composer guards above.

The Service-port name collision leaves one narrow residual the number/protocol rule here cannot close
— two ports from **different sources** (a `manifest.ports` entry and a `services[].expose`) landing on
the same number and protocol under different names still reach the API server. An `expose` number's
type comes from the controller's catalog, which the contract cannot see, so those entries get the
range check only.
