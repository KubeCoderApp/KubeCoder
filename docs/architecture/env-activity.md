# The environment's last activity (D287)

`lastEnvActivity` on surface ①'s `Environment` says when an environment was last used: the
staleness an automated sweep stops idle environments on, read off a `list_environments` row or a
`get_environment` alike. This doc is the definition and why it is drawn where it is. The wire rules
are the contracts': the field in [controller-api.md](../api/controller-api.md#resource-environment),
the worker's `activity` it is built from in [worker-api.md](../api/worker-api.md#get-status--detail).

## D287 — in use while someone is on it, otherwise its newest real use; a restart is never use

The environment is **in use**, and the field reads the instant it is asked, while a VS Code window
is connected, an authenticated SSH or SFTP session is open, or a Claude turn is in flight in any of
its sessions. Otherwise the field is the newest real use on record: the last window heartbeat, the
end of the last SSH session, or the newest message in any session. Where each line falls:

- **Every session counts, headless included.** A timer run, a prompt run or an automation's own
  drive is use like the operator's typing.
- **A connected window counts for as long as it stays connected**, with no narrowing by focus or
  recent input: closing the editor is the signal a sweep is meant to see. A window is connected
  while it has answered the extension's round trip within the last 3 minutes
  ([viewer-presence.md](../../vscode-extension/docs/viewer-presence.md#the-window-answers-first)),
  so a window left in the background, which answers only about once a minute, still counts, and a
  window in standby or on a dead client machine stops counting about 3 minutes plus the worker's
  30 s grace after its last answer.
- **Every sshd session counts, VS Code's own Remote-SSH connection among them**, because nothing
  tells it apart from a plain login. After an unclean disconnect that connection holds the field at
  "now" until the pod's kernel gives up on it — about 16 minutes in a live test — and its drop is
  then the recorded use. A nightly sweep can afford the lag.
- **A turn parked on the operator is not use**, nor is a background shell a finished turn left
  running: that is the timers' `working` (D269,
  [working.md](../../worker/docs/sessions/working.md)), a different question. Nobody is working, so
  the turn's last message is what counts.
- **A restart never moves the field.** A stop, a start, a pod restart and a session restore record
  nothing; session times come from transcript messages and the headless engine's own clock, never
  from the registry's restore-seeded `lastActivityAt`. A restore nudge counts only where it resumes
  real work: one for a session that was mid-turn, or that queued its own nudge, counts like that
  work, while one sent for a background shell is kept out until the session's next turn of its own
  ([restore-nudge.md](../../worker/docs/sessions/restore-nudge.md#a-background-shell-nudge-is-not-use)).
- **What the pod cannot see is not use**: a `kubectl exec` shell, or files reached over the storage
  share.

`null` means nothing is recorded yet. Telling a never-used environment from one recorded before the
field existed is the sweep's call; the field makes none.

## Where each half lives

- **The worker** samples its presence and reports `activity` on `/status` — in use now, and the
  newest instant its sources hold — poking the controller only when in-use flips, never per
  heartbeat ([env-use.md](../../worker/docs/env-use.md)).
- **The controller** keeps the value in the env's `metadata.json`, forward only, so it survives a
  stop, a start and a pod restart: each `/status` pull folds in the worker's instant, and letting go
  of a live status that said in use records that moment
  ([notifications.md](../../controller/docs/surfaces/notifications.md),
  [metadata-record.md](../../controller/docs/state/metadata-record.md)). The projection reads the
  instant of assembly while the cached status says in use, and the recorded value otherwise.
- **The state streams** move a frame when the env goes in or out of use or its recorded value
  moves, never because time passed
  ([change-reconciler.md](../../controller/docs/surfaces/change-reconciler.md)).
- **The MCP adapter** carries the field on every `list_environments` row, a headline under D265
  because a sweep filters the fleet on it in one call rather than a get per environment
  ([tool-surface.md](../../mcp-server/docs/tool-surface.md)). The bot and the desktop extension
  receive it in the `Environment` they already consume and display none of it.
