# The capabilities inventory

`Environment.capabilities` is outside the Go codegen closure, so the worker meets it by hand three
times over: a tolerant decode subset in `controllerclient`, the `capabilitiesView` projection behind
`kc env describe --output=json`, and the human `capabilities:` block, which names its fields in
`Fprintf` calls and iterates nothing. A capability added here and forgotten there breaks nothing —
it simply stops appearing in `kc env describe`, the command reporting fewer capabilities than the
controller knows while every gate stays green.

The inventory closes that. The repo-root fixture `contracts_fixtures/environment_capabilities.json`
enumerates **every leaf** of the capabilities block in the wire form the worker sees, and each
language asserts its own half against it. Same shape and directory as the
[route inventory](route-inventory.md), and as distinct a mechanism from it as both are from the
codegen drift gate.

## What the fixture says

One entry per leaf: `wirePath` (the dotted camelCase path inside the `capabilities` object), a
wire-valid `sample`, and a `disposition` — either `rendered`, which carries `describe.json` (the
dotted path under the `--output=json` `capabilities` object), `describe.textLabel` (the human line
that carries the value, several leaves sharing one) and `describe.textFragment` (the substring that
line must contain, which is not the sample itself where the render words it: `true` renders
`enabled`); or `omitted`, which carries a `reason`.

Omitted leaves carry a sample too, so the entries assemble into one **complete** capabilities
document — which is what makes an omission check a statement about the render rather than about the
payload.

The fixture is **not** a wire contract. `../../../docs/api/controller-api.md` is, and it
alone says what the block carries; the fixture records dispositions on top of it.

## Compose-time leaves: omitted, yet shown

`capabilities:` is the one block `kc env describe` assembles from **two** sources. Three leaves —
`github.level`, `fleetAdmin.enabled` and `samba.enabled` — are omitted from the self-read and still
appear in the rundown, because the command reads those facts off the pod's own mounted env file
instead ([env-describe.md](../../../worker/docs/env-describe.md)). The two lifecycle
capabilities, code-tunnel and sshd, come off the wire, and so does the capacity exemption, which no
pod is composed from: the controller reads it from `config.yaml` as it stands now.

Such a leaf carries a `composeTime` block on top of its `reason`:

- **`envFileSample`** — the value the env file supplies in the worker gate's run. It is pinned
  **different** from the leaf's wire `sample`, so the gate serves the two sources different values
  and a render carrying the env file's is proof the source moved. Equal samples are fatal: the render
  could not then tell the two apart.
- **`describe`** — the same `json` / `textLabel` / `textFragment` triple a rendered leaf carries,
  naming the render slot the *fact* still occupies. Claiming it is what keeps the reverse coverage
  direction binding: a slot no leaf accounts for still reds.

The Python half reads none of this — its subject is the pydantic model, which is unshrunk and still
carries all three leaves for the fleet-facing surfaces.

## What each side asserts

- **This package** (`tests/test_capabilities_fixture.py`) — the fixture's `wirePath` set *equals*
  the `Capabilities` model's leaf set, derived by recursing `model_fields` and taking each field's
  alias with `Model | None` unwrapped, never from a hand-kept list. Every leaf must state a
  disposition, and the assembled document must survive
  `model_validate(...).model_dump(by_alias=True, mode="json")` unchanged, so every sample is the
  contract's own shape. It reads nothing under `describe`.
- **The worker** (`internal/envdescribecli`, `TestDescribeCoversEveryCapabilityTheContractCarries`)
  — serves the assembled document from an `httptest` server and runs `kc env describe` in both forms
  through the real self-read client, putting decode, projection and both renders downstream of the
  fixture. Every `composeTime` leaf's `envFileSample` is loaded onto the `Deps` field standing in for
  the mounted env file, so the same run drives both sources; a `composeTime` leaf whose wire path
  names no such field is fatal rather than silently compared against a zero value. That is what lets
  one test reach all three hand-written copies: a leaf the decode drops arrives as a zero value and
  fails its sample comparison, a leaf either render drops fails its coverage check. Coverage runs in
  both directions — every claimed render slot must carry the value **its own source** supplies (the
  wire sample for a rendered leaf, the env file's for a compose-time one), a plain omitted leaf must
  be absent from the projection, and neither form may render a path or a label no leaf claims.

So a capability added to the model reds here until the fixture states it, and reds in the worker
until `kc env describe` carries it.

## What it does not catch

**Values.** Each claimed slot is compared against its own source's sample, so an environment whose
capabilities carry different values passes — only the field *set* is pinned. Today's four reshapes
(`github.level` landing as a bare `github`, `samba.enabled` as a bare `samba`, `fleetAdmin.enabled`
as a bare `fleetAdmin`, `capacityExempt.enabled` as a bare `capacityExempt`) move a value without
transforming it; one that transformed it would red here first and grow the fixture a field.

Vacuity is guarded on both sides. The model half asserts both leaf sets non-empty and no duplicate
`wirePath`, so the equality cannot be satisfied by an empty or self-shadowing set. The worker half
fatals on a fixture that is empty, structurally incomplete, carrying only one disposition — an
all-omitted one would leave its coverage sweep proving nothing — or giving a compose-time leaf the
same value on both sources, and its checker is itself proved to red on a fixture leaf the render
lacks, on a rendered path no leaf claims, and on an omission that started rendering.

## Adding a capability

State the new leaf's disposition in the fixture in the same change; nothing else will let the
Python half go green. An omission is a decision recorded with its reason, and recording it does not
close it: rendering one later is an edit to this fixture as much as to the worker. Moving a leaf's
*source* rather than its visibility is the third move — an omission plus a `composeTime` block, and a
`Deps` field wired into the worker gate.
