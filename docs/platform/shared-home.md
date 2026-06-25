# Shared home storage

Every env pod shares **one durable ZFS home** (D061). There is no per-env home, no CephFS, and no
history archival — the storage model matches the single-node, "one box, many shells" reality of the
homelab.

## One home, shared

A single ZFS dataset provides the durable home (`/home/<user>`) mounted into every env pod. Choosing
one shared ZFS home over per-env volumes (and over the earlier CephFS direction) removes two sync
subsystems and a CephFS dependency, and fits how the operator actually works: many environments, one
machine, one home.

- **Only the controller mounts the durable share** (D034). Env pods receive the home but are not
  given the broader sensitive shares — keeping those off the low-trust env pod.
- **Per-pod overlays** sit on top of the shared home so that image-provided directories (caches,
  tool state) are not shadowed by the shared dataset. The per-env storage tiers / home-overlay
  composition is controller-side design (D096) — see the controller docs for how it is assembled.
- An env's working files live under its own folder keyed by `env-id` (see
  [no-database.md](../conventions/no-database.md) for the key); the home is the durable, shared part.

## No archival

There is **no history archival** of an env's home or work. A deleted env's storage is removed (see
the bot's delete-confirm copy, which states this to the operator). The durable thing is the shared
home, not a per-env snapshot history.
