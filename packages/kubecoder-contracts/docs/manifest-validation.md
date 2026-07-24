# Manifest parse-time validation

`manifest.py` (`.kubecoder/config.yaml`, D038) fails a malformed manifest **at parse** — when
`Manifest.model_validate` runs — rather than at k8s pod/Service admission. The reader
(`controller/…/manifest_reader.py`) turns the pydantic `ValidationError` into a `ManifestInvalid`
carrying each validator's message and an addressable `loc` (`repos[0].path`), which the controller
surfaces as a `422 validation_error` on sync and an async `environment.error` on create. The whole
point of validating here is that the operator gets one crisp, located error instead of a confusing
late failure (a Pending pod, a rejected Service, or — for the filesystem-landing paths — a
root-privileged clone that escapes the env tree).

## What is validated, and where

Format and cross-field invariants are `@model_validator`s on the model they guard (the
[code-style](code-style.md) validation pattern). Each raises a **single** `ValueError` naming the
offending value; rules do not aggregate.

| Rule | Where | Raised when |
| --- | --- | --- |
| tool / port `name` is an RFC 1123 DNS label | `ManifestTool` / `ManifestPort` | malformed or >63 chars |
| tool `resources.limits.memory`, `shmSize`, `activationWrapper` | `ManifestTool` | missing / malformed |
| `sslOffload` only on a `type: http` port | `ManifestPort` | requested on any other type |
| **filesystem-landing path** shape — `ExtraRepo.path`, `Manifest.cwd` | `ExtraRepo` / `Manifest` | blank, absolute, or a `.`/`..` segment (D134) |
| **`repos[].path` uniqueness** across all repos | `Manifest` | two repos share an effective path (D134) |
| tool / port / **service** name uniqueness | `Manifest` | a name repeats within its namespace (D134 adds services) |
| **port number 1–65535** — `ports[].port`, every `expose` entry | `ManifestPort` / `ServiceSelector` / `ToolchainSelector` | a number outside the range (D134) |
| **port number + L4-protocol uniqueness** across `manifest.ports` | `Manifest` | two ports derive the same k8s Service port (D134) |
| `env` / **`secrets`** name is a POSIX env-var name | `Manifest` | a name breaks the shape (D134 adds `secrets`) |
| `env` name is not platform-owned | `Manifest` | a `KUBECODER_*` or listed platform name |
| `homeOverlays` entry is a single home-relative dir name | `Manifest` | absolute / contains `/` / `.`/`..` / blank |

## The filesystem-landing path rule is multi-segment; `homeOverlays` is single-component

`ExtraRepo.path` and `Manifest.cwd` both land under the env's `/work` root — the controller joins
each onto the env's storage before it clones (`path`) or launches a session / `setup` (`cwd`).
`_reject_unsafe_landing_path` refuses a blank, absolute, or `.`/`..`-traversing value so the join
cannot escape the env tree, but it **allows a `/`** (a multi-segment `lib/vendor` is a legitimate
nested checkout / launch dir). `_validate_home_overlays` is stricter: an overlay names a **single**
direct child of the env home, so a `/` is rejected outright. The two rules are deliberately
different because the keys land different things; both keep the value **verbatim** (no trim, no
normalization — a backslash is a legal Linux filename char, only `/` is a separator).

`cwd` is optional: absent (`None`) stays valid and means "the controller defaults it to the repo's
own directory name". A blank **string** is not absent and is rejected.

## The PortType → L4 mapping is exported, not restated

The port number/protocol-collision rule needs to know which L4 protocols a `PortType` derives.
That mapping (`http`/`https`/`tcp` → TCP, `udp` → UDP, `tcp/udp` → TCP then UDP) is a rule the
controller's Service composer must agree with, so it is **exported** as `port_type_l4_protocols`
(the [export-not-copy rule](conventions.md), D134) rather than copied into each layer. The order is
load-bearing: `tcp/udp` yields TCP before UDP because the controller emits `<base>-tcp` before
`<base>-udp`. `manifest.ports` is the only scope the contract can protocol-resolve — an `expose`
number's type comes from the controller's catalog, which the contract cannot see, so those get the
range check only.

## What the contract cannot see, and the controller still checks

Some invariants need sources outside the manifest and stay in the controller: the shared-repo
clone-pool slug collision and unparseable-URL checks (`validate_shared_repos`), and the emitted
Service-port **name** collision across sources. The last leaves one narrow residual the contract's
number/protocol rule cannot close — two ports from **different sources** (a `manifest.ports` entry
and a `services[].expose`) landing on the same number and protocol under different names still reach
the API server — documented as a known residual in `api/controller-api.md`.
