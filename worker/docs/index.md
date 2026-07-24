# Worker documentation index

Topic-area documentation for the KubeCoder worker (a static Go binary). This file is a pure fan-out:
one line per topic doc. Cross-cutting and system-level design lives in the root
[`docs/`](../../docs/index.md); read the entry for the area you're working in.

## Foundations

- [startup-and-lifecycle.md](startup-and-lifecycle.md) — what the worker does on boot, the background
  goroutines, the three listeners, and the SIGTERM graceful-shutdown order (no preStop).
- [binary-modes.md](binary-modes.md) — argv[0]-basename mode select (worker → daemon, kc → the connect/exec
  CLI, cexec → cexec), the `kc` cobra tree (session[--new|--ui]·attach·list·create-headless·send·
  interrupt·status·end / env / cexec), the help model + exit-code convention, the cexec symlink form,
  packaging, and no-tasks-file.
- [config-input.md](config-input.md) — the declarative input contract: the strict `env.json` decode +
  the pod-env overlay; the worker fetches nothing.
- [cwd-resolution.md](cwd-resolution.md) — the single absolute-verbatim-else-join cwd rule at both
  seams, and the missing-dir launch fallback.
- [contracts.md](contracts.md) — the generated `internal/contracts` projection (never hand-edit) and
  the worker's own in-process structs.
- [cexec.md](cexec.md) — exec into a sibling tool container via the k8s API; the grammar, cwd mirror,
  the env mirror (ambient minus `KUBECODER_*` minus a denylist), the per-tool login shell +
  skip-parity, and the on-connect preflight.
- [project.md](project.md) — the pure-local `kc project` build/test/lint/setup runner over
  `.kubecoder/project.yaml`; the manifest + hand-written Go mirror, fail-fast terse output, `--project`
  selection, and the config.yaml↔project.yaml boundary.
- [vscode-extension.md](vscode-extension.md) — shipping the session-restore extension as an image
  file, resolving it relative to the executable, and `--install-extension`-ing it to reopen session panels.

## HTTP surfaces (`api/`)

- [api/surface-3.md](api/surface-3.md) — the control API (surface ③): the route inventory and the
  thin-route→capability conventions.
- [api/auth.md](api/auth.md) — the per-env bearer-token check (constant-time); the localhost listeners
  carry none.
- [api/problem-json.md](api/problem-json.md) — RFC 9457 errors and the five worker slugs
  (401/404/409 not-found·session-busy·capability-unavailable/500).
- [api/localhost-subpath.md](api/localhost-subpath.md) — the unauthenticated `127.0.0.1:44556` session
  sub-path (off-pod exclusion, not co-pod isolation), the cwd-carrying start, and the SessionStart-hook report route.
- [api/notifications.md](api/notifications.md) — the SSE stream the controller subscribes to, the
  best-effort hub, and the `status-changed` poke fired from each `/status` producer's sole state-writer
  (session/tunnel/setup), no longer setup-only.
- [api/mcp-server.md](api/mcp-server.md) — the loopback MCP server, its two forward-only tools, and the
  calling-session header.

## Setup (`setup/`)

- [setup/state-machine.md](setup/state-machine.md) — the ordered gating steps that drive `/readyz`.
- [setup/advisory.md](setup/advisory.md) — the advisory apt + `setup:` phase that never gates readiness.
- [setup/github-auth.md](setup/github-auth.md) — git identity + the token-gated credential store.
- [setup/claude-launch.md](setup/claude-launch.md) — unattended-launch config, the SessionStart hook
  that POSTs a started-session report, the resume→survival→fresh launch dance, and the optimistic
  create path (D157).
- [setup/claude-md-template.md](setup/claude-md-template.md) — the single embedded CLAUDE.md template
  and its byte-stable goldens.
- [setup/claude-json-write-discipline.md](setup/claude-json-write-discipline.md) — the locked-atomic
  merge-preserving `~/.claude.json` writes that interoperate with Claude Code's directory lock (D138).

## Sessions (`sessions/`)

- [sessions/registry-and-tmux.md](sessions/registry-and-tmux.md) — the runtime-state registry under the
  private state dir, the hook-report fold, naming, the manager primitives, and exact-match tmux targeting.
- [sessions/headless-engine.md](sessions/headless-engine.md) — the headless (programmatic) `claude`
  session kind: the queue-less status machine, the replayable on-disk condensed log + offset response
  stream, the R-047 reader, the 1h reaper, pod-restart non-survival + boot sweep, and the single
  cross-kind name authority (D149/D150).
- [sessions/status-machine.md](sessions/status-machine.md) — the running/was-running machine: the
  SIGTERM flip and the reaper's in-lock re-check.
- [sessions/connect-cli.md](sessions/connect-cli.md) — the one interactive `kc session` verb (bare /
  `--new` / `--ui`), the two-tab `New | Reconnect` Bubble Tea picker and its frame budget, `--cwd`,
  `kc session list`, real-terminal TTY detection + the no-TTY create rule, and hiding
  already-attached / headless sessions.
- [sessions/headless-cli.md](sessions/headless-cli.md) — the `kc session` headless-drive verbs
  (create-headless / send / interrupt / status / end): the synchronous `send` I/O contract, the M-R3
  dedicated-streaming-client invariant, the `status` render, and the shared exit-code map.
- [sessions/attach.md](sessions/attach.md) — the non-interactive `kc session attach <name>` mode the
  extension runs (poll-then-attach, never creates).
- [sessions/launch-cwd-discovery.md](sessions/launch-cwd-discovery.md) — discovering tracked-`CLAUDE.md`
  launch-cwd candidates across the configured repos, the per-folder HEAD-keyed cache, and the two
  candidate endpoints.

## Capabilities (`capabilities/`)

- [capabilities/claude-code.md](capabilities/claude-code.md) — the read-only claude-code status
  derivation.
- [capabilities/code-tunnel.md](capabilities/code-tunnel.md) — the `code tunnel` state machine, the
  deep-link URL, shared-auth/per-env-id, and server retention.

## Process docs

- [code-style.md](code-style.md) — Go formatting/vet, package layout, types, error handling, logging.
- [testing.md](testing.md) — the seam-and-fake test model, `httptest` for the API, and what "covered"
  means.

## Maintaining this index

Add a one-line entry when a topic doc is added; keep this a pure fan-out (descriptions only). When a
convention changes, update its topic doc, not this index. The set is built and swept per the
[documentation model](../../docs/documentation-model.md).
