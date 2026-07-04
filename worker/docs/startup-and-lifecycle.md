# Startup & lifecycle

What the worker does when it boots, what runs in the background, and how it shuts down. The worker
is the in-pod agent — one per env pod — that sets the environment up and serves a small REST surface
to the controller; it is a pure consumer of the controller and never originates a call to it (D002,
D033). Its job is narrow: wire GitHub auth, render Claude's config, launch/resume Claude in tmux, and
run the VS Code tunnel on request (D033). The controller clones the repos and delivers config
declaratively, so the worker never clones (D045).

## The wiring chain

`run()` (`cmd/worker/main.go`) builds the runtime in a fixed order: `config.Load` reads the input
(see [config-input.md](config-input.md)) → it establishes the per-pod `/run/kubecoder/env-name` file
from `cfg.EnvName` (`establishEnvName`: a name writes it, an unset name removes it — non-fatal, on
**every** startup since `/run` is per-pod, and **not** a gating `BuildSteps` step) → `session.NewManager`
over a `setup.Launcher` → `notify.New` hub → `runtime.New` ties together the config, the claude-code
and code-tunnel capabilities, the session manager, and the hub. `setup.BuildSteps` then derives the
ordered gating steps and seeds the `setupstate.SetupState` from their names (see
[setup/state-machine.md](setup/state-machine.md)). The surface-③ `POST /env-name` route keeps the
env-name file live when the controller renames the env (see [api/surface-3.md](api/surface-3.md)).

## The background goroutines

Three things run off the request path, sharing one `context.Context` cancelled on shutdown:

- **The gating setup run** (`setupstate.RunSetup`) — shells out to git/tmux/the VS Code CLI; it
  drives `/readyz` to ready (see [setup/state-machine.md](setup/state-machine.md)).
- **The advisory setup sequence** (`setup.RunAdvisorySetup`) — apt + the manifest's `setup:`
  commands; decoupled from readiness (see [setup/advisory.md](setup/advisory.md)).
- **The session reaper** (`Manager.RunMonitor`) — see [sessions/status-machine.md](sessions/status-machine.md).

## The three listeners

The worker binds three HTTP servers, each on its own error channel (`serveLoop`):

| Port | Bind | Surface |
| --- | --- | --- |
| control (44555, D063) | `0.0.0.0` | the token-protected control API, surface ③ ([api/surface-3.md](api/surface-3.md)) |
| 44556 | `127.0.0.1` | the unauthenticated localhost session sub-path ([api/localhost-subpath.md](api/localhost-subpath.md)) |
| 44557 | `127.0.0.1` | the loopback MCP server ([api/mcp-server.md](api/mcp-server.md)) |

The control port defaults to 44555 but the controller injects the real one (D004); 44556 and 44557
are fixed, adjacent high ports chosen so they never collide with a catalog or app port in the shared
pod network namespace (the D063 reasoning). The loopback bind **is** the security boundary for the
latter two: they carry no bearer token and are unreachable on the pod IP.

A non-`ErrServerClosed` error from **any** of the three listeners is fatal and returned (the process
exits non-zero), symmetric across all three — so a bind/serve failure on the localhost or MCP
listener is observed at startup rather than silently swallowed until shutdown.

## Graceful shutdown — SIGTERM, not preStop

There is **no pod preStop hook**. Teardown is a `signal.Notify` handler on SIGTERM/SIGINT inside
`serveLoop`. On the signal the worker, in order: stops the background context (so the monitor
quiesces first, before the flip), flips every running session to `was-running` and persists the
registry (see [sessions/status-machine.md](sessions/status-machine.md)), **broadcasts a shutdown
signal on both SSE hubs so the two long-lived stream handlers (`/notifications` and
`/local/sessions/events`) end promptly** — a plain `http.Server.Shutdown` does **not** cancel their
in-flight request contexts, so without this drain the first `Shutdown` would block on a parked
handler for the full grace window — then gracefully `Shutdown`s each of the three servers with **its
own** `context.WithTimeout` deadline (so the localhost and MCP listeners never inherit an
already-expired context from the control listener's `Shutdown`), and **finally** unregisters the dev
tunnel — `code tunnel unregister`, best-effort and bounded at 5s, last in the sequence so it can
never block or fail the rest (D123; see [capabilities/code-tunnel.md](capabilities/code-tunnel.md)).
The kubelet's default 30s grace is ample for the sub-second registry persist, the SSE drain, and the
bounded unregister, which is why a SIGTERM handler is sufficient and a preStop hook is unnecessary. (A
fatal listener bind/serve failure returns from `serveLoop` *before* this teardown, so neither the
flip nor the unregister runs on that path.)
