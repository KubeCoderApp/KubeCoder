# Change discipline

KubeCoder has **no external consumers**. Controller, worker, bot, MCP adapter, contracts and the two
VS Code extensions are developed and deployed as one set, and every deploy of a new build restarts
or stops every running environment it finds
([upgrade-roll.md](../../controller/docs/lifecycle/upgrade-roll.md)) — so a pair whose halves were
built at different times is a state the system **closes**, never one it accommodates. That fact
licenses the discipline below, which the whole codebase leans on.

Three windows exist while it closes, and none of them buys a shim.

- **Controller↔worker**: the boot upgrade roll walks the fleet *behind* the new controller's socket
  bind, so until the walk reaches an env, that env runs the previous deployment's worker against the
  new controller. The walk is what closes it, and an env it could not roll is reported rather than
  tolerated.
- **Controller↔bot and controller↔MCP**: those are their own Deployments and roll independently of
  the controller's, so for the length of a rollout the two halves of the contract are not the same
  build.
- **Controller↔desktop extension**: the desktop VS Code extension is installed on the operator's own
  machine, so no deploy restarts it. It closes its own window instead — it reads the version
  manifest published beside the manual on activation and every four hours, and installs a newer
  build as it finds one, asking nobody
  ([vscode-desktop/docs/packaging.md](../../vscode-desktop/docs/packaging.md)). The window is
  therefore longer and less predictable than the other two: the install is installation-wide but
  each VS Code window runs the build it came up on until it reloads, and the reload is only ever
  offered. Nothing negotiates a version across it; a surface-① change that the older build cannot
  read simply reaches the operator as a failed call until that window is reloaded.

All three are **deploy-sequencing** concerns. Adding or removing a required field on the
controller↔bot contract is never softened into optional-with-default (D170). The models refuse an
extra key as they refuse a missing one, so during the window the bot rejects the payload in either
direction. Three things bound what that costs:

- **Neither half outlives its own handover.** The controller and the bot both roll under
  `strategy: Recreate`, so each old pod is gone before its replacement starts. The window is the time
  the two replacements take to be up.
- **A frame the bot cannot read is skipped, not fatal.** It logs the frame and keeps the stream
  ([fleet-subscription.md](../../bot/docs/runtime/fleet-subscription.md)), so a skewed `Environment`
  costs the repaint and the alert that frame would have brought.
- **A reconnect brings the screens up to date.** The bot dials again after any failure of its stream
  and reads `GET /environments` on every connect
  ([event-rendering.md](../../bot/docs/runtime/event-rendering.md)). What the window does cost is a
  lost frame's alert, which nothing replays.

## Clean breaking changes

When you change an interface, a data model or a wire contract, **fix every caller in the same
change**. Do not keep the old interface alive beside the new one: no optional parameter defaulting to
the previous behaviour, no adapter layer, no translation trampoline, no deprecated re-export. The
number of files a change touches is not a cost worth optimising; an incomplete migration is.

A contract change starts at the **controller** — the leading subproject, the only component that
talks to both the cluster and a worker — and ripples outward to the bot, the MCP adapter and the
worker. Make the whole ripple in one change. The mechanics for the contracts package specifically,
including the two gates that catch a half-done ripple, are
[changing-a-model.md](../../packages/kubecoder-contracts/docs/changing-a-model.md).

## Where the licence stops

**Internal interfaces** — code-level APIs, module boundaries, anything both of whose sides deploy
together — break freely.

**External surfaces** are anything a live cluster or already-written data depends on *across* a
deploy: the `docs/api/*.md` wire contracts between separately-restarting pods, storage layouts on
the ZFS share, and the Kubernetes object shapes the reconciler reads back. These still change
**cleanly** rather than compatibly — the rules above are unchanged — but the change must account
for what already exists live, with a migration note, an explicit recreate step, or a read path that
tolerates the old shape *until it is re-written*.

In slice terms that discipline has an owner: **the implementing phase carries the `docs/api/*.md`
correction, in the same change as the code, and a verification criterion covers it.** The contracts
live in this repo so that correction rides the phase's own branch. The doc phase does not own the
wire contracts — its pass only verifies them against the slice's diff
([slice-doc-plan.md](../operations/slice-doc-plan.md)) — so a plan that leaves the contract edit
implicit ships a contract stating the opposite of what was built.

The shape of that last option matters: the controller's `metadata.json` reader converts a legacy
record on read, and because every mutator rewrites the whole record, the first write after the deploy
erases the old key for good. That is a self-retiring migration, not a standing dual-shape adapter —
the difference between a conversion with an end and a compatibility layer without one.

## No API versioning

The wire surfaces carry **no version prefix**: paths are bare (`/environments`, not `/v1/...`) —
D026. The surfaces are internal to the pod network and ship as a set, so a controller/worker skew is
resolved by restarting the pod onto the new image, never by negotiating a version. Versioning would
buy exactly the compatibility guarantee this project refuses to pay for. The rule's detail for the
REST surfaces lives with the contracts in
[`api/README.md`](../api/README.md); the surfaces themselves are
[wire-surfaces.md](../architecture/wire-surfaces.md).

## No tombstones

When code is replaced or removed, **delete it completely**: no commented-out blocks, no `# removed`
markers, no stub functions, no re-exports at the old import path, no "moved to X" docstrings. The
same applies to this documentation set — a superseded convention is a *rewrite* of the doc, never an
appended changelog ([documentation model](../documentation-model.md)).
