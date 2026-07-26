# kc session attach

`kc session attach <name>` is the **non-interactive** mode the VS Code session-restore
extension's terminals run to reopen a session panel (D095, see [../vscode-extension.md](../vscode-extension.md)).
It attaches the current process to the exactly-named live tmux session — and **never creates one**
(`internal/sessioncli/attach.go`). There is deliberately no create/start seam: attach only ever
attaches a session the liveness check reports alive, so it can't race the worker's restore-all.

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
- **1** — any other failure (tmux not on PATH, exec failure).
