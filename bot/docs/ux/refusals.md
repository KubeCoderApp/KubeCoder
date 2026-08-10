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
  problem carries all three extension fields, and always appends `Stop or delete an env, then try
  again.` The gate's other refusal — a target node with no cap entry at all — carries `node` alone
  ([admission.md](../../../controller/docs/lifecycle/admission.md)), so it degrades to title plus
  detail, and the detail is what has to carry the meaning.
- **`name-conflict`** appends `That name is already used by another environment — try a different
  one.` Because it is a try-again situation, the rename flow **stays in its capture state**: the
  prompt is left live and the operator's next typed name is a retry, with no need to re-tap Rename.
  It is distinct from the generic `409 conflict` the controller returns while an env is deleting, and
  every other rename refusal ends the capture — see [typed-input.md](typed-input.md) for what happens
  to the prompt then.
- **`internal`** is the one type whose `detail` is **never rendered**. Every other detail is copy
  written for the operator; `internal` is what the controller raises when something broke *inside* it,
  and the detail describes that failure — an upstream client's error repr, say — not anything the
  operator can act on. So an `internal` refusal shows the controller's title plus the generic retry
  line. The suppression is keyed on the **type**, not on the shape of the text, so it holds for
  whatever an `internal` problem carries next; a type with no case keeps rendering its detail.

## The one refusal that is not a refusal

A sync `409` whose problem **type slug** is `restart-required` is intercepted before `_refuse` and
raised as the three-choice needs-restart dialog ([confirmations.md](confirmations.md)) — it is a choice
to make, not an error to read. The branch is on the slug, never on the status, so every other 409 from
a sync still refuses normally.

## The bound of the `internal` guarantee — the other path

The suppression above is a property of **this path only**. The env card prints whatever the
snapshot's `issues` carry, clamped but otherwise verbatim, so what protects it is the producers'
own discipline rather than anything the bot does: a recorded `detail` is
[curated operator prose or nothing](../../../controller/docs/state/issues-channel.md): the bring-up
and teardown catch-all arms, whose exception is an httpx/Kubernetes repr, record a title alone and
leave that text to the log, while the arm that does carry a detail passes the message of an exception
the controller itself raises and words for the operator — the secret-catalog one naming what the
deployment could not read.

That discipline is per producer, not a property of the channel, and one producer still embeds what it
caught: the [upgrade roll](../../../controller/docs/lifecycle/upgrade-roll-failures.md) reduces a
Kubernetes `ApiException` to its status and reason but collapses anything else to its own `str()`,
capped. So this page is not an all-clear for the card — it is the bot's half of a bound the controller
holds.
