# The running / was-running status machine

A session entry carries a persisted status that distinguishes a **deliberate quit** (the operator
ended it → drop the entry) from a **pod teardown** (keep it for next-boot restore). This is the only
way to tell the two apart once tmux is gone (D069), and it is what makes restore-on-restart correct.

## The transitions

- **On SIGTERM** (`FlipRunningToWasRunning`) — the worker flips **every** running entry to
  `was-running` and persists, *before* any session is torn down, so the disk reflects pod-shutdown
  intent. This is the SIGTERM transaction body (see
  [../startup-and-lifecycle.md](../startup-and-lifecycle.md)), and it is a `signal.Notify` handler,
  not a pod preStop hook. The same locked write stamps each flipped row with whether its session was
  still working — the authoritative capture of the restore-nudge evidence
  ([restore-nudge.md](restore-nudge.md)) — while leaving the row's queued nudge standing, that being
  a request the session made rather than evidence this pod can re-establish.

  **It is the last registry mutation of the pod's lifetime.** Under the same lock it raises a
  shutdown mark that is never lowered, and the boot restore — which runs on a goroutine no shutdown
  cancels — re-reads that mark under each of its own acquisitions and stops there
  ([registry-and-tmux.md](registry-and-tmux.md)). A row the restore never reached is left unlaunched,
  the pod being on its way out, and keeps the status and evidence the flip or the boot's own
  pre-relaunch capture gave it: mid-restore it reads `was-running`, which is what it is.
- **At boot, before the first relaunch** (`persistCapture`) — every row a crash left persisted
  `running` is written out as `was-running` carrying the verdict inferred for it there, so the rows
  a crashed pod left reach the same shape a flipped pod's rows already hold. Why that write has to
  happen before the first relaunch, and what rests on it, is in
  [restore-nudge.md](restore-nudge.md).
- **The reaper** (`RunMonitor`) — on a 3s tick the monitor samples tmux liveness **lock-free** for
  every tracked session, then for each session found dead does a **re-check-and-delete as one atomic
  critical section** (`reapDead`). Inside the lock it re-checks **both** the persisted status **and**
  tmux liveness before deleting: it removes the entry only if its persisted status is still `running`
  **and** it is not (re-)alive in tmux. A `was-running` entry is never reaped — even if it was sampled
  running lock-free — because the in-lock re-read sees that persisted status; and a `Start` that went
  live between the lock-free dead-sample and the reap survives, because the in-lock
  liveness re-check sees it alive. Those in-lock re-checks are the real guard; stopping the monitor
  first on shutdown is belt-and-braces.

  The reaper also does **not** run until **`RestoreAll` has completed successfully**: `RunMonitor`
  waits on a manager-owned gate (closed when `RestoreAll` returns nil) before its first reaping tick,
  so an unclean-shutdown registry (`running` entries with no live tmux — see
  [registry-and-tmux.md](registry-and-tmux.md)) survives to be **restored** rather than reaped into an
  empty registry on the first tick. The gate wait is selectable against context cancellation, so a
  shutdown before the gate ever opens leaks no goroutine. A **failed** restore does not open the gate
  (an idle reaper in a not-Ready, being-recreated pod is acceptable — the restore only ever touches
  rows the registry already held, so nothing accumulates). A restore the shutdown mark cut short
  returns nil and so **does** open it, safely: every row it left behind is `was-running`, which
  `reapDead` refuses to reap on any path.

## `reapDead` has a second caller

The in-lock re-check above is not the reaper's alone. The **optimistic create** path (D157) returns as
soon as tmux has spawned and watches survival on a background goroutine
([../setup/claude-launch.md](../setup/claude-launch.md)); when that watch sees a non-survival it calls
the **same** `reapDead`, and for the same reason — a session that went live in the gap, or one already
flipped by SIGTERM, must not be removed.

That is why `reapDead` returns a **`reaped` bool** rather than just an error. The launch watch keys its
loud "session died right after launch" error log off that flag, so a deliberate `Stop` or a
SIGTERM landing inside the settle window logs nothing. The monitor discards the flag deliberately: an
autonomous reap is routine, not an event.

## How status surfaces

The persisted `was-running` is an internal restore signal — it is **never surfaced** in a session
view. `List` derives each view's state purely from live tmux liveness (alive → `running`, dead →
`stopped`). So a list always shows live truth, while the registry quietly remembers which sessions to
bring back.
