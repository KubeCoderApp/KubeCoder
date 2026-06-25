# Change discipline

KubeCoder is a greenfield app with **no external consumers** — the controller, worker, bot,
contracts, and extension are developed and deployed together as one set. That single fact licenses an
aggressive change discipline that the whole codebase relies on.

## Clean breaking changes

When you change an interface, a data model, or a wire contract, **fix every caller in the same
change**. Do not preserve an old interface alongside the new one: no optional parameters that default
to the previous behaviour, no adapter layers, shims, or translation trampolines between old and new.
The number of files a change touches is not a cost worth optimising; an incomplete migration is. A
contract change starts at the controller (the leading subproject) and ripples outward to the bot and
worker — make the whole ripple at once.

There is **no backwards-compatibility surface to maintain**, because there is nothing outside the
deployment to be compatible with.

## No API versioning

The wire surfaces carry **no version prefix** — paths are bare (`/environments`, not `/v1/...`)
(D026). The surfaces are internal to the pod network and ship as a set; a controller/worker version
skew is resolved by restarting the pod on the new image, not by negotiating a version. Versioning
would buy a compatibility guarantee we explicitly refuse to pay for. The detail of this rule for the
REST surfaces lives with the contracts in [`api/README.md`](../../../KubeCoderSpecs/api/README.md);
see also [wire-surfaces.md](../architecture/wire-surfaces.md).

## No tombstones

When code is replaced or removed, **delete it completely**. No commented-out blocks, no `# removed`
markers, no stub functions, no re-exports left at the old import path, no "moved to X" docstrings. The
same applies to this documentation set: a superseded convention is a *rewrite* of the doc, never an
appended changelog (see the [documentation model](../documentation-model.md)).

These three rules are repeated verbatim in every subproject's `CLAUDE.md`; this doc is their canonical
home.
