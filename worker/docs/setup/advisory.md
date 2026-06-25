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

## Publishing + the poke

Every transition publishes the per-step status to the `setupstatus.Holder` (so `/status` and the
status writer observe in-progress and final states) and then forwards a payload-less **`env-changed`
poke** on the notification hub (D097). The order is **publish-then-poke**, so the controller's
reconcile always re-reads the just-published status. The poke is fire-and-forget and best-effort: with
no controller subscribed the hub drops it, and it never blocks or alters the sequence (see
[../api/notifications.md](../api/notifications.md)). Between steps the goroutine honours its context
and stops cleanly on shutdown.
