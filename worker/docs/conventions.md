# Conventions

The worker's structural patterns, each grounded in a real file. The worker is the in-pod
half of surface ③ (`../KubeCoderSpecs/api/worker-api.md`); it consumes config declaratively
and exposes a per-env-token REST API — there is no worker→controller call anywhere.

## Wiring: config → runtime → server

Startup flows through one chain (`cmd/worker/main.go`):
`config.Load(config.Environ())` → `runtime.New(cfg, claudeCode, codeTunnel)` →
`setup.BuildSteps(rt, runner)` → `rt.SetupState = setupstate.New(names)`, then setup runs in
a goroutine, the status writer starts in a goroutine, and `http.ListenAndServe(addr,
server.New(rt))` serves the API and holds the pod open.

- **`config.Config`** (`internal/config`) is the single struct of resolved runtime inputs
  (env config + pod env). Add new runtime inputs here, with derived values as methods
  (`LaunchCwd`, `VscodeSharedDir`, `TunnelEnabled`), not scattered `os.Getenv` reads in
  capability code. `config.Load` takes an injected `map[string]string` environ so tests pass an
  explicit environment.
- **`runtime.Runtime`** (`internal/runtime`) is the wired-together runtime: config + capability
  handlers (as interfaces `ClaudeCode` / `CodeTunnel`) + the `SetupState` (assigned once the
  step list is known). The server, the setup goroutine, and the status writer share this one
  object. Capabilities are interfaces so the HTTP/status layers stay decoupled from the
  subprocess-touching implementations and tests inject fakes.

## Route → capability structure

`internal/server` is the only HTTP-aware package; `server.New(rt)` builds an
`http.ServeMux` with net/http 1.22 method+path routes that hold **no logic** — they delegate
to a capability handler and encode a `contracts` response type:

- `GET /healthz`, `GET /readyz` are unauthenticated (k8s probes); `/readyz` is the
  load-bearing env-ready signal and returns 503 until `rt.SetupReport().Ready`.
- `/status`, `/capabilities/claude-code`, and the three `/capabilities/code-tunnel` routes are
  wrapped in `requireToken(...)` and delegate to `rt.ClaudeCode` / `rt.CodeTunnel`.
- A capability is a struct constructed from `*config.Config` exposing `Status()` plus any
  actions: `capability.ClaudeCode` (read-only — `Status()` only, per the MVP) and
  `capability.CodeTunnel` (`Status()` / `Start()` / `Stop()`, guarded by `Enabled()`). New
  capabilities follow this shape: a struct under `internal/capability`, a contract response
  type, an interface method on `runtime`, and a thin route in `server`.

## Per-env-token bearer auth

`internal/server/auth.go` defines `requireToken(expected, next)`, a middleware that parses
`Authorization: Bearer <token>`, compares it against `cfg.ControlToken` with
`crypto/subtle.ConstantTimeCompare` (constant-time), and writes a 401 problem+json
(`unauthenticated`) on a missing / malformed / mismatched / unset-expected token. Wrap a
protected route in `requireToken(token, handler)`, never hand-parse the header in the route
(D004).

## problem+json errors

`internal/problem` is the only error path: build `problem.New(status, ProblemType.<slug>,
title)` and call `problem.Write(w, err)`, which serialises the shared `contracts.Problem`
shape as RFC 9457 `application/problem+json` (omitting a nil detail). The worker's slug set is
`unauthenticated` (401), `capability-unavailable` (409), `internal` (500).

## The input contract (ConfigMap + Secret + pod env)

`config.Load` is the one place config enters. It reads the mounted `WorkerEnvConfig` from
`/etc/kubecoder/env.json` (overridable via `KUBECODER_ENV_JSON`) **strictly** — unknown keys
are rejected (`Decoder.DisallowUnknownFields`, reproducing Pydantic `extra="forbid"`) — and
overlays pod env: `KUBECODER_CONTROL_TOKEN` (per-env bearer), `KUBECODER_CONTROL_PORT` (pod env
wins over the contract default), `HOME` (shared ZFS home), `KUBECODER_WORK_ROOT`, `GH_TOKEN`,
`VSCODE_CLI_DATA_DIR`, `KUBECODER_STATUS_FILE`. The worker **never** fetches from the
controller (D003). There is no `repo`/`ref` in the contract: the controller clones under
`/work` before composing the pod (D045), so the worker config carries only the env's
*behaviour*.

## In-pod control port

The control port is `44555` (`config.DefaultControlPort`, D063) — high/reserved so it never
collides with a catalog service or app port in the shared pod network namespace. It is a
fallback only: a zero `controlPort` in the contract falls back to the default, and the kubelet
stamps the real port via `KUBECODER_CONTROL_PORT`, which wins. The API is reached on the pod
IP, in-cluster, and is **not** in the env LB Service.

## The setup state machine

`internal/setupstate` holds the gating machine: a `Step` is `{Name, Run func() error,
Enabled}`; `RunSetup(steps, state)` runs them in order, marking each
`in-progress`/`done`/`skipped`, and on the first non-nil error records `failed` + the message
and stops — leaving the worker not-ready (so the pod never goes Ready over a broken setup).
`SetupState` is mutex-guarded and snapshots to a `contracts.ReadyzReport` by value.
`setup.BuildSteps` is the **single** place that defines the order and which steps are enabled:
`github-auth → setup-hooks → render-claude-md → launch-claude → (optional) start-tunnel`. There
is no clone step — the controller clones (D045). Add or reorder steps only here.

### Setup step modules (`internal/setup`)

- `exec.OSRunner` (`internal/exec`) — the shared subprocess wrapper (logs, captures, returns an
  error with captured output on failure). All step shell-outs go through the `exec.Runner`
  seam, which tests fake.
- `github.go` — wires `GH_TOKEN` into git auth at the env's level; ro-vs-rw is enforced by the
  **token scope the controller injects**, not worker logic. Level `none`/no-token wires
  identity + `safe.directory` only; ro/rw with a token writes `~/.git-credentials` at 0600.
- `hooks.go` — runs the manifest's `setup:` commands in the launch cwd via the shell; missing
  cwd or a non-zero exit fails the step.
- `claude.go` + `launch.go` — render `~/.claude/CLAUDE.md`, install the byte-equivalent
  `SessionStart` hook + the unattended-launch `settings.json`/`~/.claude.json` merges, and
  launch/resume Claude in tmux. Launch does a resume → survival-poll → fresh-fallback → raise
  dance (D049) behind injectable seams (a clock, the tmux-liveness check, the run seam) so it is
  unit-testable without launching anything.

## Multi-session registry + tmux

`internal/session` centralises the multi-session model. Sessions are named `claude`,
`claude-2`, `claude-3`, … (lowest-free, recorded once, never regenerated, the registry key;
`TmuxSession = "claude"` is the boot session + the WK-09 representative). State lives in two
files under `<work_root>/.kubecoder/`, **per-env** under `/work`, **not** in the shared home
(the home is shared across all env pods, so a per-env resume id must not be clobbered — D061):

- **`runtime-state.json`** — the registry (`contracts.RuntimeState` of `SessionEntry`). The
  worker is the **sole writer**, written atomically (tmp + `os.Rename`, mirroring the status
  writer); a missing/malformed file reads as an empty registry. Persisted `status ∈ {running,
  was-running}` is the disambiguator and is **never** surfaced on a live view (the live
  `SessionView.state ∈ {running, stopped}` is derived purely from tmux liveness).
- **`sessions/<name>.json`** — the per-session-name **marker** the `SessionStart` hook writes,
  keyed by `$KUBECODER_SESSION_NAME` (the name the worker injects into the tmux session env at
  launch). It is a worker-owned, non-wire shape carrying the hook's authoritative `sessionId`,
  `cwd`, `source`, `resumedFrom`, `lastActivityAt`. The worker **folds** the marker's
  `sessionId` + `lastActivityAt` into the matching registry entry under its own atomic write;
  the hook never touches `runtime-state.json`. `ReadMarker`/`ReadRegistry` swallow
  not-found/parse errors → zero/empty.

`session.Manager` is the single reusable seam over the registry (slice 004's MCP reuses it):
`Start` (lowest-free name, launch fresh, persist only after the survival poll passes, then
re-read + fold the marker), `Stop` (kill + remove, idempotent), `Clear` (the one primitive:
kill + relaunch fresh under the same name/cwd with a new id), `RestoreAll` (the `launch-claude`
step — restore every entry sequentially, skip-if-alive, resume → fresh-fallback keeping the
slot, force `running`; empty registry → one fresh `claude`), plus the status machine. The
`Launcher` (`internal/setup/launch.go`) is the low-level per-named-session launch primitive
(resume → survival-poll → fresh-fallback → raise) behind injectable seams; the manager drives
it. A fresh entry's `lastActivityAt` is seeded to the wall-clock now via an injectable
now-seam so the registry file / `SessionView` never carry the `0001-01-01` zero instant (the
zero→nil guard for the absent value is scoped to `ClaudeCodeStatus` only).

### Status machine: SIGTERM + monitor

Every read-modify-write of the registry is serialized behind **one mutex** in the manager
(handlers, monitor, the SIGTERM handler, and the restore step all mutate it; the state machine
is `-race`-clean). On **worker SIGTERM** (a `signal.Notify` handler in `main.go`, **not** a pod
preStop — the kubelet default 30s grace covers the sub-second persist), the order is: stop the
monitor + status writer first, flip **all** `running → was-running` and **persist** *before*
teardown, then `http.Server.Shutdown`, then return. The **monitor** (`RunMonitor`, its own
`MonitorInterval` constant, decoupled from the 15s status cadence) samples tmux liveness
**lock-free**, then for each ended session does a status-re-check-and-delete as **one atomic
critical section under the mutex** — removing the entry **only if it is still `running`**, so a
`was-running` (pod-shutdown) entry is never reaped and survives to the next boot. The
`TmuxSessionAlive` seam (a package var tests replace) is shared by `setup`, the manager, and
`capability.ClaudeCode`.

## CLAUDE.md rendering

`internal/claudemd` renders `~/.claude/CLAUDE.md` from the single embedded template
`templates/CLAUDE.md.tmpl` (`//go:embed`, D054) against a `claudemd.Context`
(`EnvId`, `Cwd`, `GithubLevel`, `CodeTunnelAutoStart`, `Facts`). The rendered bytes must stay
byte-faithful to the committed goldens under `testdata/` — edit the template's whitespace
deliberately and re-run the golden test. Edit the agent preamble in the `.tmpl` template
(capability conditionals live there), not in code.

## Filesystem helpers

`internal/fsutil` provides `MirrorDir` / `CopyFile` for the shared-identity dirs. `MirrorDir`
copies contents + file mode but **never** touches directory metadata — the shared store's root
may be owned by a different uid, so preserving dir metadata would fail on a foreign-owned dir.
Use these when mirroring into the shared home (the tunnel seed/writeback).

## The ZFS status file

`internal/status.Writer` writes a small JSON status file (phase, session id/state, tunnel
state) to `cfg.StatusFile` on a 15s ticker, atomically (tmp + `os.Rename`). The controller
reads it for its archival reconcile — it never calls the worker for this (D002/D034). The write
loop swallows errors (best-effort) and is **stoppable** via a context — it is stopped as part
of the graceful shutdown so `run()` returns cleanly and `-race` sees no teardown-time write
while the SIGTERM flip persists the registry.

## Contracts

All wire models — request/response bodies, the input contract, enums, the `Problem` shape —
come from the generated `internal/contracts` package (`WorkerEnvConfig`, `WorkerStatus`,
`ReadyzReport`, `ReadyStep`, `StepStatus`, `ClaudeCodeStatus`, `TunnelStatus`, `TunnelState`,
`Problem`, `ProblemType`, `GithubLevel`, …), itself a slice-001 projection of
`kubecoder-contracts`. **Never edit or move anything under `internal/contracts/`**, and never
redefine a wire shape locally. The worker's own structs (`config.Config`, `runtime.Runtime`,
`claudemd.Context`) are *in-process* state, not wire types, and stay local.
