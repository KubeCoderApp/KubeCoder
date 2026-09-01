# The restore nudge

A session that was still working when its pod went down comes back **told to carry on**: the boot
restore hands the resumed `claude` a fixed prompt, which Claude submits as that session's next user
turn (D200). A session that was idle is resumed bare.

Every restore counts as environmental. The worker is never told *why* it booted — from inside the pod
a deploy roll, an eviction and an operator `env stop` → `start` are one thing — so no boot reason is
plumbed down from the controller and nothing branches on one.

## The evidence: Claude Code's own status file

`claude` maintains one `~/.claude/sessions/<pid>.json` per live process, carrying that process's
`sessionId` and its live `status`. That file is **private and undocumented** — no contract covers it
and its shape is pinned to whatever `claude` the image ships — so `internal/session/claudestatus.go`
is the single place in the worker that knows it exists, and only a boolean verdict leaves that file.

- **Match on the `sessionId` inside the file, never on the pid in its name.** `~/.claude` is the
  fleet's shared home (D061), so the directory holds every env pod's files and pids collide across
  pods. Two files may legitimately carry one `sessionId` — a live one plus an earlier pod's leftover
  — and either claiming work is enough, since the directory offers no ordering saying which is
  current.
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

The verdict is taken at exactly two moments, and they are not symmetric: one **writes the registry
row**, the other **reads the whole set into memory**. Either way it names the **evidence**, not the
consequence — `restoreOne` weighs a second condition before it actually nudges — which is also what
keeps it clear of the unrelated headless `ResultEvent.interrupted` on surface ③.

- **Inside the SIGTERM transaction**, alongside the running → `was-running` flip
  ([status-machine.md](status-machine.md)). This is the authoritative capture, and the only thing
  that ever writes the row's optional `wasWorking`
  ([registry-and-tmux.md](registry-and-tmux.md)): `claude` is still alive in its tmux pane, so its
  status file is present and current. Every row the flip covers gets a fresh verdict, so none is left
  carrying a claim from an earlier pod lifetime.
- **At boot, `captureRestoreNudges` builds a verdict for EVERY row**, keyed by name and held in
  memory. A row still persisted `running` is exactly the crash path (SIGKILL, OOM, node loss) where
  no flip ran, so its verdict is inferred here from the status file; a `was-running` row already
  holds the flip's verdict, which is read back off the row rather than re-inferred. The boot capture
  writes nothing.

The boot capture takes **one snapshot of the whole status directory, before the first session is
relaunched**: every `claude` start sweeps that directory, so restoring the first row would destroy
the evidence for every row still behind it in the loop. That sweep is also why capturing at the flip
beats inferring at boot on the graceful path — on a deploy roll another pod's restore can delete this
pod's leftover file before this pod ever reads it.

The verdicts travel **by name** rather than stamped onto a snapshot the restore threads through,
because the restore re-reads the registry fresh under its own lock for every row
([registry-and-tmux.md](registry-and-tmux.md)) — a stamped snapshot is exactly the stale write that
re-read exists to avoid. The cost is that a crash *mid-restore* leaves the un-restored crash-path
rows' inferred verdicts nowhere on disk: the next boot re-infers them from a status directory the
relaunches have already swept, so those rows come back bare. The evidence is boot evidence, and that
is the price of not writing it down.

## Consuming it — the restore, and nowhere else

`Manager.restoreOne` computes the nudge from the verdict it was handed for that name and clears the
row's own field in the same two lines, above the skip-if-alive branch, so the clear is owed on
**every** restore path — including the one that launches nothing because the session is already
alive, and whatever the verdict was. Nothing records that a nudge was
delivered and nothing judges whether a session has resumed yet: the evidence is recomputed at the
next shutdown or boot, so a session interrupted twice is nudged twice.

The manager decides **whether**; `internal/setup` owns **what**. The launcher seam carries a bool
rather than a prompt, so no second call site can invent a wording, and `BuildClaudeCommand` honours
it on a `--resume` alone ([../setup/claude-launch.md](../setup/claude-launch.md)) — which makes
"never on a fresh launch" structural rather than a call-site convention. Three paths are therefore
un-nudged by construction:

- **a fresh create**, which opens a conversation there is nothing to carry on;
- **the resume→fresh fallback** (D049), where a `--resume` that did not survive relaunches fresh
  keeping the slot: that session has no transcript to continue.

Headless sessions never see it either — they are not in the tmux registry and are not restored at
boot ([headless-engine.md](headless-engine.md)).

Like `was-running`, the evidence is an internal restore signal: it is never projected onto a session
view, a status snapshot, a `kc` rendering or any northbound field.

## The wording is fixed

The text ships character for character as `restoreNudge` in `internal/setup/claude.go`, and it is
built against constraints that are not obvious from reading it. A model told only that it was
interrupted **adopts the interruption as its new task**, so the text supplies both a reason the
restart needs no looking into and an explicit order not to investigate it, and anchors the model to
its own transcript rather than to the message. Failure vocabulary (crash, killed, error) invites
diagnosis, and a conditional opener implies verification work. Do not reword it.
