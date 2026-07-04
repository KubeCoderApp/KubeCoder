# The running / was-running status machine

A session entry carries a persisted status that distinguishes a **deliberate quit** (the operator
ended it → drop the entry) from a **pod teardown** (keep it for next-boot restore). This is the only
way to tell the two apart once tmux is gone (D069), and it is what makes restore-on-restart correct.

## The two transitions

- **On SIGTERM** (`FlipRunningToWasRunning`) — the worker flips **every** running entry to
  `was-running` and persists, *before* any session is torn down, so the disk reflects pod-shutdown
  intent. This is the SIGTERM transaction body (see
  [../startup-and-lifecycle.md](../startup-and-lifecycle.md)), and it is a `signal.Notify` handler,
  not a pod preStop hook.
- **The reaper** (`RunMonitor`) — on a 3s tick (`tickInterval`, defaulted from `MonitorInterval`; a
  test-only override seam) the monitor samples tmux liveness **lock-free** for every tracked
  session, then for each session found dead does a **two-guard re-check-and-delete as one atomic
  critical section** (`reapDead`): it removes the entry **only if** its persisted status is still
  `running` **AND** it is not alive again in tmux. A `was-running` entry is never reaped — even if
  it was sampled running lock-free — because the in-lock re-read sees the SIGTERM flip. The second,
  independent in-lock `TmuxAlive` re-check catches a Clear/Start relaunch that went live *between*
  `monitorTick`'s lock-free sample and the reap — that session is skipped, never deleted. Both
  in-lock checks are the real guards; stopping the monitor first on shutdown is belt-and-braces.

## The restore-completion gate

`RunMonitor` does not start ticking at all until `RestoreAll` has completed **successfully** at
least once in this process's lifetime: a `restoreDone` channel (closed by `RestoreAll` on success
only — both the empty-registry branches and the non-empty per-entry restore loop, never on
failure) gates the very first tick, with a `ctx.Done()` escape hatch so a shutdown that arrives
before restore completes never deadlocks the monitor goroutine. This closes a distinct race from
the liveness re-check above: after an unclean shutdown (Kill grace-0, OOM, node reset) entries are
still `status=running` with no tmux; if setup takes longer than one tick to reach `RestoreAll`, an
ungated reaper would delete every row before restore ever ran, and an empty-registry `RestoreAll`
seeds nothing (when `autoStart` is unset) — so those sessions would be gone for good. Gating the
reaper on restore's success means those rows always survive to be either restored or explicitly
reaped afterward by the steady-state liveness re-check.

## How status surfaces

The persisted `was-running` is an internal restore signal — it is **never surfaced** in a session
view. `List` derives each view's state purely from live tmux liveness (alive → `running`, dead →
`stopped`). So a list always shows live truth, while the registry quietly remembers which sessions to
bring back.
