# Advisory setup

The manifest's package installs and `setup:` commands run as an **advisory** background phase,
decoupled from readiness (D068's slice). The env reaches Ready independent of it, and a setup-command
failure is recorded but **never gates `/readyz`** — `RunAdvisorySetup` (`internal/setup/advisory.go`)
runs in its own goroutine and never returns an error.

## The sequence

1. `apt-get update` — always (does not use the launch cwd).
2. `apt-get install -y <packages>` — skipped (no invocation) when the manifest lists no packages;
   the elevated `apt-get` runs under the NOPASSWD sudo grant.
3. each `setup:` command — via a shell in the launch cwd, as the unprivileged user.

The sequence **continues through failures**: each step is recorded with its status and a 4 KiB output
tail; the overall is `failed` if any step failed, `succeeded` if all succeeded/skipped, else `running`
(an intermediate snapshot). If the launch cwd is missing, each `setup:` command is recorded failed
(without spawning) rather than bricking the phase.

## Step output to the container log (D108)

In addition to the 4 KiB status tail, each executed step's **full, untruncated** combined
stdout/stderr is relayed to the worker's **own stdout** — the env pod's `dev` (main) container log,
so it is findable in `kubectl logs` / Headlamp. The relay goes to an injected `io.Writer` sink
(`os.Stdout` in production), distinct from the slog stream on stderr, and each block is wrapped in a
self-describing `===== setup step: <name> (<command>) — output begins/end (status: …) =====` framing
so it stays attributable regardless of stream interleaving. This is **purely additive**: the 4 KiB
tail is unchanged, and the relay is a side-effect-only write that does not alter the
continue-through-failure sequence and never gates readiness. The two no-subprocess paths (the skipped
`apt-get install` and the missing-cwd record-failed) have no output to relay. The bot deep-links the
env-detail "Setup failed" block to this log (see the bot's status-formatting doc).

## Publishing + the poke

Every transition publishes the per-step status to the `setupstatus.Holder`, so `GET /status` observes
in-progress and final states. The holder's `Replace` — its **single writer** — is also where the
payload-less **`status-changed` poke** on the notification hub is fired (D097/D126): the store and the
poke are one operation, so the setup phase never has to remember a separate forward call, and the
publish-then-fire ordering means the controller always re-reads the just-published status. The signal
is the freshness poke for the **whole** `GET /status` document (session + tunnel + setup), not setup
alone — the tunnel status setter and the session-registry writer fire the same signal from their own
sole writers (see [../api/notifications.md](../api/notifications.md) and
[../capabilities/code-tunnel.md](../capabilities/code-tunnel.md)). The poke is fire-and-forget and
best-effort: with no controller subscribed the hub drops it, and it never blocks or alters the
sequence. Between steps the goroutine honours its context and stops cleanly on shutdown.
