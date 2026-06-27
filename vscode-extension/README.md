# KubeCoder Session Restore

A small VS Code **workspace** extension that reopens one terminal panel per live KubeCoder
session on VS Code startup and re-attaches it.

## What it does

When VS Code starts inside a KubeCoder env pod, the extension:

1. Reads the live session list from the worker's localhost surface
   `GET http://127.0.0.1:44556/local/sessions` and keeps only `running` sessions.
2. Scopes them to the open workspace folders — a session is opened when its recorded `cwd`
   is equal to, or nested under, an opened folder (longest match wins). With no workspace
   folders open, every running session is opened.
3. Opens one terminal panel per session, named after the session, with the session's `cwd`
   as the working directory and the **sparkle** icon, then runs `worker session attach <name>`.
4. Reveals every panel; only the first (numeric-aware name order) takes focus.

It is idempotent: a session that already has an open terminal of that name is skipped, so
re-running it — including the startup activation re-firing on a manual window reload — does
not double-open panels. The command **"KubeCoder: Restore Session Terminals"**
(`kubecoder.restoreSessions`) re-runs the restore on demand.

Every read-failure mode (connection refused, timeout, non-200, invalid JSON, missing/empty
session list) resolves to "open nothing, never throw on activation". Malformed entries are
skipped one by one.

It does **not** recreate sessions — the worker already does (`RestoreAll`, D069). This
extension only reopens panels and re-attaches. It reads only the unauthenticated localhost
surface (D071); it sends no token and injects no environment variables into the terminal.

## Build

```bash
npm ci          # install the two devDependencies from the committed lockfile
npm test        # run the unit tests (node --test)
npm run package # produce kubecoder-session-restore-<version>.vsix (vsce package)
```

## Provisioning

The build packages this directory into a `.vsix`. The worker embeds that artifact (Go
embed), writes it to a stable on-disk path at bring-up, and installs it on every
`code tunnel` start via `--install-extension` — so a reconnecting VS Code window already has
it. (The worker-side wiring is tracked separately in slice 034.)

## References

- Slice: `../KubeCoderSpecs/slices/034_vscode_session_restore_extension/`
- Design doc: `../KubeCoderSpecs/handovers/design_session_terminal_restore_extension.md`

## License

MIT — see [LICENSE](LICENSE).
