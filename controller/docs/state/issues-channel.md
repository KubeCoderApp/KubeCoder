# The issues channel, controller side (D165)

`Environment.issues` is the env's one error/warning channel: everything the controller has to tell the
operator about an environment arrives on it, from any producer, in one shape. This doc is the
controller's half — who files onto it, how an entry is classified, when a stored entry clears, and the
invariants the projection holds. The **wire model** (`EnvIssue`, the always-present `[]`, prose-only
entries with no machine-readable discriminator) is
[the contracts' conventions](../../../packages/kubecoder-contracts/docs/conventions.md); the status
the channel explains is [status-derivation.md](status-derivation.md).

## `error` means the environment can't start

One demarcation classifies every entry, the same one `IssueSeverity` encodes: **`error` = this
environment can't start**, everything else is a `warning`. A running, serving pod never justifies an
`error` however unhappy the thing being reported — a stale worker, a broken manifest, a leftover clone
are all warnings — and a bring-up step that failed fatally is always an `error`, even though nothing
is on fire yet.

Severity is what every gate reads, never the shape of the list. `EnvMetadata.has_error` — an
`error`-severity entry exists — is **the** predicate for *"has this env recorded a failure"*, and
every gate that asks resolves through it: the status projection, the explaining-entry gate below, the
stuck detector, the departure gates, the roll's three sites, the on-success clear. Answering "the list
is non-empty" instead would change all of them at once — a warning-only env would derive `error`, lose
its curated bring-up rider, and stop being flagged when genuinely stuck. `EnvMetadata.latest_error` is
the companion the `status_reason` rider reads: the **most recently appended** error, so the newest
failure explains the env.

## Stored producers

These append to `EnvMetadata.issues`, the persisted list that says *what the env's last attempt has to
say about itself*. Entries are timed and project **as recorded** — severity and `time` pass through
untouched.

| Producer | Severity |
|---|---|
| a bring-up or teardown step that failed (`EnvironmentService._record_error`) | `error` |
| composition dropping or substituting a catalog-backed name it could not resolve | `warning` |
| a `state/` or `work/` chown that could not be applied, naming the Start/Reset remedy | `warning` |
| a start that could not reserve a code-tunnel slot at the cap | `warning` |
| the [stuck-bring-up detector](../lifecycle/recovery.md) | `error` |
| the [departure detector and the failed-pod recorder](../lifecycle/departure.md) | `error` |
| the [upgrade roll](../lifecycle/upgrade-roll.md) failing to recreate an env | `error` |
| the [poison-record repair](metadata-repair.md), whose reseeded record *is* one `error` entry | `error` |

## Live producers

These are re-derived by the projection on every read (`_assemble_issues`, `store.py`) and store
nothing. Their `time` is null — a detection timestamp of "now" on a value recomputed every read is
noise — and they self-clear: the moment the condition stops deriving, the entry stops being produced.

| Producer | Severity | Gate |
|---|---|---|
| [dead-weight repo copies](shared-repos.md) | `warning` | any status |
| the live pod's involuntary-restart reason, with its exit code where one exists | `warning` | a pod is present |
| a present-but-invalid on-disk manifest, which projects the env degraded — no services, no ports, no `ref` | `warning` | `running` only |
| a pod whose `deployment_id` stamp is not this controller's, so it serves a worker from another deployment (D156) — an unstamped pod included | `warning` | `running` only |
| the explaining entry for an env that derives `error` with nothing recorded (below) | `error` | `status == error` |

The two `running`-gated warnings are gated because their prose asserts it. An absent manifest is the
supported default and stays quiet; only a present-but-invalid one is named. The stale-worker entry
names Stop → Start as its remedy, because a bare Start no-ops a `running` env and so cannot swap a
live pod.

**Ordering: every error precedes every warning**, so the operator reads the fatal thing first. Within
a severity the order is source order — stored entries in append order, then the live ones in the fixed
order they derive — so identical state re-reads identically and the card never reshuffles.

`cleanup_pending` is the separate field the wire model reserves for actionability, and the controller
derives it from the **same** detection that produces the dead-weight warning, so flag and prose can
never disagree. The prose stays surface-neutral — it names no control, because one producer feeds
every consumer through one generic renderer.

## `status == error` always explains itself

**A `status` of `error` implies at least one `error`-severity entry.** `derive_status` has three paths
to `error` and only one — a recorded error — carries its own explanation, so the projection supplies
the other two: when the status is `error` and the record holds none, it files the explaining entry,
branching on which live shape fired. A Failed-phase corpse gets the failed-pod entry, enriched when
the corpse carries a terminal reason; a wedged-Pending pod gets one naming the blocking reason in the
operator's terms, never the raw Kubernetes token. The branch is taken through the same `wedged_reason`
predicate that drove the status — one detection, both surfaces — and `errored` is read *before* both
pod checks, so a stored error can never double up with a live-filed one.

**The invariant is one-directional — do not "complete" it.** An env that is *not* in `error` may still
carry an `error` entry, and that is a feature: `derive_status` reads `delete`/`stop` before `errored`,
so an env holding a recorded error that is then killed derives `stopped` **while keeping its error
entry**, which is what [the manual promises about
Kill](../../../manual/docs/behavior/lifecycle.md). Suppressing the entry on a non-`error` env would
mean *adding* a status-dependent filter to delete a documented behaviour. Stop and kill only record an
op and never touch the stored list, so the entry survives by construction.

## `errored` does not read the projected channel

`derive_status`'s `errored` argument is sourced from **stored** state (`EnvMetadata.has_error`) at
every call site, and stays there. Feeding the projected channel back would be **circular**: the
explaining entries exist *because* `derive_status` returned `error`, so using them as its input closes
a loop. Nothing is lost by keeping the input stored-only — the live warning families can never
contribute an `error`, and the failed-phase and wedge entries are a consequence of the status rather
than a cause of it.

## Clearing the stored list

The store exposes three primitives, one per clear rule, all under the env lock like every other
mutator ([metadata-record.md](metadata-record.md)): `append_issue` appends one entry of either
severity and never overwrites; `clear_issues` drops every entry; `clear_error_issues` drops only the
`error`-severity ones, so **warnings survive**. The list describes **one attempt**, and three rules
keep it that way:

1. **Cleared synchronously at the entry point** — `/start` and `/reset` — so the previous attempt's
   entries drop the moment the operator acts rather than when the build works. It runs *after* the
   admission check, so a **refused** admission leaves the recorded failure intact; the upgrade roll
   depends on that.
2. **Cleared again at the top of the attempt's own execution**, bring-up *and* teardown alike. Rule 1
   fires before the attempt is queued and the job slot is taken on the worker thread, so there is an
   unbounded **queued window** in which an out-of-band recorder can append; without this clear such an
   entry outlives the attempt that disproved it and latches a permanent `error` on an env that came up
   healthy. The teardown half is load-bearing rather than symmetric: a teardown that cannot finish is
   re-submitted by delete-resume every tick and an `op=delete` env can reach no other clear, so it is
   the one path that retries its own append. What it trades is visible — a `deleting` env's list is
   empty for as long as its teardown executes.
3. **On success, only the `error` entries are cleared.** A successful attempt proves no error is
   current, so one still standing is a stale out-of-band entry. The severity scoping is a decision,
   not an oversight: a warning recorded by an attempt that goes on to succeed is exactly what the
   operator must still be told, and an unconditional clear would leave a green env with no record of
   what was dropped.

An abort at a bring-up's safe point does none of these — a supersede says the operator changed their
mind, not that the entry was wrong — so what the attempt appended stands until the next attempt
clears. There is **no dedup and no cap**: the no-error gates on the out-of-band producers already
deliver one-incident-one-message, and rule 2 bounds growth because every async attempt clears first.
That reasoning is only as good as the clear it rests on — an append on a path with no attempt behind
it would have no bound at all.

## A flat `lastError` reads back as one entry

A record carrying a flat `lastError` object normalizes on read into a one-element `issues` list of
severity `error` carrying its `title`, `detail` and `time`; the legacy `type` has no counterpart on
`EnvIssue` and is dropped. The conversion runs in a `before`-mode validator on the raw record because
the model is `extra="ignore"` — an `after` validator would run with the key already gone, and the env
would read back with `issues == []` and quietly derive a non-error status with its explanation lost.
The record carries no schema marker, so presence of the key is the discriminator, and a `lastError`
that is not an object fails validation rather than degrading — which the read answers by
[repairing the record](metadata-repair.md), the validator's message being what the quarantine log
then prints. Every mutator rewrites the whole record, so the
first write erases the key: a read that tolerates the older shape until it is re-written, not a
standing dual-shape adapter
([change-discipline](../../../docs/conventions/change-discipline.md)).
