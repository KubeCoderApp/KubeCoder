# The named-client credential lifecycle (D227)

Surface ①'s named clients come in **two halves**, and both resolve on every request. The **static**
half is chart-provisioned — a Secret per client arriving as `KUBECODER_CLIENT_TOKEN_<NAME>`
and held in `ClientRegistry` ([settings.md](../config/settings.md),
[secrets.md](../../../docs/conventions/secrets.md)). The **minted** half is a durable store the
controller writes itself, `ClientCredentialStore` (`client_credentials.py`): a credential it
generated, because an operator called the mint route or because a machine
[enrolled](client-enrollment.md). Neither half subsumes the other. What a credential *is* — opaque,
resolved to a record carrying a stable name, stored as a one-way digest — is [auth.md](auth.md);
the routes, payloads and status codes are the contract's (`../../../docs/api/controller-api.md`,
§Clients). This doc is the mechanism behind them.

The difference that matters is **revocation**. Dropping a minted record takes effect on the next
request, touches nothing else, and needs no roll; revoking a static client means changing what the
controller's Deployment is given and restarting it ([auth.md](auth.md)), which cuts every other client
off for the length of that roll. That is what
makes a per-machine credential worth minting rather than provisioning: a stolen laptop's credential
can be killed from the bot, behind one confirm, without disturbing the bot's own.

## The store is one small file on the share

`<zfs>/system/client-credentials.json`, beside the notification cursors and the repo MRU — the
share's idiom for durable state too small for a database (D046/D061,
[storage-and-metadata.md](../state/storage-and-metadata.md)). A one-way hash is neither a database
row nor a provisioned secret, so it collides with neither the no-database rule nor the secrets rule.

```jsonc
{ "clients": [ { "name": "macbook", "digest": "<hex sha-256 of the credential>" } ] }
```

**Nothing readable is ever written.** A record is a name and a digest, so the file discloses which
machines hold a credential and nothing that would let anyone present one. A minted credential exists
in the controller for the length of the `issue()` call that returned it, and no read path returns it
again.

Writes are tmp+rename under a writer lock, like every other write on the share. **Every read
degrades to "nothing"** — absent file, unreadable file, garbage bytes, a malformed entry, a digest
of the wrong width — because degrading here means the credential does not resolve: a corrupt store
closes the surface rather than opening it, and never crashes the controller.

**D237 — a store that never read its file refuses to write over it.** Degrading to nothing is
right for the resolver and wrong for the writer, because this process is the file's only writer and a
write persists *memory* rather than reading the share back (below) — so a set that never came off
disk would be written over the records still on it. An **absent** file is a legitimately empty store
and mints as normal. A file that is *there* and produced no set — it could not be opened or decoded,
or it holds no `clients` list — is a fault: `issue()` and `revoke()` raise
`ClientCredentialStoreUnreadable`, which the routes answer as a `409` ([errors.md](errors.md),
[route-inventory.md](route-inventory.md)). Both fault branches log at `error`, naming the path and
what the fault costs, where the read degrade above is silent.

An entry `_record_of` refuses is **not** that: the set was read and is simply smaller, so it still
mints. The line is drawn at a read that produced no set, not at a record that fell out of one.

The file is read **once, at construction**, so the refusal lasts the process. Recovery is a
permissions fix **and** a controller restart, in that order: making the file readable changes nothing
by itself, and until both have happened no minted credential resolves and neither write is taken.
Re-attempting the read while the store holds a never-read set, and refusing the client routes
outright until the file is readable, were both weighed and refused.

The [notification cursors](../surfaces/fleet-stream.md) and the
[repo MRU](../state/storage-and-metadata.md), two share-backed stores beside this one, tell the same
absent-from-unreadable apart and log the same way, but keep their read-modify-writes. What separates
them is what a lost record costs: a lost cursor costs a client the notifications published while it
was away and a lost MRU refills on the next create, where a destroyed credential record de-enrols a
machine for good. The [timer store](../timers/store.md) follows this store's rule instead, refusing
its writes rather than writing an empty set over the timers still on disk.

## Minted credentials resolve without a restart

The registry is a build-once snapshot hanging off the frozen `Settings`; the store deliberately is
not. It hangs off `ControllerContext` instead, because a record added must resolve on the next
request and a record removed must stop resolving on the next request, with no controller roll.

The records live in memory as an immutable `(name, digest)` tuple **swapped whole** under the writer
lock, so `resolve()` — which runs on every guarded request — takes no lock and never sees a
half-applied write. This process is the file's only writer, so a write reads and modifies *memory*
rather than reading the share back: a file the controller could not parse would otherwise silently
diverge from the set it is resolving against.

The guard scans **both halves on every resolve**, static first and then minted, with **no early
return between them** — the same discipline as the no-early-break scan inside each half, so the time
taken narrows down neither which client matched nor which half it was in. The store's scan is a scan
rather than a digest-keyed mapping for the same reason: that mapping's `__eq__` would be the plain
`==` the constant-time compare exists to avoid.

## A name holds at most one record

`issue()` **replaces** rather than accumulates. Both doors into the store — the mint route and an
approved enrollment — go through it, so revoke-by-name has exactly one record to remove and
`resolve()`'s no-early-break scan never has two matches to arbitrate. The displaced credential stops
working the moment the new one is minted, and the caller is told (`replaced` on the mint response,
`replacesExisting` on the enrollment prompt) rather than left to discover it.

That is what makes **per-machine** granularity cheap: a re-imaged laptop or a cleared credential
store re-uses its own name, and the old record dies as the new one lands. Nothing has to be revoked
first.

## A static client's name is never store-backed

Both refusals exist because a static name already keys durable per-client state — the fleet stream's
notification cursor ([fleet-stream.md](../surfaces/fleet-stream.md)) — and a second record under one
of those names is a collision the resolver should never have to arbitrate:

- `issue()` and `revoke()` raise `ClientNameRefused` for a static name, which the routes answer as a
  `409`. Revoke refuses rather than silently doing nothing, because doing nothing would read as a
  revocation that took.
- **A chart value added later for a name the store already holds is resolved at construction**: the
  static client wins, being chart-provisioned, and the shadowed record is dropped **and the share
  rewritten** — so removing that chart value again does not resurrect a credential the operator
  watched stop working.

The comparison is never a bare `==`. `auth.normalize_client_name()` — `strip()` then `lower()` — is
the one spelling, the one `_load_client_registry` already registers a static client under, so `Bot`
and `bot` are one client to every collision test, replace and revoke. Stripping matters because the
minted half's names arrive off the wire, where the static half's come from an env-var suffix that
carries no padding: it leaves a wire-supplied name no whitespace trick for dodging a collision.

## The wire-level name rule is the store's caller's, not the store's

The store refuses only the two names a caller cannot fix by asking differently — blank and a static
client's. `validate_client_name()` is the wire check the routes apply first: **normalise, then**
1–40 characters matching `[a-z0-9][a-z0-9._-]*`. Normalising first is what lets `MacBook` be accepted
*as* `macbook` rather than refused for its case, and the response echoes the stored spelling so a
caller never has to guess it.

Because validation runs before the store sees the name, a `ClientNameRefused` reaching the route
layer can only be the static-name one — which is how the two refusals are told apart without a
second `is_static()` call.

## What never appears in a log line

The registry logs `.names`; the store logs its names at startup and the client name plus `replaced`
on a mint, and the enrollment routes log the client name. Neither a credential nor its digest is
ever logged, returned in an error body, or carried on any frame.
