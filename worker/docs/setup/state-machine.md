# The setup state machine

Bring-up runs once at pod startup, in order, in a background goroutine (the steps shell out to
git/tmux/the VS Code CLI), and gates `/readyz` (D033). `internal/setupstate` is the machine;
`setup.BuildSteps` defines the steps.

## The gating steps

`BuildSteps` (`internal/setup/steps.go`) is the **single** place that defines the order and which
steps are enabled:

1. `github-auth` — wire git identity + credentials ([github-auth.md](github-auth.md))
2. `render-claude-md` — render config + install the hook ([claude-launch.md](claude-launch.md))
3. `launch-claude` — `Sessions.RestoreAll()`, restoring the whole registry (an empty registry seeds
   one fresh `claude` **only when `claudeCode.autoStart`**; otherwise the step completes with no
   session; see [../sessions/registry-and-tmux.md](../sessions/registry-and-tmux.md))
4. `retain-vscode-server` *(tunnel only)* — redirect the VS Code server tree onto the persistent
   shared home; **always enabled when the tunnel capability is present**, independent of autoStart,
   because an API-triggered start later must still find the redirect in place (D088)
5. `start-tunnel` *(tunnel only)* — enabled only when `autoStart`; otherwise reported skipped and
   started later via the API. A `login_required` outcome is not a failure.

The worker does **not** clone — the controller does (D045) — so there is no clone step.

## Run + report

`RunSetup` (`setupstate/state.go`) executes the steps in order: a disabled step is reported `skipped`;
an enabled step goes `in-progress` → `done`. The **first failure stops the run** and records the
error, leaving the worker not-ready — so the pod never becomes Ready, which is the correct loud
signal. `SetupState` is thread-safe; `/readyz` and `/status` snapshot it under the lock, reporting the
phase (`setting-up` / `ready` / `error`) and per-step status.

The apt + `setup:` command sequence is **not** a gating step — it runs separately as an advisory
background phase that never affects `/readyz` (see [advisory.md](advisory.md)).
