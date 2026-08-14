# Transport — where a session opens

Which form of `kc session` ran decides *what* happens to a session; **transport** decides *where it
opens* (D103). The two are orthogonal: `--attach` and `--no-attach` combine with bare, `--new` and
`--ui` alike.

Transport is **orthogonal** to which form ran: `--attach` / `--no-attach` combine with bare, `--new`
and `--ui` alike, and both a create and an open-existing end in the same tail.

By default the CLI **signals** the extension rather than attaching in the calling terminal: on create
it emits the open-session signal (via the localhost create route), on opening an existing session it
hits `POST /local/sessions/{name}/open` (see
[../api/localhost-subpath.md](../api/localhost-subpath.md)). If the signal is **deliverable** it
prints a short confirmation (`Opening session "<name>" in VS Code…`) and
exits 0 without attaching; if **not** deliverable it falls back to attaching in the calling terminal
— **when there is a terminal to attach in**. With
none, there is nothing to fall back into, so it prints and exits 0 instead (above).

**Deliverable means "some connected subscriber would ACCEPT this signal"** (D143), not "a subscriber
is connected". Both routes carry the **originating VS Code window id** — read once per invocation from
`KUBECODER_VSCODE_WINDOW_ID` into `Deps.VSCodeWindowId` (the `Pwd` constructor-observation
precedent), so one read serves both — and a subscriber declares the window it speaks for when it
subscribes. A subscriber accepts iff the signal carries no window id, or the subscriber declared
none, or the two are equal; the worker counts only those. See
[the deliverability rule](../api/localhost-subpath.md#deliverability-is-routing-aware-d143).

There are **two** ways a signal is not deliverable:

1. **nothing is subscribed** — a bare pod shell with no extension. Still works: the fallback attaches.
2. **subscribers are connected and none accepts** — the calling terminal carries a window id no live
   window declared. The ordinary way in is a **window reload**: terminals restored across one keep
   the previous activation's `KUBECODER_VSCODE_WINDOW_ID`.

- `--attach` forces an in-place attach, regardless of subscriber and with no confirmation, and
  suppresses the emit (no double-open) — **unless** the invocation carries a VS Code launch id. It
  **needs a terminal**: without one it is a loud non-zero refusal naming what to drop, on the `--ui`
  precedent — the operator asked for the attach by name, so it is not silently degraded into
  something else.

  The launch id is `KUBECODER_VSCODE_LAUNCH_ID`, read once per invocation into `Deps.VSCodeLaunchId`
  on the window id's precedent and threaded onto every emitting route beside it; only the `--attach`
  arms branch on its presence. When it is set, the panel being attached in **is** a panel the
  extension opened, and the signal is the only way it learns which session the picker landed on
  ([vscode-extension/docs/launch-id-channel.md](../../../vscode-extension/docs/launch-id-channel.md)),
  so both of the picker's outcomes emit and the deliverability the emit reports goes unread. Only the
  extension sets the variable, so an operator's own `kc session --attach` emits nothing at all. The
  emit is **best-effort on both arms**: creating already calls the daemon, while opening an existing
  session makes no daemon call otherwise and has to acquire one that can fail (a stale name from the
  picker's Reconnect tab is a 404). A failed emit is ignored and the attach proceeds, so an attach
  never fails for carrying a launch id; the whole cost of a failure is that the extension does not
  learn that session's name.

  Because that is the whole cost, the open-existing emit is the one call on this surface that
  **declines the shared client's 10 s total**: it rides a second `localclient` of its own,
  `Deps.EmitClient`, bound at **300 ms** — the same figure and the same reasoning as shell
  completion's ([../cli-tree.md](../cli-tree.md)). A daemon that accepts the connection and then
  never answers therefore costs the attach 300 ms, on a route whose only daemon call this is: the
  shared client would stall the tmux attach for 10 s. Every other call keeps the 10 s client, and
  deliberately: `List` and `Cwds` decide whether the picker runs at all, `Start` creates the very
  session being attached, and the auto/`--no-attach` open-existing's deliverability picks the
  transport — failing any of those fast would turn a merely busy daemon into a failed command.
- `--no-attach` still emits but **never** falls back to an in-place attach: deliverable → the
  confirmation; not deliverable → a **distinct honest line** (never the false "Opening…" line, never
  silent). That line **branches on the window id `kc` itself sent**, because that is the only
  discriminator it holds — the worker returns one deliverability bool and no cause, and none of the
  carriers (`StartResponse`, `OpenResponse`, both `Client` methods, `finishSignalPath`) widens to add
  one:
  - **no window id sent** → every subscriber would have accepted, so not-deliverable is *certainly*
    cause (1). The line says outright that no VS Code window is listening and to re-run `kc session`.
  - **a window id sent** → causes (1) and (2) are indistinguishable locally. The line does **not**
    claim nothing is listening, and its remedy is not "re-run here" — this terminal's environment
    still carries the same id, so that reproduces the outcome. It points at a fresh terminal in the
    wanted window, or `kc session attach <name>`, which works under either cause.

  The **no-terminal** line (the auto path with nowhere to attach) branches the same way for the same
  reason; its `kc session attach` remedy already held under both causes, so only the claim changes.
- The two are **mutually exclusive** (both set is a cobra usage error: the `Error:` line plus the
  usage block on stderr, exit 2). They live on `session`; `session attach` carries neither.

**No path calls the tmux-attach seam without a terminal, and the check is always a *pre*-check.** The
production seam replaces the process image (`syscall.Exec`), so attaching without a terminal is not a
failure this process can catch and report: the exec *succeeds*, tmux starts, and it is tmux — after
the CLI's image is gone — that discovers the missing terminal, emits its own
`open terminal failed: not a terminal` and owns the exit code. Nothing downstream of the seam can
recover that. So every no-terminal rule is decided ahead of it: `--attach` refuses in `Connect`,
before the routing and before any create; the auto fallback tests for a terminal in the shared tail;
and `kc session attach <name>`, which reaches the same seam from outside this surface, refuses on its
own check ([attach.md](attach.md)). Refusing `--attach` **up front** rather than where the attach
happens is what keeps it from
exiting non-zero having already created a session — the same false-failure-with-a-side-effect the
auto path's rule removes. The picker's own attach paths need no rule of their own: the program is
never constructed without a terminal, so everything reachable through it already has one.
