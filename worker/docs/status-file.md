# The status file

The worker keeps a small JSON status file on the env's persisted storage that the **controller
reads** for env state — it never calls the worker for this (D002). `status.Writer` (`internal/status`)
renders and persists it.

## What it carries

A snapshot of `envId`, the setup `phase`, the boot session's id / state / last-activity, the tunnel
state and url, the advisory `setup` block, and an `updatedAt` stamp — assembled from the runtime's
capability statuses and setup report (`Writer.snapshot`). It is the controller's pull-free window
into in-pod state.

## How it is written

On a 15s timer (`WriteInterval`), written **atomically** — to a temp file then `os.Rename` — so a
concurrent controller read never sees a partial file. The path comes from `Config.StatusFile`
(default `<work>/.kubecoder/worker-status.json`). Write errors are logged and the loop continues
(best-effort). The writer is started from `run()` and stopped first in the SIGTERM path, so a
teardown-time write never races the registry flip (see
[startup-and-lifecycle.md](startup-and-lifecycle.md)).

The file predates the SSE notification channel; for prompt re-render on a setup change the worker also
pushes an `env-changed` poke (see [api/notifications.md](api/notifications.md)). The status file
remains the steady-state pull the controller reconciles from.
