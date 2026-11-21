# Claude sessions

A session is one Claude conversation running inside the environment, with a name and a working
directory. An environment can hold several at once, and they outlive the terminal you started them
from.

## Names

Sessions are named `claude`, `claude-2`, `claude-3`, … — the lowest free name is assigned when a
session is created. The scheme is **shared**: a name belongs to exactly one session, whatever kind
it is, so `claude-2` is never ambiguous. When a session ends, its name becomes free again.

## Titles

A name says *which* session; a **title** says what it is about. Every session carries one, and it is
what KubeCoder labels a session with wherever sessions are listed — `kc session list`, the picker's
**Reconnect** tab, `kc session status`, Telegram's **Sessions** screens, and the
[MCP session tools](../using/automation.md#the-tools).

The title is read out of the session's own Claude transcript, by a port of **Claude Code's own
`/resume` algorithm** — the same precedence rules over the same file. In practice that is the title
Claude has given the conversation where there is one, and a line of the conversation's own text
otherwise. It is not guaranteed to be character-for-character what `/resume` itself would show for
the same conversation.

**A session with nothing to read a title from carries its name instead** — `claude`, `claude-2`, …
A brand-new session, and a headless one that has neither resumed a conversation nor been sent a
prompt, both read as their own name until there is a conversation to name them. That is why a title
is never blank, and never something you have to handle the absence of.

**The title is not a handle.** The **name** is: every `kc session` verb, every MCP tool and every
button takes the name.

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
| Title | what the conversation is about — [the session's title](#titles), on either kind |

Unlike the picker, it **hides no session**: headless sessions are listed beside interactive ones,
which makes it the one place you see everything `status`, `send` and `end` can act on. That is what
the `Mode` column is for — it is on every row precisely so the two kinds are never confused.

**`Title` is the last column, and on a terminal it is shortened to fit.** A title too long for the
space left on the line is cut so the row ends at the right-hand edge of your screen, with a `…`
marking where the rest was. Only the text on screen is shortened — no row is dropped, no other
column is touched, and the session is not renamed. Two cases print the title whole anyway: a window
so narrow that fewer than 20 columns are left over for the title (the row then runs past the edge,
rather than showing a stub that names no session), and output going anywhere but a terminal — a
pipe, a redirect, a file. `--output=json` is never shortened either: its `title` field is always the
whole title.

With no sessions at all it prints `no sessions` — and `--output=json` prints `[]` — exiting **0**
either way, because an empty environment is not an error. In a script, prefer `--output=json`: it
emits the list as a JSON array, so nothing has to parse the columns. `--output` takes `json` or
`human` (what you get with the flag left off) and nothing else — `--output=yaml` is a usage error,
one line on stderr and exit **2**, rather than the columns you did not ask for.

[`kc session status <name>`](../reference/cli/kc-session-status.md) is the same facts for **one**
session, a line each: its name, mode, **State**, directory, last activity and **Title** — for either
kind. **Its `State` line is not the list's `running`/`stopped`**: for an interactive session it is
`Connected` or `Not connected`, which says whether a terminal is attached; for a headless one it is
`Working` while a turn is in flight, and that session's own headless status otherwise. A headless
session then adds its own below those: its status, its turn counter,
[Claude's own session id](#what-survives-a-pod-restart), and its agent and model. `--output=json`
emits the raw snapshot instead.

### Driving an interactive session

```sh
kc session                    # the smart default: reconnect to what is here, or start fresh
kc session --new              # always start a fresh session, never open an existing one
kc session --ui               # always the picker, two tabs: New | Reconnect
kc session attach claude-2    # attach a named live session in this terminal (never creates one)
kc session list               # the read-only list above
```

`kc session` on its own decides by what is **running in the directory you are standing in** and not
already open in another terminal. **Nothing** → a fresh session starts there, straight away.
**One or more** → the picker opens on its **Reconnect** tab with the most recently active session
*from your directory* already highlighted, so a single Enter opens it — and the rest of the
environment's sessions are one arrow key away. (A *stopped* session in the directory counts as
nothing: the automatic path never opens a dead session.)

A session you **already have a terminal attached to** counts as nothing as well, so `kc session`
starts a fresh one rather than opening that session a second time. This is deliberate: a second
terminal on one session is a *mirror*, not a second independent view — both terminals share one
window, and tmux resizes it to fit whichever attached most recently, so the terminal already sitting
in the session gets reflowed under you. The same goes if *every* running session in the directory is
already attached: the count is nothing, so you get a fresh session. When a second terminal on a
session **is** what you want, ask for it by name — `kc session attach <name>` attaches whether or not
the session is already open elsewhere.

If `kc session` starts a fresh session where you expected it to reconnect to one, this rule is
usually why: something is still attached to it. A VS Code panel whose window went away stops counting
[within a few minutes](#a-window-that-goes-away-loses-its-panels); a terminal you attached over
`kubectl exec` or `ssh` and then killed does not, and counts until the pod restarts.

#### The picker

`kc session --ui` always opens the picker, whatever is running; bare `kc session` opens the same one
when your directory has something to reconnect to. It holds **two tabs**, both live at once:

| Tab | What it offers |
| --- | --- |
| **New** | the environment's known project folders — Enter starts a session in the highlighted one |
| **Reconnect** | the environment's live *interactive* sessions that no other terminal has open — Enter opens the highlighted one |

A **Reconnect** row is headed by the session's [title](#titles), with how long ago it was last
active and its folder beneath — so the tab reads as a list of conversations rather than of slots.

A **New** row is any folder holding a `CLAUDE.md` that git **tracks** — anywhere inside a repository,
not just at its root. The repositories searched are the ones
[`.kubecoder/config.yaml`](../reference/config-yaml.md) names *and* every other git repository sitting
directly under `/work`, so a repository you cloned inside the pod yourself shows up too: the list is
rebuilt every time the picker opens, with nothing to apply and no restart. One cloned under
`/work/scratch/` is a level too deep and is not listed, which is why that is [where a repository you
only need for a while goes](persistence.md#work-your-checkouts). Two things do not count — a
`CLAUDE.md` git does not know about, and a differently-spelled name (`claude.md`, `CLAUDE.md.bak`).
So if a folder you expected is missing, the first thing to check is whether its `CLAUDE.md` is
actually in the repository. The one exception is the folder a session starts in when nothing names one
— the environment's own project: it is always listed, at the top when it has no tracked `CLAUDE.md` of
its own, and never twice.

The two entry points differ in where they drop you — and, with it, in which session Reconnect starts
on. `--ui` always opens on **New**, and arrowing over to Reconnect leaves the cursor on the most
recently active session in the **whole environment**. Bare `kc session` opens on **Reconnect**, with
the cursor on the most recently active session in **your** directory.

`←`/`→` switch tabs, `↑`/`↓` move within the selected one, `Home`/`End` jump to the first and last
row, **Enter** chooses, and **Esc cancels**. **New** is how you start one, Esc is how you leave.

**The mouse works, and a single click commits.** Clicking a row does what Enter on it does: on **New**
it starts a session in that folder, on **Reconnect** it opens that session. There is no second click
and no confirmation, so a stray click starts or opens something. The whole line is the target, not
just the text on it, and the `❯` marker follows the pointer, so you can see which row you are about
to hit before you press it — the highlight stays where your arrow keys left it. Clicking a tab label
switches tabs, and the scroll wheel moves through the rows one at a time. Clicking anywhere else —
the footer, the `↑`/`↓` markers, the empty space — does nothing.

**Selecting text inside the picker needs Shift.** While the picker is open the mouse belongs to it
rather than to your terminal, so a plain click-and-drag does not select. Holding Shift while you drag
is what most terminals fall back to; exactly how that behaves is your terminal's business, and tmux's
if you are inside it.

Two things about the **Reconnect** tab. It spans **every folder** in the environment, not just the
one you are standing in, so it is how you get back to a session you left in another repository. And
it only ever offers **live** sessions — a **stopped** one never appears there, because nothing on
that path can bring a dead session back. Stopped sessions are still in `kc session list`, which
lists every session there is; that is where to look for one.

The picker takes over the terminal while it is open and hands the screen back when it closes —
whatever was scrolled up behind it is still there afterwards, and the picker leaves nothing of its
own. The mouse goes back to the terminal when it closes too, so Shift is only ever needed while the
picker is on screen.

#### From a script, with no terminal

`kc session --ui` **refuses**: it prints what to run instead and exits **1**, since the UI is
precisely what you asked for. **`kc session --attach` refuses the same way** — it needs a terminal
to attach *in*, so without one it prints a line on stderr and exits **1** rather than leaving behind
a session the caller has nowhere to put. **So does `kc session attach <name>`** — it exists to put
you *in* a session and there is nowhere to put you, so it waits for the named session as it always
does and then refuses on stderr, exit **1**, having attached nothing. **None of the three creates
anything, and none disturbs the session it named**: each wants something that only exists on a
terminal, so without one it says so instead of quietly doing something else. Bare `kc session` and
`kc session --new` keep working, and with no terminal they do the **same** thing — both **create a
fresh session** in the current directory (or `--cwd`), whatever is already running there. Three
consequences to write a script around:

- `kc session` no longer opens the session sitting in that folder; it starts another one beside it.
  A loop over it **accumulates** sessions.
- **Drop `--attach` from anything that runs without a terminal** — a script, or a `tasks.json` entry
  invoked outside one. It gets the refusal and no session at all, so a caller that carries the flag
  and ignores the exit code ends up with nothing to work with.
- **There is no way to attach an existing session without a terminal**, by name or otherwise. What a
  script can do instead is *look* — `kc session list` for what is there,
  [`kc session status <name>`](../reference/cli/kc-session-status.md) for one of them — and, when it
  needs to actually drive a conversation, use a [headless session](#driving-a-headless-session),
  which is the kind built for having no terminal at all.

### Which directory a new session starts in

**Creating a session no longer asks you where.** Bare `kc session` and `kc session --new` launch in
the directory you are standing in — or in `--cwd <path>` when you pass one. Nothing prompts, and
there is nothing to dismiss.

**`kc session`'s `--cwd <path>` is read relative to your shell's current directory**, the way `cd`
is; an absolute path is used as given:

```sh
cd /work/MyRepo
kc session --new --cwd sub             # launches in /work/MyRepo/sub
kc session --new --cwd /work/Other     # launches in /work/Other
```

**`--new` is what makes those two lines unconditional.** `--cwd` says *where* a session launches, not
*whether* one does — bare `kc session` still decides that on what is running in the directory you are
standing in, never on `--cwd`. So on a terminal, in a repository that already holds a running
session, bare `kc session --cwd sub` opens the Reconnect picker rather than launching anything in
`sub`; the folder you named survives only as the **New** tab's preselected row. Reach for `--new`
when you mean "start one, and start it *there*".

**The `--cwd` on [`kc session create-headless`](#driving-a-headless-session) is a different flag and
does not follow this rule** — a relative path there is read from `/work`, not from where you are
standing. The two are spelled the same and mean different things; the headless one is covered in its
own section below.

The folder list is the picker's **New** tab, and that is the only place it appears. With no `--cwd`,
the folder you are standing in is always on it: highlighted already when it is one of the
environment's known project folders (so a single Enter launches where you are), and
listed as **Current folder** when it is not. Name a *different* folder with `--cwd` and the tab aims
there instead — that folder is preselected, and shown as **Requested folder** when it is not one of
the known ones.

**`--omit-current-folder` leaves the *Current folder* row off the tab**, so it offers only the
environment's own folders. It is for running `kc session` from somewhere that is not worth starting a
session in — which is exactly why VS Code's *Start Claude Session* command
[passes it](tunnel.md#the-kubecoder-commands). It removes only that row: a *Requested folder* row — a
folder you named with `--cwd` and are not standing in — is left alone, and so is anything on the
**Reconnect** tab. In an environment with no known folders at all it can leave the tab empty, which
reads `no repositories found`; the flag is never refused or quietly ignored to avoid that.

Two consequences before you hit a key there:

- **Esc cancels the create.** Not "launch in the current folder" — the picker closes, having started
  **nothing**. If you dismiss it and then go looking for your session, that is why there isn't one.
- **The folder you pick is where the session launches**, which need not be your shell's current
  directory.

**Where the session opens may not be the terminal you typed in.** By default these commands
**signal your editor** rather than taking over the terminal: the session opens as a panel there, the
command prints `Opening session "claude-2" in VS Code…`, and exits.

**Which** window gets that panel depends on where you ran the command:

- **From a terminal inside a VS Code window** — the panel opens in **that window only**. Other
  windows connected to the same environment are left alone. One exception, below: a terminal that
  outlived a reload of its own window.
- **From anywhere else** — Telegram, or a plain pod shell — the panel opens in **every** connected
  window.

When no window opens the session, the command **falls back to attaching in the terminal you ran it
from**, so it always does something useful. That happens when **no window is connected** to the
environment at all, and also when the terminal you typed in belongs to a window that is no longer
listening. Note it is the *windows* that decide this, not where you are standing: run `kc session`
from a pod shell while a window is attached and you still get a panel, in every connected window.

**A terminal that outlived a reload of its own window is the awkward one**, and it goes one of two
ways. It may still point at the window it was created in — which no longer answers to that identity,
so the command falls back and attaches right here. Or it may have lost the pointer altogether, in
which case the panel opens in **every** connected window, exactly as it would from a pod shell.
Neither does any harm, and both are obvious once you see them. A **fresh terminal** in the window
you want the panel in ends the ambiguity; `kc session attach <name>` reaches the session either way.

That fallback is the default, not the rule. Two flags override it, on `kc session` in every form —
bare, `--new` and `--ui` alike:

| Flag | Effect |
| --- | --- |
| `--attach` | Attach **here**, in this terminal, whatever the editor is doing. No panel is opened. It **needs a terminal**: with none it refuses (one stderr line, exit **1**) and creates nothing. |
| `--no-attach` | Signal the editor, and **never** attach here — when no window opens the session it says so, and names what to do instead, rather than grabbing your terminal. |

`kc session attach <name>` is the exception: it attaches in the calling terminal and nowhere else (it
is what the editor's own panels run), and it never creates a session. It takes neither flag — and it
needs a terminal just as `--attach` does, refusing without one.

**One command to bind, everywhere: `kc session --ui --attach`.** It is the one entry point worth
wiring to a keybinding — in any environment, from any folder. The picker's **New** tab chooses where
a fresh session launches and its **Reconnect** tab reaches anything already running, so the command
does not depend on the directory it was invoked from; `--attach` then puts the result in the terminal
that ran it. One global entry does the job of all of them.

**In VS Code you do not have to wire it at all.** The extension already ships it as *KubeCoder: Start
Claude Session* on the command palette, and as a button in the terminal panel's title bar —
[the KubeCoder commands](tunnel.md#the-kubecoder-commands).

From Telegram, the **Sessions** view on a running environment lists the interactive ones, one row
each, labelled with its [title](#titles), plus **Start new**. It updates itself as sessions come and
go and as their titles move, so there is nothing to refresh. Headless sessions sit one screen
across, behind a **Headless (n)** button that appears only when the environment has any. Tapping a
row on either screen opens that session's own screen — its name and state, its title, its folder and
how long ago it was last active — and that is where **Stop** lives.

**Start new** does ask **where**, and it asks almost always — unlike `kc`, where the folder list only
appears on `kc session --ui`'s **New** tab. Tapping it opens a **Launch folder** screen listing the
environment's project folders — **one row is enough**, so
the ordinary single-repo environment gets a one-row picker rather than an immediate session. Only an
environment with *no* candidate folder skips it and starts straight away.

And it holds the same trap: the picker's only other control is **« Back**, which returns you to the
Sessions list having created **nothing**. Backing out of the screen is not "start it anyway".

### Driving a headless session

```sh
name=$(kc session create-headless --cwd myrepo)
echo "summarise the failing test" | kc session send "$name"
kc session end "$name"
```

**`create-headless --cwd` is read relative to `/work`**, not to your shell's current directory — so
`--cwd myrepo` is `/work/myrepo` wherever you run it from, and an absolute path is used as given.
This is the one place the flag differs from [`kc session`'s
`--cwd`](#which-directory-a-new-session-starts-in), which resolves against the directory you are
standing in. Nothing checks the folder as the session is created, so a mis-resolved path that happens
to *exist* silently becomes the session's directory rather than failing. One that does **not** exist
fails later instead: `create-headless` still prints you a name, and the first `send` to that name
dies with a spawn error — so an otherwise unexplained `send` failure is worth tracing back to the
`--cwd` the session was created with. A
[sandboxed](../using/automation.md#boxing-what-a-session-can-write) session is the exception: its
folder must exist at create, or nothing is created.

Three rules matter:

- **One message in flight, no queue.** A `send` to a session that is still working is **refused**,
  not queued. Wait for the turn to finish, or interrupt it. Over the MCP adapter a send can instead
  [join the turn that is running](../using/automation.md#the-tools).
- **[`kc session interrupt`](../reference/cli/kc-session-interrupt.md)** kills the turn that is
  running and hands the session back idle. It does nothing to an idle session.
- **An idle headless session is reaped after an hour.** Its name is released and its log deleted.
  Any activity resets that clock, and a session that is mid-turn is never reaped out from under
  itself.

## What survives a pod restart

Every pod restart — a Stop and Start, a [Restart](restart.md), a node moving the pod — cuts the
same line:

| | Interactive | Headless |
| --- | --- | --- |
| Survives a restart | **Yes.** The environment keeps a durable record of them and relaunches every one on the way back up, resuming where it left off. If a session cannot be resumed, its slot is kept and a fresh session takes its place under the same name. | **No.** They live in the worker's memory, and the restart takes them — the session, and its log with it. |

A **Reset** is harsher than a restart: it wipes the durable record too, so the environment comes back
with no sessions at all. See [the lifecycle page](lifecycle.md#reset).

**An environment with no sessions starts with none.** A brand-new environment, and one whose
sessions you have all ended, come up empty and wait for you to open the first one.

### A session interrupted mid-task is told to carry on

A restart that lands while Claude is **working** cuts the turn off mid-flight. So an interactive
session that was busy comes back with more than its transcript: the environment hands the resumed
Claude one message as its first turn, and Claude answers it like anything you would have typed.

> Automated platform notice: your environment was restarted mid-task — routine infrastructure, not
> the operator stopping you, and not caused by your work. The cause is already known and handled; do
> not investigate the restart or check logs or events. Continue your original task from where the
> transcript leaves off.

You will find it in the transcript, above whatever the session did next. It is worded to send the
model straight back to the work it was on rather than off diagnosing the restart, which is what a
model told only "you were interrupted" tends to do instead.

**Only sessions that were genuinely mid-work get it.** That means the model was in the middle of a
turn, or its turn had finished with a background command it was still tracking — a command that dies
with the pod, so its result never arrives. Three cases deliberately get no such message:

- a session **sitting idle** at the prompt, which lost nothing to the restart;
- a session that had finished its turn and was **waiting on you** — a question or a permission
  prompt is still there when you come back, and answering it is yours to do, not the platform's;
- a session that **could not be resumed** at all, and so came back as the fresh replacement in the
  same slot: it has no conversation to carry on.

**When the environment cannot tell, it says nothing** — every way the check can come up short leaves
the session un-nudged rather than nudged wrongly. And nothing is remembered about the message
afterwards: it is worked out afresh at every shutdown and every boot, so a session interrupted twice
is told twice.

### A session can ask to be nudged before a restart it expects

The other way a session comes back with a first turn is that it **asked for one**. An agent that is
about to do something it expects will bring the environment down calls the in-pod
[`queue_resume_nudge` tool](../using/automation.md#the-tools-an-agent-inside-an-environment-already-has)
first. The request goes into the environment's durable session record before the tool answers, so it
is already on disk when the restart lands.

That session comes back resumed, with a shorter message than the interrupted one:

> Automated platform notice: the environment restart you queued a resume nudge for has happened.
> Continue your original task from where the transcript leaves off.

It says less on purpose: this restart is the one the session expected, so nothing tells it the
restart was routine infrastructure or unrelated to its work.

- **A queued request wins.** A session that queued one *and* was working when the restart landed
  gets this message rather than the interrupted one above.
- **It fires at the next restart, whichever one that is.** There is no expiry and no way to cancel
  it, so a restart the session did not have in mind spends it just the same. Delivering it clears
  the request, and the restart after that is an ordinary one again.
- **Only the session that asked gets it.** An agent cannot queue a nudge for another session.
- **A headless session cannot queue one.** The tool refuses it — and a headless session does not
  come back from a restart anyway.
- **A Reset takes it** along with the record it lives in, as it takes the sessions themselves.

A session that **could not be resumed** gets no message either way: it comes back fresh in the same
slot, with no conversation to carry on.

### Picking a headless conversation back up

What the restart takes from a headless session is the **session**, not the **conversation**. Claude
keeps the conversation itself under a *session id*, on the shared home — so a new headless session
can pick it back up:

```sh
kc session status claude-2                                        # ... Session ID: 4f1c8e02-...
kc session create-headless --cwd myrepo --resume 4f1c8e02-...
```

Two things make that work, and both are easy to get wrong:

- **Resume from the directory the conversation ran in.** Claude files its conversations per project
  folder, so a resume launched somewhere else is not looking where your conversation is. Give
  `--resume` the same `--cwd` the original session had.
- **Do not confuse the name with the id.** The **name** (`claude-2`) is what `create-headless` prints
  and what every other `kc session` verb takes — and it is handed to the next session as soon as this
  one is gone. The **session id** is Claude's own, and it is the only thing `--resume` accepts. For a
  headless session it shows up in `kc session status <name>` and in the `--output=json` of both
  `status` and `list` — from the moment of create if you passed `--resume`, since that is the
  conversation it is already on, and otherwise as soon as the first turn starts producing output. A
  session started fresh and never sent a prompt has no id yet. (An *interactive* session's `status`
  shows no id; this is a headless-only field.)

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

## What VS Code restores

The environment ships a small VS Code extension, installed automatically into whichever VS Code
server you attach to. (The other one — [the desktop extension](../using/vscode-desktop.md), which
lists the whole fleet — is separate, and you install that one yourself.) When your editor connects to the pod, it opens **one terminal panel per live
interactive session**, freshly attached with `kc session attach`. That is the whole of what it restores, though not the whole of
what it does: it also contributes the window-title variables, puts the environment's errors and
warnings on a [status-bar indicator](tunnel.md#once-you-are-attached), and adds
[the KubeCoder commands](tunnel.md#the-kubecoder-commands) to the palette. The three parts of the
restore are:

- **It reopens panels. It does not create sessions.** If the pod restarted, the sessions it attaches
  are the ones the environment itself brought back. If there are none, you get no panels; nothing on
  this path revives a headless session or invents an interactive one. (Starting one *is* something
  the extension offers — but as a command you press, never as part of a restore.)
- **Interactive sessions only.** A headless session never gets a panel: it has no terminal to attach
  to, so there is nothing to reopen. Only the sessions you could have attached yourself come back.
- **The panels it opens at startup are scoped to your open folders.** A session gets a panel when its
  working directory sits inside one of the workspace folders you have open. With **no** folder open,
  every live interactive session gets one. They are ordered by name (`claude`, `claude-2`, …
  `claude-10` — in that order, not alphabetically), and the first one takes focus.

A session that already has a panel open is never opened twice, and the panels are *transient* — VS
Code will not resurrect them as dead shells after a window reload; the extension reopens the live
ones instead.

**What a panel is, exactly.** It runs `kc session attach` as its **own process** — there is no shell
inside it. Two things you may notice follow from that:

- **The tab is titled by Claude**, not by the session name. Claude Code retitles it as it works, so
  the tab tells you what that session is doing rather than reading `claude`, `claude-2`, ….
- **Nothing lands in your shell history.** The attach is never typed into a shell, so it does not
  appear in `~/.bash_history`.

When you leave the session the attach ends with it, and since that attach **is** the panel's whole
process, VS Code closes the tab rather than leaving a dead shell sitting there.

If the attach cannot reach the session it writes the reason into the panel and exits non-zero
instead — a session that never came up within its ten-second wait is the one you are most likely to
meet. Whether the tab lingers long enough to read that message is up to your VS Code. So if a panel
appears and vanishes, run `kc session attach <name>` in a terminal: same attach, same message, in
something that stays put.

**A session created later gets a panel too — and by a different rule.** Start one from Telegram, or
with `kc session` in a plain pod shell, and a panel for it appears on its own in **every** connected
window; start one from a terminal **inside** a window and only that window gets it. Either way that
path deliberately drops both of the startup rules: it **never steals your focus**, and it is **not**
folder-scoped — a session whose directory lies outside every folder you have open still opens, in
its own directory. The scoping above is about which sessions are worth reopening when a window comes
up; a session you *just started* is one you are obviously waiting for.

### A window that goes away loses its panels

While your editor is connected it keeps telling the environment which sessions it has panels on.
Half a minute after that stops, the environment **detaches the terminal behind each of those
panels**. The panel *is* the attach, so the panel goes with it. Close the window and the telling
stops at once, so its panels go about half a minute later. A window that goes away without closing —
the laptop sleeps, the network drops — gets three minutes to answer again before the telling stops,
so its panels go within about three and a half minutes.

**A window you only left in the background keeps its panels.** VS Code wakes a window left in the
background only about once a minute, and it answers only then; the three minutes ride out two missed
wake-ups.

**What you lose is the tab, not the work.** Detaching leaves the session, Claude and the whole
scrollback exactly as they were. Reconnect and you come back to a window with no session panels;
reopening them is yours to do — **KubeCoder: Restore Session Terminals** on the palette re-runs the
restore above, or `kc session` reaches a particular one. Either way you land in the same conversation
you left.

**What it buys is that a session nobody is watching says so.** An abandoned attach left alone sits
there looking connected indefinitely, and everything that reads it gets it wrong:
[`kc session status <name>`](#seeing-what-is-there) reports `Connected`, [the picker](#the-picker)'s
**Reconnect** tab hides the session as already open, and bare `kc session` in its directory therefore
starts a second session beside it rather than reconnecting. Detaching is what makes all three honest,
and it is why the wait is no longer than a background window needs: past that, holding the tab would
only delay the reconnect this exists to fix.

**One kind of stale terminal is left alone, deliberately.** The environment only detaches terminals
VS Code itself opened. It has no way to tell whether anyone is still on the other end of a
`kubectl exec` or an `ssh`, and cutting one would throw you out of a live shell — so a session you
attached that way and then killed the connection on keeps reporting itself connected until the pod
restarts, and bare `kc session` in its directory keeps creating duplicates. Reach that session by
name with `kc session attach <name>` in the meantime.
