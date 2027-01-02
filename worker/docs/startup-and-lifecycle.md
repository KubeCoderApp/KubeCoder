# Startup & lifecycle

What the daemon does on boot, what runs in the background, and how it shuts down. The worker is the
in-pod agent — one per env pod — that sets the environment up and serves surface ③ to the controller.
Its job is narrow: wire GitHub auth, render Claude's config, launch or resume Claude in tmux, run
the VS Code tunnel on request (D033), run the env's [web editor](capabilities/editor.md) in every
pod, supervise the env's [sshd](capabilities/sshd.md) where the deployment composes it, end the
[HTTPS of its ports](capabilities/https.md) where the deployment has no HTTPS proxy, and keep the
shipped VS Code extension installed in whatever Remote server or editor release turns up
([vscode-extension.md](vscode-extension.md)). The controller clones the repos and delivers config
declaratively, so the worker never clones (D045), and the **serve path originates no controller call**
(D002) — the CLI modes that do are a separate arm of the binary
([cli-tree.md](cli-tree.md)).

## The wiring chain

`run()` builds the runtime in a fixed order:

1. `config.Load` reads the input ([config-input.md](config-input.md)).
2. `establishEnvName` writes or removes `/run/kubecoder/env-name` — non-fatal, on **every** startup
   since `/run` is per-pod, and deliberately **not** a gating step.
3. `establishMachineSettings` links the VS Code Remote server's Machine `settings.json` onto the
   fleet-shared file ([vscode-machine-settings.md](vscode-machine-settings.md)) — the same shape as
   the step above, and for the same reason: per-pod state, every env pod, non-fatal, not a gating
   step.
4. `pruneVscodeStores` prunes the env's three VS Code server stores
   ([vscode-server-stores.md](vscode-server-stores.md)) — non-fatal like the two steps above, and
   synchronous here because sshd, the editor, the setup chain and the extension installer all start
   below.
5. The session `ReportHolder` and the cross-kind `NameAuthority` are created **once** and threaded into
   every consumer that needs them — the holder into the session manager, the authority into the
   manager, the headless engine and the drive coordinator. One instance each is what makes them
   authoritative.
6. `headless.SweepLogs()` clears orphaned headless logs, best-effort, before the engine exists — a
   failed sweep warns and never gates startup.
7. The session manager, the headless engine, the code-tunnel capability and the launch-cwd
   discoverer are constructed and tied together by `runtime.New`, with the drive coordinator, the
   project service and the sshd, editor and https capabilities injected after. The manager's title memo is
   seeded from the registry's own rows the moment it exists, before anything can pull `/status`
   ([sessions/session-title.md](sessions/session-title.md)).
8. **Two hubs** are created, deliberately distinct: the notification hub and the open-session hub
   ([api/notifications.md](api/notifications.md)).
9. One shared payload-less `status-changed` closure is built and injected into the eight `/status`
   producers that already exist — the session registry writer, the tunnel status setters, the sshd
   status setter, the editor's status setter, the https capability, the advisory setup-status holder,
   the headless engine and the environment-use monitor ([env-use.md](env-use.md)), which is built over
   the viewer claim table, the sshd capability and both session kinds, and takes sshd's login signal.
   It is also stored on the runtime itself as `Runtime.StatusSignal`, so the localhost turn-boundary
   route can fire it on the boundaries where its own fold wrote nothing and the registry writer
   therefore did not ([api/notifications.md](api/notifications.md)); like `Drive`, `Projects` and
   `Sshd` that is a public field set after construction, defaulted to a no-op by `runtime.New` so no
   route can call nil. The sshd, editor and https capabilities are constructed here too and injected
   onto the runtime as public fields, so `runtime.New`'s signature stays stable.
10. `setup.BuildSteps` derives the ordered gating steps and seeds the state from their names
    ([setup/state-machine.md](setup/state-machine.md)). The machine is the **ninth** `/status`
    producer, so the same closure is injected here rather than in step 9: `runtime.New` leaves it nil
    until the step list is known, and it must be wired before setup runs or the first transitions poke
    nothing.

The MCP handler is built before any listener binds, and a failure there **returns from `run()`** — a
bad tool definition kills the process at startup rather than surfacing as a broken tool later.

## The background goroutines

Ten things run off the request path:

- **The gating setup run** — drives `/readyz` to ready
  ([setup/state-machine.md](setup/state-machine.md)). It takes no context; it is bounded by its own
  step list.
- **The advisory setup sequence** — apt, the project setup in every configured checkout, and the
  manifest's `setup:` commands, decoupled from readiness ([setup/advisory.md](setup/advisory.md)).
- **The session reaper** ([sessions/status-machine.md](sessions/status-machine.md)).
- **The headless idle reaper** ([sessions/headless-engine.md](sessions/headless-engine.md)).
- **The phantom-attach reaper** ([sessions/phantom-attach-reaper.md](sessions/phantom-attach-reaper.md)),
  inert until a VS Code window reports the panels it is showing.
- **The environment-use monitor** ([env-use.md](env-use.md)) — a 5 s sample of whether the
  environment is in use, poking the controller when that flips.
- **The sshd supervisor** ([capabilities/sshd.md](capabilities/sshd.md)) — it waits for the
  controller's host-identity push, then keeps the daemon running, restarting it with backoff. It
  returns at once where the capability is not composed.
- **The editor's supervisor** ([capabilities/editor.md](capabilities/editor.md)) — it keeps
  `code serve-web` running behind its gate in every environment, restarting it on sshd's backoff.
- **The HTTPS ports** ([capabilities/https.md](capabilities/https.md)) — a listener for each port whose
  HTTPS the worker ends, and the watch on the certificate's end. It returns at once where there is no such
  port.
- **The VS Code extension installer** ([vscode-extension.md](vscode-extension.md)) — a 30s poll of
  the home tier's Remote server root and the editor's release folder that ends as soon as it has
  installed through one server — one attempt per pod, not a standing loop. It returns at once where
  the image ships no vsix.

None of the last four is a setup step and none gates `/readyz`: an env is Ready whether or not its
sshd is up, its editor answers or its HTTPS ports have a certificate, and whether or not a window ever
connects. The last nine share
the one background context cancelled on shutdown.

## The three listeners

| Port | Bind | Surface |
| --- | --- | --- |
| control (44555 default, D063) | `0.0.0.0` | the token-protected control API, surface ③ ([api/surface-3.md](api/surface-3.md)) |
| 44556 | `127.0.0.1` | the unauthenticated localhost sub-path ([api/localhost-subpath.md](api/localhost-subpath.md)) |
| 44557 | `127.0.0.1` | the loopback MCP server ([api/mcp-server.md](api/mcp-server.md)) |

The control port defaults to 44555 but the controller injects the real one (D004); the other two are
fixed adjacent high ports, in the range that no manifest may declare a port from, since the pod is one
network namespace
([manifest-validation.md](../../packages/kubecoder-contracts/docs/manifest-validation.md#kubecoders-own-ports)).
Each address comes from a named const in the package that owns it, so the listener and its client cannot
drift.

The loopback bind on the latter two excludes **off-pod** callers — they carry no bearer token and are
unreachable on the pod IP — but deliberately trusts every co-pod container
([pod-internal trust model](../../docs/platform/pod-internal-trust.md)).

Each listener runs on its own goroutine with its own error channel. A non-`ErrServerClosed` error from
**any** of the three is fatal and returns from `run()`, so a bind failure on the localhost or MCP
listener is observed at startup rather than silently swallowed until shutdown.

The web editor's gate, on the next adjacent port, `44558`, bound on `0.0.0.0` behind the
environment's editor token, is **not** a fourth: it belongs to the editor's supervisor, which binds
it for each run of the editor and closes it when the editor exits, and a bind failure there fails
that run and is retried on the editor's backoff, never fatal to the daemon
([capabilities/editor.md](capabilities/editor.md#the-gate)). Neither are the HTTPS ports, out of 44560 to
44599 and bound on `0.0.0.0` too: a number that can't be listened on costs that port alone and is tried
again ([capabilities/https.md](capabilities/https.md#one-number-for-both)).

## Graceful shutdown — SIGTERM, not preStop

There is **no pod preStop hook**. Teardown is a signal handler on SIGTERM/SIGINT. On the signal the
worker, in order:

1. stops the background context, so the monitor quiesces **before** the flip;
2. flips every running session to `was-running` and persists the registry
   ([sessions/status-machine.md](sessions/status-machine.md));
3. **ends every long-lived stream** so its handler returns promptly — a shutdown broadcast on all three
   SSE hubs, plus a cancel of the MCP listener's own base context, which is what ends the standing GET the
   MCP SDK parks for a connected client (it returns on request-context cancellation, stream completion
   or session close, and a `Shutdown` is none of those). A plain `Shutdown` does **not** cancel an
   in-flight request context, so without this drain each `Shutdown` would block on a parked handler for
   its whole deadline. The base-context cancel is scoped to the MCP listener **alone**: the other two
   drain through their hubs, and sharing a base context with them would also cancel the in-flight
   *non-streaming* requests their graceful shutdown exists to let finish;
4. gracefully shuts down each of the three servers with **its own** timeout, so the localhost and MCP
   listeners never inherit an already-expired context from the control listener's shutdown.

The kubelet's default 30s grace is ample for a sub-second registry persist and the stream drain, which
is why a signal handler suffices and a preStop hook is unnecessary. A fatal listener error returns
*before* this teardown, so on that path neither the flip nor the drain runs.
