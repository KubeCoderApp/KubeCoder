# The gating setup state machine

The worker's readiness is a linear run of named steps. `setup.BuildSteps` derives the ordered list,
`setupstate.New` seeds the state from the step names, and `setupstate.RunSetup` walks it on a
background goroutine. `/readyz` is 200 iff the run completed; `/status` reports the same phase.

## The steps

| # | Step | Present | Enabled | Body |
| --- | --- | --- | --- | --- |
| 1 | `github-auth` | always | always | [github-auth.md](github-auth.md) |
| 2 | `render-claude-md` | always | always | `settings.json`, then the outcome of the managed policy render that ran before the container started — [claude-launch.md](claude-launch.md) |
| 3 | `launch-claude` | always | always | `Sessions.RestoreAll()` — [../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md) |
| 4 | `retain-vscode-server` | iff a `codeTunnel` block exists | always | `CodeTunnel.RetainServer()` |
| 5 | `start-tunnel` | iff a `codeTunnel` block exists | iff its `autoStart` is set | `CodeTunnel.Start()` |

Presence of the two tunnel steps keys off `Config.TunnelEnabled()`, which is exactly
`cfg.Env.CodeTunnel != nil` — see [../capabilities/code-tunnel.md](../capabilities/code-tunnel.md).
`retain-vscode-server` is enabled independently of `autoStart`, because a start triggered later over
the API must still find the server-tree redirect in place.

The worker does **not** clone — the controller does (D045) — so there is no clone step.

## Phases and failure

Three phase slugs: `setting-up` → `ready`, or `error`.

A **disabled** step is recorded as skipped and the run continues. An **enabled** step is started, then
run. The **first error stops the machine**: the step records the message, the phase flips to `error`,
and `RunSetup` returns — no retry, no continuation, every later step left pending. Only a clean pass
through every step flips `ready`. A failed bring-up therefore keeps the pod out of Ready, which is the
intended loud signal.

`start-tunnel` **can never fail the machine**: its body discards `Start()`'s result and returns `nil`
unconditionally. Whatever the tunnel does — including coming up needing a device login — is not
observed here.

Within `render-claude-md` the split matters: `~/.claude/settings.json` and the outcome the policy
render recorded gate the step, but `SeedLauncherConfig` returns nothing and is best-effort,
so a `~/.claude.json` merge that declines to write (see
[claude-json-write-discipline.md](claude-json-write-discipline.md)) cannot fail readiness.

## What is deliberately outside the machine

- **The advisory phase** — its own goroutine, returning no error, feeding a different holder.
  [advisory.md](advisory.md).
- **`establishEnvName`** — the `/run/kubecoder/env-name` file is cosmetic and non-fatal, written on
  every startup rather than as a step. [../config-input.md](../config-input.md).
- **`establishMachineSettings`** — the shared VS Code Machine-settings symlink, for the same reason:
  a failure there must not hold a pod out of Ready, and it applies to every env pod rather than to
  the tunnel-gated set the two tunnel steps key off.
  [../vscode-machine-settings.md](../vscode-machine-settings.md).
- **`pruneVscodeStores`** — the VS Code server-store prune must finish before sshd, the web editor
  and this machine start, which a step on the machine's own goroutine cannot promise.
  [../vscode-server-stores.md](../vscode-server-stores.md).
- **The sshd supervisor** — an env's workload does not need the transport, and a CA outage upstream
  of it must never hold an env not-ready. It runs as a background goroutine, not a step.
  [../capabilities/sshd.md](../capabilities/sshd.md).
- **The web editor's supervisor** — the editor runs in every environment and gates nothing: an env
  whose editor is down is still Ready. [../capabilities/editor.md](../capabilities/editor.md).
- **The VS Code extension installer** — it acts only once a Remote server or an editor release
  appears, which may be never. [../vscode-extension.md](../vscode-extension.md).

## Reading the state

The machine is one of the `/status` producers: every state write — a step's status, the failure, the
completion — fires the `status-changed` poke from inside the writer, under the machine's own mutex,
after the write, so the phase `/status` serves and its freshness signal cannot drift apart. See
[../api/notifications.md](../api/notifications.md). The failure writes the step and the phase in one
locked section, so a reader never sees a failed step under a `setting-up` phase.

`Snapshot()` copies the step list under the state's mutex, so a concurrent `/readyz` or `/status`
never observes a half-written step. `runtime.SetupReport()` is the single accessor, and it answers
`{ready: false, phase: "setting-up"}` when the state has not been installed yet — a request landing
before `BuildSteps` finishes gets a truthful not-ready answer rather than a nil dereference.

`Settled(name)` is the one read that waits: a channel per step, closed once that step can no longer
change — done, skipped or failed, or still pending when an earlier failure stopped the run, since the
failure settles the failed step and every step not yet done or skipped. Only `RunSetup`'s transitions
close it. The advisory sequence waits on `github-auth`'s before its walk
([advisory.md](advisory.md#the-walk-waits-for-the-git-credential)); nothing here waits on the
advisory sequence.
