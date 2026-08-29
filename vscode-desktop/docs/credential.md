# The credential, and how a machine gets one

The extension talks to the controller as a named client bearing one opaque credential. It mints
nothing: the controller's client-credential surface is the server side, and this is the client half.

## One credential, held locally

The credential lives in VS Code's `SecretStorage` and nowhere else. It is read **once** at
activation and held for the window's lifetime; `SecretStorage` is the only place it is written.
Nothing subscribes to storage change events, so a credential stored in one window reaches another
open window at that window's next reload.

Activation's read is a **gate, not a background write**: the constructor starts it as a promise and
every path that needs the credential — the first call, the stream dial, entering a credential,
clearing one — waits on it. Without that, a command completing inside the read's window would be
undone when the read landed.

Authorization is flat: a named client is unrestricted on every operator-guarded controller route,
so a credential on a laptop is an unrestricted one.

## Four call outcomes

`lib/controller.ts` is this extension's own client — nothing is shared with the in-pod extension's.
Every call resolves to one of four outcomes; nothing throws and nothing logs.

| | |
| --- | --- |
| `ok` | the decoded body |
| `problem` | the controller's problem document — its slug, and the whole document |
| `unauthenticated` | a `401`, taken **before** the body is parsed |
| `failed` | a named transport or decode cause |

`unauthenticated` is its own arm rather than a kind of `problem` because a refusal is the same
state whether the controller answered with its problem document or something in front of it
answered with HTML.

**Which answers judge the credential is a pure function.** A transport failure judges nothing and
leaves the state standing; every answer that arrived judges it. `ControllerAccess` in
`extension.ts` is the one place that reads it, so every call — including the stream dial and the
seed fetch — inherits the same `401` → first-run rule by going through it.

The base URL is **normalised** — trailing slashes and surrounding space come off — deliberately
unlike the in-pod client's verbatim origin, because this one is operator-typed.

## The state the panel renders off

`kubecoderDesktop.credentialState` is a context key published with `setContext` from activation and
on every change. Its three values are `none`, `refused` and `ready`.

The first-run surface is `viewsWelcome` on the environment view, gated on that key. VS Code renders
welcome contents only for a view with **no children**, which binds the tree: while the state is not
`ready` the fleet is dropped and the view holds no rows, or the welcome contents would never
appear.

Both non-`ready` states offer the same two buttons — **Enroll This Machine** above **Enter a
Credential** — over copy that differs: one says this machine holds no credential yet, the other
says the controller refused the one it holds and that enrolling again replaces the record.

## The two palette commands

- **`kubecoderDesktop.enterCredential`** — a masked input box that survives a focus change and
  trims what is pasted. Entering probes once with `GET /environments`: a problem or a transport
  failure is reported to the operator who pressed it; a refusal is reported only by the panel's
  state, which is already the answer.
- **`kubecoderDesktop.clearCredential`** — hidden from the palette while nothing is held.

Enrolling, by contrast, carries no palette gate: both routes behind it are unauthenticated, so it
works whether this machine holds nothing, holds a refused credential, or is replacing a working
one.

## Enrolling this machine

A machine holding no credential cannot mint one — the mint route is operator-guarded — so it posts
an **open request** naming itself, the controller parks it and announces it, and the operator
approves it in Telegram after comparing a verification code. That comparison is what binds the
credential to the machine in front of them.

`lib/enrollment.ts` is the flow:

1. Ask for a name for this machine, seeded from the host's own name shaped to the controller's
   rule (trimmed lowercase, at most 40 characters, `[a-z0-9][a-z0-9._-]*`). Nothing is refused
   locally — the controller validates, and a refusal is relayed.
2. `POST /clients/enrollments` → a ticket carrying the request id, the verification code and the
   name the request was parked under, which may differ from what was typed because the controller
   normalises it.
3. Poll `GET /clients/enrollments/{requestId}` — first read issued at once rather than after a
   gap, then every 2 s, up to 180 times.
4. Store the credential the approval carries.

**These two calls are the only ones this client makes with no bearer.** The request builder sets
the header off the credential's presence and both routes are addressed by the base URL alone, so a
bearer this machine cannot have cannot be sent. The origin is read from the setting directly, since
the full config read would report the very absence the flow exists to end.

The four poll answers each have their own recovery:

| | |
| --- | --- |
| `pending` | nobody has answered yet — keep waiting |
| `approved` | the credential, on this one response, burned as it is read |
| `denied` | the operator refused; the request stands until its TTL |
| `gone` | expired, already collected, or never held |

**`gone` is start over, never a denial.** It is one answer for several histories, including an
approval that landed in the last seconds of the request's TTL, which the controller does not
extend. A denial is the one answer that says the operator said no.

The **verification code rides the progress notification's own line**, written when the request
parks and left standing for the whole wait: the operator is comparing it against Telegram, so it
must not self-dismiss. The notification is cancellable, and a cancelled wait leaves the parked
request standing — no route un-parks one — and says nothing, because the operator knows what they
did.

The poll budget (360 s) deliberately outlasts the request's own 300 s TTL, so a flow nobody answers
ends on the controller's `gone` rather than on a local timeout; the budget only catches a controller
that answers `pending` forever.
