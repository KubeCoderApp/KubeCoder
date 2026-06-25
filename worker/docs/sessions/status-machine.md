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
- **The reaper** (`RunMonitor`) — on a 3s tick the monitor samples tmux liveness **lock-free** for
  every tracked session, then for each session found dead does a status **re-check-and-delete as one
  atomic critical section** (`reapDead`): it removes the entry **only if its persisted status is still
  `running`**. A `was-running` entry is never reaped — even if it was sampled running lock-free — because
  the in-lock re-read sees the SIGTERM flip. That in-lock re-check is the real guard; stopping the
  monitor first on shutdown is belt-and-braces.

## How status surfaces

The persisted `was-running` is an internal restore signal — it is **never surfaced** in a session
view. `List` derives each view's state purely from live tmux liveness (alive → `running`, dead →
`stopped`). So a list always shows live truth, while the registry quietly remembers which sessions to
bring back.
