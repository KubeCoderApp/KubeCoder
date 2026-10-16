# Synchronous refusals

How the bot tells the operator that the controller said no. This is the *synchronous* path — a
`problem+json` body returned by the call the operator just triggered. A problem reported later, on the
env snapshot, is the issues channel instead ([env-card.md](env-card.md)).

## The shape

A refusal is a **banner over the view the operator acted from**, never a message of its own
(D286, [../runtime/live-message.md](../runtime/live-message.md)). `render.with_banner` sets it above
the view's content in a quote block and keeps the view's buttons, so retry and `« Back` work from
where the operator was. The view renders as the bot last wrote it (`Live.rendered`, kept
banner-free): nothing here calls the controller, which has just refused.

Where it lands follows how the operator acted (`handlers._banner`):

- **A tap on the live message** — the banner is edited into it in place.
- **Anything the operator sent** — a typed line, a bar press, a command — the live view is sent again
  below it under the banner, and the message it replaces is deleted.
- **A tap on a message that is not live** — that message is edited, its content taken from the copy
  Telegram hands back with the tap, and it stays out of the live record.
- **Home** renders under the banner where the view's content is not known, or the view is a create or
  rename screen whose flow has ended, whose controls would answer nothing.

A banner already there is replaced, never stacked, and the next render of the live message —
another tap, a send, a stream repaint — is drawn without it. No view opens with a quote block, which
is what lets `render.without_banner` find the banner on a message Telegram hands back. A refused
typed search or rename lands as the table in [typed-input.md](typed-input.md) says.

**An alert's button is the other place a refusal lands.** A refused `Clean up`, `Approve` or `Deny`
banners the tapped alert above its own content, rebuilt from the message Telegram hands back with the
tap, buttons kept (`_banner_alert`): an enrollment alert's content exists nowhere else the bot can
reach. An alert whose content Telegram withholds — a message it deems too old — is left as it is,
and the refusal is logged.

Everything reaching this path arrives as a `ControllerError` carrying a parsed `Problem` — an
admission `409`, a namespace `403`, a validation `422`, a `5xx`, or the synthesised
`controller-unreachable` for a transport failure
([../runtime/controller-client.md](../runtime/controller-client.md)). Handlers catch it and hand it
to `_refuse` — the rename flow to `_rename_refused` first; anything that escapes them hits the
last-resort error handler, which sets a generic `Something went wrong` banner the same way, onto the
alert for an alert's button ([../runtime/handler-topology.md](../runtime/handler-topology.md)). A tap
whose stash has gone is not a refusal: it lands on the env list under the `That view expired` banner
([../runtime/callback-data.md](../runtime/callback-data.md)).

The default copy is the problem's **title** followed by its **detail**. Every problem type's detail is
curated operator-facing text, so it renders verbatim — with three exceptions.

## The three special cases

- **`admission-blocked`** appends a concrete `Node X is at capacity (running/cap).` line when the
  problem carries `node`, `runningEnvironments` and `maxEnvironments`, with the capacity view's
  clauses after the figures, each while its extension is above 0 — `(9/8, 1 on a timer overflow
  slot)` for `overflowEnvironments`, `(5/5, +2 exempt)` for `exemptEnvironments`, `(10/8, 2 on timer
  overflow slots, +2 exempt)` for both; an extension the problem lacks adds no clause — and always
  appends `Stop or delete an env, then try again.` The gate's other refusal — a target node with no
  cap entry at all — carries `node` alone
  ([admission.md](../../../controller/docs/lifecycle/admission.md)), so it degrades to title plus
  detail, and the detail is what has to carry the meaning.
- **`name-conflict`** appends `That name is already used by another environment — try a different
  one.` Because it is a try-again situation, the rename flow **stays in its capture state**: the
  prompt is shown again under the banner and the operator's next typed name is a retry, with no need
  to re-tap Rename. It is distinct from the generic `409 conflict` the controller returns while an
  env is deleting, and every other rename refusal ends the capture — see
  [typed-input.md](typed-input.md) for where it lands then.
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
