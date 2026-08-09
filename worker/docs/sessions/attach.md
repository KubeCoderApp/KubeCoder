# kc session attach

`kc session attach <name>` is the **non-interactive** mode the VS Code session-restore
extension's terminals run to reopen a session panel (D095, see [../vscode-extension.md](../vscode-extension.md)).
It attaches the current process to the exactly-named live tmux session — and **never creates one**
(`internal/sessioncli/attach.go`). There is deliberately no create/start seam: attach only ever
attaches a session the liveness check reports alive, so it can't race the worker's restore-all.

## It needs a terminal

There has to be a terminal to attach *in*, and without one the mode **refuses** rather than exec'ing:
one `kc`-owned stderr line naming the session it left untouched, and exit 1. Like every other
no-terminal rule in this surface it is a **pre**-check, for the reason
[open-transport.md](open-transport.md) states once — the attach seam replaces the process image, so
nothing downstream of it can report anything. Nothing is exec'd, so a refusal leaves the session
exactly as it found it.

The refusal sits **after** the liveness verdict, and that placement is what keeps the exit map below
unchanged: with no terminal, a name no live session carries still reports the more specific "never
appeared" and exits 3. The terminal test is the CLI's one real-terminal check (`term.IsTerminal`),
shared with `kc session` rather than a second idiom ([connect-cli.md](connect-cli.md)).

The extension's own panels never meet the refusal: a VS Code terminal panel is a tty.

## Poll-then-attach

When the extension's terminal runs at reconnect time, the named session may not be live yet — a slow
`--resume` mid-flight, or restore-all still bringing it back. So attach **polls** liveness across a
bounded **10s / 0.25s** window (deliberately more generous than the 3s launch settle, to cover a slow
resume) and attaches the instant the session appears. It reuses the exact-match tmux target
(`session.TmuxTarget`, the `=name` form) so it never crosses a name that extends it.

## Exit codes

- **0** — attached (in production `exec` replaces the process image, so this isn't reached; tests use
  a recording seam).
- **2** — wrong positional count (a usage error). This one is **`Attach`'s own** check, not cobra's:
  `attach` deliberately carries no `Args` validator, so it prints its own one-line message to stderr and
  **no usage block** (unlike a bad *flag* on `attach`, which is cobra's rejection and does print the
  usage block — see [../cli-exit-codes.md](../cli-exit-codes.md#no-rejection-is-ever-silent)).
- **3** — the session never appeared within the window.
- **1** — any other failure (no terminal to attach in, tmux not on PATH, exec failure).
