# The restore nudge

A resumed session can come back **told to carry on**: the boot restore hands the resumed `claude` a
fixed prompt, which Claude submits as that session's next user turn (D200). Two things earn one —
the session was still working when its pod went down, or the session **asked** for one ahead of a
restart it expected to cause. Every other session is resumed bare.

Every restore counts as environmental. The worker is never told *why* it booted — from inside the pod
a deploy roll, an eviction and an operator `env stop` → `start` are one thing — so no boot reason is
plumbed down from the controller and nothing branches on one.

## The evidence: Claude Code's own status file

`claude` maintains one `~/.claude/sessions/<pid>.json` per live process, carrying that process's
`sessionId` and its live `status`. That file is **private and undocumented** — no contract covers it
and its shape is pinned to whatever `claude` the image ships — so `internal/session/claudestatus.go`
is the single place in the worker that knows it exists, and only boolean verdicts leave that file.
The same reader, logging quietly, also feeds every session list's live [`working`](working.md).

- **Match on the `sessionId` inside the file, never on the pid in its name.** `~/.claude` is the
  fleet's shared home (D061), so the directory holds every env pod's files and pids collide across
  pods.
- **Judge a session by its newest file only.** A pod killed mid-turn leaves its file behind at its
  last status, carrying the same `sessionId` as every later file for that conversation. Each file
  stamps itself (`updatedAt`, `statusUpdatedAt`, epoch milliseconds); the newer of the two is the
  file's recency, and only the most recent file's status counts, so a dead pod's leftover `shell`
  never outvotes the live file's `idle`. Files tied on recency, including those carrying neither
  stamp, cannot be told apart, and any of them claiming work wins.
- **"Still working" is the allowlist `status ∈ {busy, shell}`**: the model mid-turn, or a finished
  turn whose harness-tracked background shell was still running and whose completion notification
  dies with the pod. Everything else reads as not working — `idle`, `waiting` (a finished turn parked
  on the *operator*, whose question the restart took nothing away from), a file carrying no `status`
  field at all, and any value a future `claude` introduces. An allowlist rather than a denylist is
  the whole safety property.
- **Every degradation is a false negative, and each one logs.** A missing directory, an unreadable
  file, unparseable JSON, a file with no `sessionId`, a row nothing matches — all resolve to "was not
  working" with an `slog.Warn`, so the silence is visible. The read itself never fails.

## The two capture points

The verdict is taken at exactly two moments. Either way it names the **evidence**, not the
consequence — `restoreOne` weighs more than it before it actually nudges — which is also what keeps
it clear of the unrelated headless `ResultEvent.interrupted` on surface ③.

- **Inside the SIGTERM transaction**, alongside the running → `was-running` flip
  ([status-machine.md](status-machine.md)). This is the authoritative capture: `claude` is still
  alive in its tmux pane, so its status file is present and current. Every row the flip covers gets
  a fresh verdict, so none is left carrying a claim from an earlier pod lifetime.
- **At boot, `captureRestoreNudges` builds a verdict for EVERY row**, keyed by name and held in
  memory. A row still persisted `running` is exactly the crash path (SIGKILL, OOM, node loss) where
  no flip ran, so its verdict is inferred here from the status file; a `was-running` row already
  holds the flip's verdict, which is read back off the row rather than re-inferred.

Each records the verdict as `wasWorking` and, for a working session, `wasWorkingShell`: whether its
turn had already finished with a background shell still running (`shell`) rather than being in flight
(`busy`). A working verdict with no qualifier reads as a turn in flight. The qualifier picks no
prompt; it decides whether the nudge counts as the environment's use
([below](#a-background-shell-nudge-is-not-use)).

The boot capture takes **one snapshot of the whole status directory, before the first session is
relaunched**. A status file is named by its process's pid, and a new pod's pid namespace hands out
the previous pod's numbers again, so a relaunched `claude` can overwrite the leftover of a row still
behind it in the loop. Nothing else clears those leftovers: a `claude` start deletes at most the files
of dead processes in its own pid namespace (the `pidDomain` each file records), and a new pod is a
new namespace. That overwrite is also why capturing at the flip beats inferring at boot on the
graceful path — the flip reads the file of a `claude` still alive, not a leftover that may no longer
be its own.

The verdicts travel **by name** rather than stamped onto a snapshot the restore threads through,
because the restore re-reads the registry fresh under its own lock for every row
([registry-and-tmux.md](registry-and-tmux.md)) — a stamped snapshot is exactly the stale write that
re-read exists to avoid.

## The crash-path verdicts are persisted before the first relaunch

`persistCapture` puts the crash-path half of that in-memory capture straight back on disk, under the
restore's opening acquisition and still ahead of any launch: every row a crash left `running` is
persisted `was-running` carrying the verdict just inferred for it, which is what a `was-running` row
means on any other path too. It moves `status`, `wasWorking` and `wasWorkingShell` only — a queued
nudge is left standing — and writes nothing at all when no row is on the crash path.

Two things rest on it:

- **A SIGTERM that cuts the restore short** leaves every row the loop never reached holding the
  verdict this boot established, rather than the `running`-with-no-evidence shape the crashed pod
  left behind.
- **The flip only ever re-infers rows this boot actually relaunched**, whose `claude` is alive and
  whose status file is therefore current. The flip covers `running` rows alone, so with the
  crash-path rows already `was-running` it can no longer re-verdict one from a leftover file the
  boot's own relaunches may have overwritten — which would resolve to not-working and overwrite a correct
  verdict with a false one the next boot would read back as "do not nudge".

## A session can queue a nudge for itself

**A session can ask to be nudged at the next boot, for itself alone (D252).** A row carries an
optional `nudgeQueued` flag, written by the in-pod `queue_resume_nudge` MCP tool
([../api/mcp-server.md](../api/mcp-server.md)) and by nothing else. An agent calls it ahead of an
action it expects to restart its own environment, so the restart it caused is not read back as an
accident. Absent means no nudge is queued.

There is **no expiry and no cancel**. The flag stands until a restore consumes it and fires at
whichever restart comes next — the one the agent expected, or another that got there first. The
SIGTERM flip deliberately leaves it alone ([status-machine.md](status-machine.md)), so it survives a
graceful shutdown as well as a crash.

## Choosing the prompt — the restore, and nowhere else

`chooseNudge` selects per row, from the row itself plus the verdict captured for its name. A row
with **no session id** is out before anything else — it has no transcript to carry on from.
Otherwise the row's **queued flag** decides if it is set, then the **was-working** verdict; a row
with neither is resumed bare.

The queued flag **outranks** the evidence deliberately: a session that asked to be woken after its
own rollout has the better account of why the pod went down, and the interrupted wording denies that
account outright.

`Manager.restoreOne` makes the selection and clears the row's `wasWorking`, `wasWorkingShell` and
`nudgeQueued` together, above the skip-if-alive branch, so the clear is owed on
**every** restore path — including the one that launches nothing because the session is already
alive, and whatever was selected. Nothing records that a nudge was delivered and nothing judges
whether a session has resumed yet: the evidence is recomputed at the next shutdown or boot, so a
session interrupted twice is nudged twice, while a queued request fires once and is gone.

The manager decides **whether**, and owns **what** too: `Nudge.Wording` returns each selection's
prompt, kept in package `session` because the manager reads the interrupted one back out of a
transcript ([below](#a-background-shell-nudge-is-not-use)). The launcher seam carries the
selection rather than a prompt, so no second call site can invent a wording, and `BuildClaudeCommand`
appends its wording on a `--resume` alone ([../setup/claude-launch.md](../setup/claude-launch.md)) — which
makes "never on a fresh launch" structural rather than a call-site convention. Two paths are
therefore un-nudged by construction:

- **a fresh create**, which opens a conversation there is nothing to carry on — its own optional
  first instruction ([first-instruction.md](first-instruction.md)) rides the same positional slot,
  but it is the caller's wording and never a nudge;
- **the resume→fresh fallback** (D049), where a `--resume` that did not survive relaunches fresh
  keeping the slot: that session has no transcript to continue.

Headless sessions never see either wording — they are not in the tmux registry and are not restored
at boot ([headless-engine.md](headless-engine.md)).

Like the persisted `was-running` status, these row fields are internal restore signals: none is
projected onto a session view, a status snapshot, a `kc` rendering or any northbound field.

## A background-shell nudge is not use

The environment's use (D287, [../env-use.md](../env-use.md)) counts a restore nudge only where it
resumes real work. A session mid-turn at the pod's death, or one that queued its own nudge, counts
like the work it resumes. A session whose turn had finished with a background shell still running
had nobody working in it: the interrupted nudge starts a turn the restart caused, and counting that
turn and its messages would read every restart of such an environment as use.

So the restore that sends the interrupted nudge on `shell` evidence sets the row's `nudgeExclusion`
(`nudgeexclusion.go`), recording as its `lastUsedAt` the session's newest transcript message before
the nudge, or none when no message resolves. While it holds, `Manager.TurnInFlight` skips the session
and `Manager.LastMessage` answers with that `lastUsedAt`, nothing when it records none. The session's
own `lastActivityAt` (D164) is not narrowed. It lives on the row, so it holds across later pods:

- **A turn of the session's own ends it**: a prompt or a slash command timestamped after `lastUsedAt`
  that is not the interrupted wording, read off the transcript's bounded tail — a prompt typed while
  a turn runs included, which Claude records only as a `queued_command` attachment. A tool result, a
  task notification, a meta record or an interruption marker is not one. Both use reads end it on the
  row as they find such a turn, writing only over the same conversation and exclusion and never under
  the shutdown mark, and every restore ends it too, its transcript facts read before it locks the
  row. A prompt that leaves the tail before any read sees it is missed until the next.
- **A later restore keeps one in effect** with its first `lastUsedAt`, whatever nudge it sends, none
  included — except a queued nudge, which drops it. A shell nudge starts one where none holds, and
  the skip-if-alive path starts none.

## The wordings are fixed

Both ship character for character from `internal/session/manager.go`, and both are built against
constraints that are not obvious from reading them. Do not reword either.

**`restoreNudge`**, the interrupted case. A model told only that it was interrupted **adopts the
interruption as its new task**, so the text supplies both a reason the restart needs no looking into
and an explicit order not to investigate it, and anchors the model to its own transcript rather than
to the message. Failure vocabulary (crash, killed, error) invites diagnosis, and a conditional opener
implies verification work.

**`queuedNudge`**, the queued case, and deliberately the shorter of the two. This restart is the one
the session asked to be woken after, so the text must **not** say the restart was not caused by the
session's work, nor that the cause is already known and handled — both are false of a restart the
agent brought about itself. It says the queued restart has happened and points at the transcript,
and nothing more.
