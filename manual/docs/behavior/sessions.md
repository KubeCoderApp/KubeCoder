# Claude sessions

A session is one Claude conversation running inside the environment, with a name and a working
directory. An environment can hold several at once, and they outlive the terminal you started them
from.

## Names

Sessions are named `claude`, `claude-2`, `claude-3`, … — the lowest free name is assigned when a
session is created. The scheme is **shared**: a name belongs to exactly one session, whatever kind
it is, so `claude-2` is never ambiguous. When a session ends, its name becomes free again.

## The two kinds

**Interactive** sessions run Claude in a terminal (a `tmux` session inside the pod). You attach a
terminal to one and talk to it; detach, and it keeps running. This is what you get from
[`kc session`](../reference/cli/kc-session.md) and from Telegram.

**Headless** sessions have no terminal. They are driven programmatically — you send a prompt, the
turn runs, you get the response back — which is what makes them the shape automation uses. Create
one with [`kc session create-headless`](../reference/cli/kc-session-create-headless.md), drive it
with [`kc session send`](../reference/cli/kc-session-send.md).

Both kinds answer to [`kc session list`](../reference/cli/kc-session-list.md),
[`kc session status <name>`](../reference/cli/kc-session-status.md) and
[`kc session end <name>`](../reference/cli/kc-session-end.md) — `end` is idempotent, so ending a
session that is already gone is fine.

### Seeing what is there

```sh
kc session list                 # every session, both kinds
kc session list --output=json   # the same list, machine-readable
```

`kc session list` is the **read-only** view: it lists sessions and opens nothing. One row each, most
recently active first:

| Column | What it says |
| --- | --- |
| Session | the name — what every other `kc session` verb takes |
| Mode | `interactive` or `headless` |
| State | `running` or `stopped` |
| Directory | where the session is working |
| Last activity | how long ago it was last active (`5 minutes ago`) |
| Summary | a short hint at what the conversation is about, where one can be derived — interactive sessions only |

Unlike the picker, it **hides nothing**: headless sessions are listed beside interactive ones, which
makes it the one place you see everything `status`, `send` and `end` can act on. That is what the
`Mode` column is for — it is on every row precisely so the two kinds are never confused.

With no sessions at all it prints `no sessions` — and `--output=json` prints `[]` — exiting **0**
either way, because an empty environment is not an error. In a script, prefer `--output=json`: it
emits the list as a JSON array, so nothing has to parse the columns.

### Driving an interactive session

```sh
kc session                    # the smart default: create, open, or offer a picker
kc session create             # always creates, never opens an existing session
kc session reconnect          # always the picker (which can also start a new session)
kc session attach claude-2    # attach a named live session in this terminal (never creates one)
```

`kc session` on its own decides by what is **running in the directory you are standing in** and not
already open in another terminal: nothing → start a fresh session; exactly one → open that one; more
than one → show the picker. (A *stopped* session in the directory counts as nothing — the automatic
path never opens a dead session, though the `reconnect` picker does list it.)

A session you **already have a terminal attached to** counts as nothing as well, so `kc session`
starts a fresh one rather than opening that session a second time. This is deliberate: a second
terminal on one session is a *mirror*, not a second independent view — both terminals share one
window, and tmux resizes it to fit whichever attached most recently, so the terminal already sitting
in the session gets reflowed under you. The same goes if *every* running session in the directory is
already attached: you get a fresh session, which is what the picker would have offered anyway. When a
second terminal on a session **is** what you want, ask for it by name — `kc session attach <name>`
attaches whether or not the session is already open elsewhere.

`kc session reconnect` is a picker, not the read-only list above: alongside the sessions it offers
**Start new session**, and in a directory with no sessions at all that — with *Exit* — is all it
offers. The picker takes over the terminal while it is open and hands the screen back when it
closes — whatever was scrolled up behind it is still there afterwards, and the picker leaves nothing
of its own. Run it without a terminal (from a script, say) and it prints the list and exits **1**
rather than opening anything. From a script, reach for the verbs that each do one thing:
`kc session list` to see what is there, `kc session attach <name>` to attach a named one.

### Which directory a new session starts in

Any command that **creates** an interactive session — `kc session create`, `kc session`'s create
branch, and the picker's *Start new session* — first asks **where**. It offers a short list of the
environment's known project folders, with the one you are standing in preselected when it is among
them, so a single Enter launches where you already are.

Two consequences worth knowing before you hit a key:

- **Esc cancels the create.** Not "launch in the current folder" — the command exits quietly, having
  started **nothing**. If you dismiss the picker and then go looking for your session, that is why
  there isn't one.
- **The folder you pick is where the session launches**, which need not be your shell's current
  directory.

Pass **`--cwd <path>`** to skip the picker entirely and launch there. With no terminal (a script) or
no candidate folders, there is no picker either — the session starts in the current directory.

**Where the session opens may not be the terminal you typed in.** By default these commands
**signal your editor** rather than taking over the terminal: if a VS Code window is attached to the
environment, the session opens as a panel *there* and the command prints `Opening session "claude-2"
in VS Code…` and exits. With no editor listening — a bare pod shell — it falls back to attaching in
the terminal you ran it from, so the command always does something useful.

That fallback is the default, not the rule. Two flags override it, on `kc session`, `kc session
create` and `kc session reconnect`:

| Flag | Effect |
| --- | --- |
| `--attach` | Attach **here**, in this terminal, whatever the editor is doing. No panel is opened. |
| `--no-attach` | Signal the editor, and **never** attach here — if nothing is listening it says so rather than grabbing your terminal. |

`kc session attach <name>` is the exception: it always attaches in the calling terminal (it is what
the editor's own panels run), and it never creates a session.

From Telegram, the **Sessions** view on a running environment lists them and gives you **Start new**,
plus **Stop** and **Clear** per session. *Clear* relaunches the session under the same name in the
same directory with a clean context — one fresh session in the same slot.

**Start new** asks the same *where* question `kc` does, and it asks it almost always: tapping it
opens a **Launch folder** screen listing the environment's project folders — **one row is enough**, so
the ordinary single-repo environment gets a one-row picker rather than an immediate session. Only an
environment with *no* candidate folder skips it and starts straight away.

And it holds the same trap: the picker's only other control is **« Back**, which returns you to the
Sessions list having created **nothing**. Backing out of the screen is not "start it anyway".

### Driving a headless session

```sh
name=$(kc session create-headless --cwd work/myrepo)
echo "summarise the failing test" | kc session send "$name"
kc session end "$name"
```

Three rules matter:

- **One message in flight, no queue.** A `send` to a session that is still working is **refused**,
  not queued. Wait for the turn to finish, or interrupt it.
- **[`kc session interrupt`](../reference/cli/kc-session-interrupt.md)** kills the turn that is
  running and hands the session back idle. It does nothing to an idle session.
- **An idle headless session is reaped after an hour.** Its name is released and its log deleted.
  Any activity resets that clock, and a session that is mid-turn is never reaped out from under
  itself.

## What survives a pod restart

Every pod restart — a Stop and Start, a `full-sync`, a node moving the pod — cuts the same line:

| | Interactive | Headless |
| --- | --- | --- |
| Survives a restart | **Yes.** The environment keeps a durable record of them and relaunches every one on the way back up, resuming where it left off. If a session cannot be resumed, its slot is kept and a fresh session takes its place under the same name. | **No.** They live in the worker's memory, and the restart takes them — the session, and its log with it. |

What the restart takes from a headless session is the **session**, not the **conversation**. Claude
keeps the conversation itself under a *session id*, on the shared home — so a new headless session
can pick it back up:

```sh
kc session status claude-2                                        # ... Session ID: 4f1c8e02-...
kc session create-headless --cwd work/myrepo --resume 4f1c8e02-...
```

Two things make that work, and both are easy to get wrong:

- **Resume from the directory the conversation ran in.** Claude files its conversations per project
  folder, so a resume launched somewhere else is not looking where your conversation is. Give
  `--resume` the same `--cwd` the original session had.
- **Do not confuse the name with the id.** The **name** (`claude-2`) is what `create-headless` prints
  and what every other `kc session` verb takes — and it is handed to the next session as soon as this
  one is gone. The **session id** is Claude's own, and it is the only thing `--resume` accepts. For a
  headless session it shows up in `kc session status <name>` (and its `--output=json` snapshot) as
  soon as the first turn starts producing output — a session that has never been sent a prompt has no
  id yet. (An *interactive* session's `status` shows no id; this is a headless-only field.)

**If the pod restarted before you wrote the id down, it is not lost.** Claude keeps its transcripts
under `~/.claude/projects/` — one directory per working directory it has ever run in, and inside it
one file per conversation, each **named for its session id**:

```sh
ls -t ~/.claude/projects/*/       # newest first: 4f1c8e02-....jsonl, ...
```

`~/.claude` is on the **shared home** — the *one* home mounted into every KubeCoder environment on
the host, which is why your Claude login follows you from environment to environment. Two things
follow from that, and the second one is the reason to read the listing carefully:

- **The transcripts outlive the environment.** A restart leaves them standing — which is exactly why
  `--resume` works across one — and so do a Reset and a Delete: they are not part of the
  environment's own storage.
- **The listing is not scoped to your environment.** It shows the conversations of *every*
  environment, bucketed by the directory they ran in — and two unrelated repositories checked out
  under the same directory name land in the same bucket. Pick by recency (`-t` above), or look inside
  the file, before you resume one.

What the restart destroyed is the mapping from `claude-2` to its id — not the conversation behind it.

A **Reset** is harsher than a restart: it wipes the durable record too, so the environment comes back
with no sessions at all. See [the lifecycle page](lifecycle.md#reset).

Whether an environment with no sessions **seeds one automatically** at startup is a deployment-wide
setting, not something `.kubecoder/config.yaml` controls. Where it is off, a fresh environment starts
with no sessions and waits for you to open one.

## What VS Code restores

The environment ships a small VS Code extension, installed into the tunnel automatically. When your
editor connects to the pod, it opens **one terminal panel per live interactive session**, freshly
attached with `kc session attach`. That is the whole job — and the halves of it are worth being
precise about:

- **It reopens panels. It does not create sessions.** If the pod restarted, the sessions it attaches
  are the ones the environment itself brought back. If there are none, you get no panels; nothing
  here revives a headless session or invents an interactive one.
- **Interactive sessions only.** A headless session never gets a panel: it has no terminal to attach
  to, so there is nothing to reopen. Only the sessions you could have attached yourself come back.
- **The panels it opens at startup are scoped to your open folders.** A session gets a panel when its
  working directory sits inside one of the workspace folders you have open. With **no** folder open,
  every live interactive session gets one. They are ordered by name (`claude`, `claude-2`, …
  `claude-10` — in that order, not alphabetically), and the first one takes focus.

A session that already has a panel open is never opened twice, and the panels are *transient* — VS
Code will not resurrect them as dead shells after a window reload; the extension reopens the live
ones instead.

**A session created later gets a panel too — and by a different rule.** Start one from Telegram, or
with `kc session` in some other terminal, and a panel for it appears in the connected editor on its
own. That path deliberately drops both of the startup rules: it **never steals your focus**, and it
is **not** folder-scoped — a session whose directory lies outside every folder you have open still
opens, in its own directory. The scoping above is about which sessions are worth reopening when a
window comes up; a session you *just started* is one you are obviously waiting for.
