# Opening an environment, and knowing which one this window is

Two halves of one mechanism: reaching a remote URI, and resolving the environment this window is
already attached to.

## Two pairs of buttons, one per transport

A row can carry up to four open buttons: an **arrow** that opens the environment in this window and
a **window-with-plus** that opens it in a new one, once for SSH and once for the tunnel. Both pairs
wear the same two icons, SSH first; their **titles** are what tell buttons 1 and 3 apart, which is
what the row's tooltips read. The four-button row is the rare one — one transport configured at a
time is the expectation — so the layout is not optimised around it.

A pair is present iff **all** of these hold, and its absence is silent:

- the environment's `status` is **`running`**, which is the whole of the status gate and takes both
  pairs off together. It puts the open buttons on the same footing as create-session and the Samba
  folder beside them (D232). It is not a claim that every other status is a row without a pod — an
  errored environment may still have one up, which is what the slot's Kill is for
  ([row-actions.md](row-actions.md)) — it is that `running` is the only status this extension offers
  to open a window on.
- the deployment **composes** that transport. `capabilities.sshd.enabled` and
  `capabilities.codeTunnel.enabled` mirror the controller's own config, so they are identical on
  every environment in a snapshot, and this gate takes a pair off **fleet-wide**, never per row.
- for SSH, the environment is reached at a host: `endpoints.host` is not `null`, since that is what the
  link names. The tunnel reaches an environment through its own relay and needs none.
- the corresponding visibility **setting** is on — `kubecoderDesktop.showSshActions`,
  `kubecoderDesktop.showTunnelActions`, both `application`-scoped and defaulting to true, read at
  render so an unset one is on. An untouched install therefore shows exactly what is configured.
  An edit fires a configuration-change event that re-renders the tree, since nothing on the stream
  announces one.
- and this window is not already attached to that environment over that same transport, which takes
  the **whole pair** — arrow and new-window button both.

**Transport liveness gates nothing here.** `sshd.state` and `codeTunnel.state` are what the buttons
*act on*: a down sshd gives a press that says so, and a tunnel that is not `active` gives a press
that starts one. Hiding a button because a transport is merely down would make the row flicker as
environments come and go.

## Read the redirect; do not follow it

`GET /environments/{envId}/ssh/open` and `GET /environments/{envId}/tunnel/open` are unauthenticated
and answer `307` with the transport's deep link in `Location`. The extension reads that header
**without following it**.

Following it could only ever serve the new-window half of each pair: both deep links carry
`windowId=_blank`, which forces a new window. Which window the folder lands in is the caller's
`forceNewWindow` flag instead — one code path, one flag, all four buttons, and no window-reuse
check of any kind.

The rewrite is two moves and nothing else: the `vscode://vscode-remote/` handler prefix becomes the
`vscode-remote://` scheme, and the query goes. The deep link's path is deliberately **relative**, so
splitting on the first `/` past the authority is what restores its leading slash. Anything not in
that shape is not one of the two links and there is nothing to open.

**The URI is never composed locally.** The SSH user is a worker constant, the tunnel name is
controller-minted and on no surface-① field, and the launch path names a `.code-workspace` *file*
rather than the folder when exactly one sits in the project root — an in-pod filesystem scan no
client can reproduce. The redirect is the only source that is right in every case. Reading it is
also why `lib/controller.ts` splits its request path into a send and a decoder: this route decodes a
**header** rather than a body.

Both routes answer a **bare `404`** when the transport is down, deliberately indistinguishable from
an unknown environment — so the press reports both readings rather than guessing one.

## The tunnel pair carries the flow; the row does not show it

Where `codeTunnel.state` is already `active`, the tunnel button opens with no call and no
notification at all. Every other state — `inactive`, `starting`, a login never done, and an
environment whose status carries no tunnel at all — runs the start first, behind a cancellable
progress notification. The SSH pair just opens. The asymmetry lives behind the buttons: both pairs
read as *open this environment here / in a new window*.

Only the contract's two **transient** states are waited on. `starting` and `login_required` poll;
`inactive`, and any answer carrying neither, is a tunnel that is not up and ends the flow at once —
waiting out an undeclared state is waiting on nothing.

`login_required` surfaces the **device login**: the verification URI, the user code and, where the
status carries one, how long the code has left. Three rules on it:

- **Once per code.** `login_required` repeats on every poll; a code that *changed* is a new login
  and is surfaced again.
- **The message names no environment.** The sign-in is one for the whole fleet, and a per-environment
  reading would invite a login per environment.
- **The verification page is opened for the operator** on top of the message, which still carries
  the code, the URI and the expiry — so a desktop that opens no browser is left with everything.
  The message self-dismisses; the **progress line repeats the code and the URI** for as long as the
  wait runs, so the operator back from the browser reads the code off the notification that stayed.

The wait is bounded by a poll **count** rather than a clock — 1 s × 300 — so an injected sleep makes
the whole machine deterministic under test. Cancellation is read on both sides of the gap and the
default sleep races the cancellation token, so a cancel ends the notification now. A cancelled flow
says nothing and **stops nothing**: there is no stop-tunnel control, matching the bot.

None of this reaches the manifest: no new command, no new token, and nothing on the row says the
flow exists.

## Which environment this window is attached to

Resolved from the **workspace folder's authority**, not from the remote name. The remote name
carries the remote's *kind* only — `ssh-remote`, `tunnel` — and names no environment, so a marker
keyed on it lands on the wrong row of any fleet with two environments open. The authority is on the
URI: `ssh-remote+ubuntu@<host>` or `tunnel+<name>`, and a UI extension can read it because the
workspace is shared across the window's two extension hosts.

- **SSH matches directly** against `endpoints.host` on the snapshot, user stripped and
  case-insensitively, since DNS is. An environment without a host is no match.
- **The tunnel has no surface-① counterpart**, so a `tunnel+` window probes each environment whose
  `codeTunnel.state` is `active` through the same `307`-`Location` read the open buttons perform, at
  most once each. A probe that **answered** is remembered; one that failed is not.
- **No folder open, or an authority matching no environment, means not attached.** That is the right
  answer, not a fallback.

**One resolution, computed once and shared.** The marker, the open pair the attached row drops and
the session attach all read the same answer, through one accessor that maps an env-id to the
transport this window is attached to it over.

## The marker

`RowDecorations`, the provider that also mutes session rows
([environment-rows.md](environment-rows.md)), returns a `●` badge and `charts.blue` for the one row
whose synthetic `resourceUri` names the attached environment (`●M` where a client manages it,
[environment-rows.md](environment-rows.md#the-managed-badge)) — the same mechanism git tints Explorer
rows with, so it reads as native. Settling the attachment re-decorates that row and re-renders the
tree, once. Only the environment half is ever re-decorated; the session half is a constant.

On that row, the **whole pair for the transport this window is actually attached over** comes off:
the arrow would open the folder the window already holds, and the new-window button asks the host
for that same folder again — neither reaches anything this window does not have. The other
transport's pair reaches the same environment on a different authority, which is neither, so it
stays.
