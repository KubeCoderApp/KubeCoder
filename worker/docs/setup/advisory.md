# The advisory setup phase

`setup.RunAdvisorySetup` runs the env's package installs and the manifest's `setup:` commands on its
own goroutine. It **returns no error and is not a `setupstate.Step`** — which is exactly why it cannot
gate readiness: nothing it produces reaches the gating machine. It writes only to
`setupstatus.Holder`, which `/status` reads and `/readyz` does not.

The split is deliberate. Package installs and project bootstrap commands are slow and frequently
broken in ways the worker cannot fix; blocking readiness on them would leave a perfectly serviceable
env unreachable behind a failed apt mirror.

## The sequence

1. **`apt-update`** — `sudo apt-get update`, always, with no cwd.
2. **`apt-install`** — with no `packages` in the input the step is recorded skipped and **no
   subprocess runs**; otherwise `sudo apt-get install -y <pkgs…>` under the NOPASSWD sudo grant.
3. **`setup-1…N`** — one step per `setup:` entry, run through a shell in `Config.LaunchCwd()` with
   `HOME` overridden to the env's home. That override decides where a `setup:` command's tool caches
   and configs land; without it they would follow the ambient home instead of the env's.

If the launch cwd does not exist — the controller's clone never landed — **each** `setup-N` step is
recorded failed, naming the missing directory, and no subprocess spawns. The context is checked
between steps, not inside one, so shutdown stops the phase at the next boundary.

## Status semantics

The phase **continues through failures**: each step records its own status and the run proceeds. The
overall verdict is `failed` if any step failed, `succeeded` once every step is succeeded-or-skipped,
and `running` in between.

Each step keeps a **4 KiB tail** of its combined output in the status document — enough to see the
error, bounded so a chatty install cannot bloat `/status`.

Every transition publishes through `setupstatus.Holder.Replace`, which fires the `status-changed`
poke from inside the holder, under its own mutex, after the store — see
[../api/notifications.md](../api/notifications.md). `Snapshot` returns a deep copy including a fresh
step slice, so a reader can never alias the holder's state.

The **last** publish goes through `Holder.Finish` instead, which stores the status and marks it the
sequence's terminal one in the same write. That mark is what `GET /status` reports as `setupFinal`,
the one input to the controller's own "is this env's setup still running?" answer
([the projection rule](../../../controller/docs/state/status-derivation.md)) — `overall` cannot stand
in for it, reading `succeeded` in every gap between one step's outcome and the next step being
appended. Only
the paths that run to the end reach it: a sequence cancelled between steps returns above and marks
nothing.

## The pod-log relay (D108)

Every **executed** step's full, untruncated combined output is relayed to the worker's own stdout —
the env pod's main container log, so it is findable in `kubectl logs` and Headlamp. The sink is an
injected `io.Writer`, distinct from the slog stream on stderr, and each block is framed:

```
===== setup step: <name> (<cmd>) — output begins =====
…
===== setup step: <name> — output end (status: <s>) =====
```

The 4 KiB tail is what the bot and controller can show; the pod log is where the whole transcript
lives, and the framing is what keeps it attributable when streams interleave. The two paths that
spawn no subprocess — a skipped `apt-install` and a missing-cwd failure — have nothing to relay. The
bot deep-links its "Setup failed" block to this log.
