# Client enrollment: how a machine with no credential gets one (D228)

A machine holding no surface-① credential cannot call `POST /clients` to mint one — it has no bearer
to present. Enrollment is the bootstrap: it posts an **unauthenticated** request naming itself, the
controller parks it and announces it, and **an operator approves it from the bot's alerts chats**.
Only that approval mints. The routes and their status codes are the contract's
(`../../../docs/api/controller-api.md`, §Clients → Enrollment); the store the approval writes to
is [client-credentials.md](client-credentials.md); the operator's side of it is the bot's
([event-rendering.md](../../../bot/docs/runtime/event-rendering.md)).

## Why the two open routes are acceptable

The controller Service is published LAN-only (`isPublic: false`, D171) and already carries six other
routes with no guard ([auth.md](auth.md)). The pair adds nothing an audit has to weigh differently,
because **neither mints**: parking hands back an id and a code, and the credential appears only on
the operator-guarded approval. A human stands between every request and every credential.

The answer goes back to the bot on the **fleet stream** rather than through a callback, because the
controller has no callback path to the bot: surface ② is inverted — the bot subscribes and the
controller never dials it ([fleet-stream.md](../surfaces/fleet-stream.md)) — so the request rides
the SSE stream the bot already holds open, and the bot's answer comes back as an ordinary northbound
authenticated call.

## The verification code is what binds the credential to the machine

Parking returns two values, and they do opposite jobs.

The **request id** is `secrets.token_urlsafe(16)` — 22 characters, 128 bits. It is the **only** secret
protecting the one-time handoff, so it is random rather than derived from anything a caller could
guess (a counter, a timestamp, the requested name). It is also the token the bot addresses its
Approve/Deny buttons with, so its width is a wire-contract fact rather than an implementation
detail: `<verb>:<id>` is ~26 bytes against Telegram's 64-byte `callback_data` cap
([callback-data.md](../../../bot/docs/runtime/callback-data.md)). The buttons carry it inline in an
alerts group too, so every member's client receives it with the prompt. That exposure is accepted:
carrying the id inline is what keeps a prompt answerable after a bot restart.

The **verification code** is six digits and is *not* a secret — it guards nothing on its own, since
the approval it rides is already operator-guarded. It is read off one screen and matched on another:
the asking machine displays it, the prompt carries it, and comparing the two is what makes the
operator's approval bind the credential to the machine actually in front of them rather than to
whichever LAN caller reached the open route.

## The requested name is refused at request time, never at approval

The enrolling client proposes its own name, and the operator approves or denies it **as presented** —
there is no renaming in the prompt, because denying and re-requesting is the correction path and a
text-entry step in a callback flow buys nothing.

A name that collides with a chart-provisioned client is refused **when the request is made**, through
`ClientCredentialStore.is_static()`, before anything is parked. An unauthenticated caller must not be
able to put a name that already keys durable per-client state in front of the operator at all — the
prompt the operator is never shown is the prompt they cannot approve carelessly. The wire-level name
rule ([client-credentials.md](client-credentials.md)) is applied here too, through the same
`validate_client_name()` the mint route uses.

Whether the name already holds a record is computed at park time and rides the **announcement only**.
It is deliberately absent from the ticket the asking machine gets back: answering it to an
unauthenticated caller would publish the client list `GET /clients` keeps behind the guard.

## Parked requests are process state, bounded both ways

`PendingEnrollments` (`client_enrollment.py`) holds them in memory, not on the share. A request lives
for minutes and a controller restart legitimately loses one: a client polling across a restart is
told `gone` and asks again, which is the recoverable path. Only the record an approval mints is
durable.

- **A 300 s TTL on a monotonic clock** — monotonic so a request's window neither stretches nor
  collapses when the host steps its wall clock. Every entry point takes the lock and prunes first, so
  an expired request is unanswerable however it is reached: polled, approved or denied.
- **A cap of 16**, counting requests that have been answered but not yet collected — an approved one
  holds its slot until its poll, a denied one until its TTL. Reaching the cap refuses the **newest
  arrival** rather than evicting something the operator may be mid-approval on. That bounds what an
  unauthenticated route can grow in controller memory.

## One approval mints once, and one poll collects once

`approve()` runs the store's `issue` **under the pending set's lock**, which is what makes a second
approval of the same id find the request no longer pending rather than race to mint beside it. The
credential is held for the asking machine and never returned to the answering client, so nothing the
approve route returns or logs could carry a credential into Telegram.

**A mint the store refuses leaves the request pending, not spent.** `issue` raises under that same
lock and before `state` is set, so an [unreadable store](client-credentials.md) answers the approve
`409` with the request still parked and still answerable — a retry, a denial and the poll's `pending`
all continue to apply to it. No retry mints before the restart that refusal names, and a restart
drops the pending set with the rest of this in-memory registry, so the asking machine enrols again
once the file is readable.

`collect()` — the poll — answers one of four states, and an enrolling client is expected to tell all
four apart so that a denial, an expiry and a lost poll each have their own recovery. The read that
answers `approved` returns the credential and **burns** the request in the same breath, so every later read
of every surface answers `gone`. A **denial is kept until its TTL** rather than deleted, precisely so
the client learns `denied` instead of `gone`: denying is recoverable by asking again, and the client
can only act on that if it is told. `gone` is one answer for three histories — expired, already
collected, never held — so an id that never existed is indistinguishable from one that has been
spent.

## No request is stranded by a bot that was away

The announcement is published straight after parking, and a subscriber that attaches mid-window is
**seeded** from `pending()` — the still-pending set, pruned, with answered requests excluded so
nothing settled raises a second prompt. The seam and the one-frame-not-two property are the fleet
stream's ([fleet-stream.md](../surfaces/fleet-stream.md)).

The consequence the operator sees: after a bot restart, a request still inside its TTL raises a
**fresh** prompt in the alerts chats, and a request answered from another alerts chat's copy of the
same prompt answers `404` on the second tap — a terminal outcome of the flow rather than a refusal,
which the bot renders as a closed prompt rather than a silent no-op.
