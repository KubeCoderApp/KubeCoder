# Synchronous refusals

How the bot tells the operator that the controller said no. This is the *synchronous* path — a
`problem+json` body returned by the call the operator just triggered. A problem reported later, on the
env snapshot, is the issues channel instead ([env-card.md](env-card.md)).

## The shape

A refusal renders **inline as a fresh message**, never as an edit, so the menu or detail it came from
stays put and the operator can read the reason and retry from where they were. The typed-input flows
are no different: their refusal fresh-sends below the placeholder, which is left in place
([typed-input.md](typed-input.md)).

Everything reaching this path arrives as a `ControllerError` carrying a parsed `Problem` — an
admission `409`, a namespace `403`, a validation `422`, a `5xx`, or the synthesised
`controller-unreachable` for a transport failure
([../runtime/controller-client.md](../runtime/controller-client.md)). Handlers catch it at four
chokepoints and hand it to `_refuse`; anything that escapes even those hits the last-resort error
handler, which posts the same generic retry line rather than dying silently
([../runtime/handler-topology.md](../runtime/handler-topology.md)).

The default copy is the problem's **title** followed by its **detail**. Every problem type's detail is
curated operator-facing text, so it renders verbatim — with three exceptions.

## The three special cases

- **`admission-blocked`** appends a concrete `Node X is at capacity (running/cap).` line when the
  problem carries `node`, `runningEnvironments` and `maxEnvironments` — `(9/8, 1 on a timer overflow
  slot)` while its `overflowEnvironments` is above 0, the capacity view's clause — and always
  appends `Stop or delete an env, then try again.` The gate's other refusal — a target node with no
  cap entry at all — carries `node` alone
  ([admission.md](../../../controller/docs/lifecycle/admission.md)), so it degrades to title plus
  detail, and the detail is what has to carry the meaning.
- **`name-conflict`** appends `That name is already used by another environment — try a different
  one.` Because it is a try-again situation, the rename flow **stays in its capture state**: the
  prompt is left live and the operator's next typed name is a retry, with no need to re-tap Rename.
  It is distinct from the generic `409 conflict` the controller returns while an env is deleting, and
  every other rename refusal ends the capture — see [typed-input.md](typed-input.md) for what happens
  to the prompt then.
- **`internal`** is the one type whose `detail` is **never rendered**. `internal` is what the
  controller raises when something broke *inside* it, and the bot does not judge, message by
  message, whether that particular detail is copy for the operator: an `internal` refusal shows the
  controller's title plus the generic retry line. The suppression is keyed on the **type**, not on
  the shape of the text, so it holds for whatever an `internal` problem carries next; a type with no
  case keeps rendering its detail. What that costs is real and accepted: the controller's `internal`
  details are curated prose naming a next step, and the operator reads the generic line in their
  place.

## The bound of the `internal` guarantee — the other path

The suppression above is a property of **this path only**. The env card prints whatever the
snapshot's `issues` carry, clamped but otherwise verbatim, so what protects it is the producers'
own discipline rather than anything the bot does: a recorded `detail` is
[curated operator prose or nothing](../../../controller/docs/state/issues-channel.md). The bring-up
and teardown catch-all arms, whose exception is an httpx/Kubernetes repr, write fixed prose of their
own and leave that text to the log; the arms that do pass an exception's message pass one the
controller itself raised and worded for the operator — the secret-catalog one naming what the
deployment could not read, and the upgrade roll's
[cause summary](../../../controller/docs/lifecycle/upgrade-roll-failures.md), which reduces a
Kubernetes `ApiException` to its status, its reason and the `Status` body's own `message` — the API
server's words for the operator, never the transport dump around them — and gives anything else no
text at all.

That discipline is per producer, not a property of the channel. So this page is not an all-clear for
the card — it is the bot's half of a bound the controller holds.
