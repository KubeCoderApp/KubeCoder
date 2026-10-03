# Driving environments from Telegram

The bot is the remote control: everything an environment does over its life — created, started,
stopped, restarted, deleted — can be driven from a chat on your phone, and the same chat is where the
environment's own news arrives. It is a private surface: the bot answers only a direct message from
an allow-listed chat, and drops everything else without a word.

Almost everything is a **button**. Commands take no arguments, and tapping one shows you the next
set of choices rather than acting directly — you never type an environment id at the bot.

When something the bot has to ask the controller for takes more than a moment — a repository search,
which can run to a good many seconds, a session start, a button on an environment's card — it raises
Telegram's **typing…** line in the chat header and keeps re-raising it until the answer is ready,
whether you typed or tapped. Quick answers arrive before the line ever appears, and after a slow one
it clears itself shortly after. Telegram gives the bot no way to switch it off on the spot, so treat
it as "something was running", not as a live progress bar.

## Getting around

Three plain buttons sit under the message box — **Create**, **Envs**, **Home** — and they are
the primary way in. The bar appears with the bot's intro message and then stays for the chat:

- **Create** — make a new environment (the flow below);
- **Envs** — the environment list;
- **Home** — a screen of its own carrying the five buttons the bar has no room for: **Create**,
  **Environments** (the same list **Envs** opens), **Timers** — every project's scheduled prompts
  ([below](#timers)) — **Capacity** — how full the node is: its memory usage against what it has,
  and a line per environment ([the view below](#the-capacity-view)) — and **Clients**
  ([the clients that hold a credential](#clients-that-hold-a-credential)).

The typed commands do the same jobs, and this is all of them:

| Command | Does |
| --- | --- |
| `/create` | the Create flow |
| `/ls` | the environment list |
| `/capacity` | the capacity view |
| `/clients` | [the clients that hold a credential](#clients-that-hold-a-credential) |
| `/start`, `/help` | the intro |

There is nothing to memorise beyond that: any other command, and any stray text the bot is not
expecting, just brings the intro back. (Deliberately, the bot registers no native Telegram `/`
command menu — the action bar is the menu.)

Back controls are always labelled exactly **« Back**, and take you one step up: from an
environment's card to the list you opened it from, from a session's screen to the list that screen
was opened from, from a confirm dialog back to the screen that raised it, from the launch-folder
picker back to the sessions it was opened from. The repository picker's **« Back** leaves the Create
flow and lands on the environment list. The four screens with nothing above them — the environment
list, the Timers list, the capacity view and the clients list — go back to **Home**, and the
**Stopped** list goes back to the environment list. Not every screen needs one: Home itself has
none, and the action bar is always there to move on with.

And you cannot get trapped, because a flow you are half-way through lives only while you are
answering it. Tapping **Create** mid-create starts the flow over; anything else — either of the
other two bar buttons, any typed command, any button on any other message — cancels the
half-finished create or rename and then does what you asked it to. So does anything that simply
arrives: when the bot posts a message of its own while a flow is waiting for you to type — an
environment coming up, an agent pinging you — that flow is cancelled too, and the bot tells you so
instead of acting on the next thing you type. Either way the half-finished flow applies nothing —
start it again when you are ready.

## Creating an environment

Tap **Create**. The bot shows your recently used repositories as buttons. For anything not in that
list, **type a name** — the bot answers straight away with a *Searching for …* line beneath what
you typed, and the ranked matches follow as a new message under it (the *Searching* line stays
put).

Either way, tapping a repository asks once — *Create an environment for `owner/Name`?* — behind a
**Yes, create** button, and **« Back** returns you to the list you tapped from. Every create is
confirmed, whether the repository came from recents or from a search, and even when the search
found exactly one match: a build is heavyweight and a single tap starts it, so naming the exact
repository is your last chance to catch a wrong pick.

The message then becomes the new environment's card, and updates itself as the build proceeds —
until the environment comes up, or fails with the reason.

If the node is full, the create is refused with a message telling you so — *Node X is at capacity
(running/cap). Stop or delete an env, then try again.* While scheduled timer runs hold [overflow
slots](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) above the limit, the
figures name them: *(9/8, 1 on a timer overflow slot)*. You stay in the flow, with the confirm still
above it: free a slot and tap **Yes, create** again, or **« Back** to pick a different repository.

A create is refused the same way when the node has no environment limit configured at all. Freeing a
slot will not clear that one: the message names the node and the
[`nodes` entry](../reference/controller-yaml.md#nodes) that has to be added, and the fix is a
deployment change rather than anything you can do from the chat.

## The environment list and the card

**Envs** lists your active environments as buttons — status icon, name, status, and `· recovery`
when the environment is in [recovery mode](../behavior/recovery-mode.md) — over **Create** and
**Stopped**, with **« Back** beneath them. Tap one to open its **card**.

Active means anything but cleanly stopped: running, starting, stopping, errored and the like, and
also a stopped environment that still reports a warning or an error or is in recovery mode, so a
problem stays in view. **Stopped** lists the rest, the stopped environments with nothing to report,
over a **« Back** to the environment list. A card's **« Back** returns to whichever of the two lists
you opened it from. With nothing active, the list says *No active environments.* and still offers
**Stopped**.

The icon on a row is the one that environment's card carries at the top, so a **running**
environment reporting a warning lists as ⚠️ rather than with the green tick — a problem you would
otherwise only find by opening the card is visible from the list. The status word beside it is
unchanged, so the row tells you both.

The list is ordered by the **name on the button** — the one you gave the environment where you have
[renamed](#rename) it, its id otherwise — ignoring case, and reading digits as numbers so `env2`
comes before `env10` rather than after it. Renaming an environment therefore moves it in the list.

The list is **live**: the bot rewrites it in place as environments change status, appear and
disappear, so it follows the fleet without your asking for it again. The **Stopped** list is live
the same way, so an environment that stops moves from one list to the other by itself. Tapping a row
turns that same message into the environment's card, and **« Back** turns it back into a list that
goes on updating. Tapping **Envs** a second time posts a fresh list further down the chat and stops
updating the older one — the bottom-most list is the live one, the same rule cards follow.

An environment whose record the controller could not read is **not** on the list, and a line under
the header names it: *⚠️ Not shown: `e-2` — record unreadable; the next listing retries.* Its
record is still there and the environment is not gone — the read failed this once. Tap **Envs**
again, or send `/ls`, to have another go. Several unreadable environments are all named on the one
line, the line shows on the **Stopped** list too, and where nothing else is left to list it sits
under *No active environments.* (or *No stopped environments.*). A list already on screen keeps the
row it last drew for that environment — the line appears on a list you ask for, not on one that is
updating itself.

The card is the environment's home screen:

- a status header — normally the environment's own status (**Provisioning**, **Running**,
  **Stopped**, **Error**, …), with **Recovery mode** beside it when it is in one, and the reason when
  there is one. A lifecycle moment puts a more specific word in place of the status — **Creating…**,
  **Ready**, **Stopped**, **Failed**, **Restarted** — but only until the card next refreshes itself,
  after which it reads the plain status again;
- the environment's name — and, when you have renamed it, the underlying id beneath it;
- what it is: `repository · branch · profile`;
- anything the environment is reporting — **errors** when it cannot run what you asked for,
  **warnings** for everything else ([what the two mean](../behavior/lifecycle.md#errors-and-warnings)).
  Each line is led by its own mark — ❌ for an error, ⚠️ for a warning — and a **running** environment
  carrying a warning swaps the green tick at the top of the card for that same ⚠️, so the header
  cannot read healthy while the body says otherwise;
- on a running environment, the exposed **port links** (tap to open); and, where this KubeCoder
  serves the file share at all, a `Files (SMB):` line carrying `\\<env-id>.home\work`, for
  [mounting its `/work` from your desktop](files.md);
- when a build failed, which setup step failed and the tail of its output, and (where the
  controller offers one) an **Open in Headlamp** link to the pod's logs.

A card is a Telegram message, and Telegram messages have a size limit, so **long sections are
clamped rather than allowed to overflow**: at most **three** port links are listed before a
`… and N more` tail, the issue and setup-failure sections have their own ceilings with the same
tail, and a failed step's output is shown as its **last** few hundred characters. A long error or
warning is cut in the **middle** rather than at the end — a `…` marks the gap, and its opening and
its closing sentence both reach you, so what it tells you to do is never the part that goes. The
reason beside the status at the top of the card is the newest error's own words, and is cut the same
way. Nothing is lost — the full picture is inside the environment — but do not read a card as an
exhaustive listing.

The card is **live**: the bot edits it in place rather than flooding the chat — both as the
environment moves through its lifecycle (ready, stopped, failed) and whenever one of the
moving parts it watches changes underneath it: the tunnel coming up, the SSH server becoming
reachable or going away, setup progress, the Claude
session opening or ending, a warning appearing or clearing. When something happens to an environment the chat has no
card for (one created by automation, say), the bot posts a fresh one.

There is **no Refresh button on the card** — the only one in the bot is on the
[clients](#clients-that-hold-a-credential) list. A card keeps itself current for the things it watches, but not for everything on it — a
rename made outside the bot ([`kc env rename`](../reference/cli/kc-env-rename.md), or
[automation](automation.md)) leaves the old name sitting there. Re-open the environment from
**Envs** to render it fresh. And a bot restart loses track of which message is an environment's
card: the next thing that happens to the environment arrives as a *new* card lower down the chat,
and the one in your scrollback stops updating. The bottom-most card for an environment is always the
live one. A restart loses the environment list the same way, and nothing re-posts one — tap **Envs**
for a list that is live again.

## The controls on the card

Which buttons you get depends on the status — every verb is offered exactly where it is accepted:

| Status | Buttons |
| --- | --- |
| `running` | *Open* (SSH, while reachable), *Open/Start tunnel* (where the deployment has a tunnel), Sessions, Stop, Delete, Restart, Rename |
| `stopped` | Start, Delete, Reset, Rename |
| `provisioning` / `starting` | Kill, Delete, Rename |
| `stopping` | Kill, Rename |
| `error` | Retry, Kill, Delete, Rename |
| `deleting` | Delete (re-trigger) |

What Stop, Start, Kill, Reset and Delete actually do — what each destroys and what survives — is
[the lifecycle page](../behavior/lifecycle.md). What follows is how the bot hands them to you.

### Destructive actions ask first

Anything destructive on the card raises a confirm dialog: **Yes, delete**, **Yes, reset**,
**Yes, stop**, **Yes, kill**, **Yes, restart** — always paired with **« Back**, which cancels. The
dialog's text names precisely what the tap will do — Delete's enumerates what is removed and that the
shared home is kept, Reset's warns that the environment's storage is wiped (`/work`, the persistent
home folders and the services' data) and that uncommitted changes are lost — so the moment before an
irreversible action is exactly the moment you are told what it means.

### Restart — one button, one confirmation

**Restart** on a running environment's card is how you apply an edit to its
`.kubecoder/config.yaml` ([restarting an environment](../behavior/restart.md)). It confirms first,
like the other verbs that cost you something: *Restart `<name>`?*, with **Yes, restart** and
**« Back**, and copy saying what the tap does — the pod is recreated from the file on disk, the
sessions running in it are lost, and a configuration the controller refuses is reported without the
running environment being touched.

**Yes, restart** turns the dialog back into the environment's card, which then follows it through
`stopping` → `starting` → `running`. A refusal replaces the dialog in the same way, with what the
controller said. It is the same verb [`kc env restart`](../reference/cli/kc-env-restart.md) calls
from inside the pod.

### Sessions

**Sessions** (on a running environment) lists the environment's interactive Claude sessions as
buttons — **one row per session, labelled with the session's title** — plus **Start new**. The title
is what tells two sessions apart from the list alone, which `claude` and `claude-2` do not
([what a title is](../behavior/sessions.md#titles)); a long one is cut to 60 characters with a
trailing `…`. Where two rows would come out reading the same — two sessions sharing a title, or
sharing enough of a long one to be cut to the same text — each of those rows gains its session's
name in brackets, ` (claude-2)`, with the title trimmed to make room. Rows that read differently
already are left alone.

**The list is live and carries no Refresh.** It edits itself in place as sessions start and end
anywhere — from a terminal, from VS Code, from [automation](automation.md) — and as their titles
move while Claude works. An environment with no interactive session says so on the same screen:
*No interactive sessions — start one below.* And while you are on the screen the bot leaves it
alone: something happening to the environment underneath updates its card without replacing what
you are looking at, and the card comes back when you leave.

Tapping a row opens that **session's own screen** — the list → detail shape the environment list and
its card already have, one level down. It shows the session's name and state, its title, its working
directory (written relative to `/work`) and how long ago it was last active, and it is where the
session's verbs live: **Stop** and **« Back** to the screen the row came from. A session with no
title of its own carries its name, so its screen reads that name twice.

- **Headless (n)** appears beside **« Back** when the environment has
  [headless sessions](../behavior/sessions.md#the-two-kinds), and `n` is how many. They are kept off
  the Sessions list because nothing on it applies to them — there is no terminal to attach and no
  reason to start one from a chat — so they get a screen of their own, one row each, labelled the
  same way. A row there opens the same session screen with the same **Stop**, and every **« Back**
  from it returns you to the Headless screen rather than to the list one level over.
- **Start new** asks *where* — a **Launch folder** picker with one row per candidate folder. It
  appears whenever the environment reports at least one candidate, so the ordinary single-repo
  environment still gets a one-row picker; only an environment with *no* candidate skips it and
  starts straight away. Mind that the picker's **« Back** cancels — it is not "start it anyway".
- **Stop** ends the session for good — the slot is not restored. It confirms first, and the confirm
  text says exactly that: *This removes the session and its slot; it won't be restored.* The
  confirm's **« Back** returns you to that session's screen; a confirmed Stop lands you back on the
  list the row came from, since the session's own screen is gone with the session.

The bot shows no transcript and no live output — see
[what the bot does not do](#what-the-bot-does-not-do).

The full story of sessions — the two kinds, what survives a restart, what VS Code reopens — is
[the sessions page](../behavior/sessions.md).

### The Open button

**Open** attaches your local VS Code to the environment over
[SSH](../behavior/ssh.md) — one tap, a new window. It has no start and no stop, because the SSH
server is not something you turn on: it is either part of how this KubeCoder builds environments or
it is not. The button appears while the environment is reachable that way and is simply absent
otherwise.

### The tunnel button

The tunnel is deployment-wide, so this button is on every running environment's card or on none —
where your KubeCoder leaves the tunnel off, no card carries it.

Where it is on, one button, whose label follows the tunnel's state: **Open tunnel** when it is up
(tapping opens it in your local VS Code), **Start tunnel** when it is not. The first-ever start asks
for a one-time device login, posted as a separate message with the link and the code — log in, then
tap **Start tunnel** again. Details: [the tunnel page](../behavior/tunnel.md).

### Rename

**Rename** turns the next message you type into the environment's display name — there is no
confirm, just type it. **Clear** on the prompt resets the name back to the environment id. The
prompt is live only while you are answering it: tap anything else, type any command, or let a
message from the bot land in the chat, and the rename is cancelled — its **Clear** included
([above](#getting-around)).

Three things get a name rejected, each with a note, and each leaving the prompt open so the next
thing you type is a retry: a name **longer than 64 characters**; a name carrying a control
character (a newline or a tab — ordinary spaces are fine); and a name **another environment already
uses**, compared without regard to case.

Renaming changes the **display name and nothing else**. The environment's id, its address, its port
hostnames and its storage are all derived from the id and are untouched — so a rename never breaks a
link, and there is no way to rename an environment's id.

When you send a name, the bot first posts a *Renaming…* line beneath it, and the environment's
card follows as a new message under that — the bot replies where you were looking, rather than
editing a card that has scrolled above your own message. The *Renaming…* line stays put; the
prompt above shrinks to a plain *Renamed to …* line with no buttons left on it, so there is only
ever one live card for an environment. Tapping **Clear** works the other way round, because a tap
has a card on screen already: that card is edited in place, and no new message appears.

## Timers

**Timers**, on **Home**, lists every project's [timers](../behavior/timers.md) — prompts KubeCoder
runs on a schedule. It has no typed command. A row reads the timer's title, its repository and when
it next runs, behind an icon for how it is doing:

| Icon | Means |
| --- | --- |
| ⏳ | a run is in flight |
| ⏭ | its latest run was skipped |
| ❌ | its latest run failed |
| 🕒 | otherwise: its latest run succeeded, or it has not run yet |

The soonest next run comes first, and a one-off that has already run comes last, reading
*no next run*. Every time shows in the deployment's timezone, the one a timer's `cron` is read in,
without naming it: `03:00` for today, `20 Sep 03:00` for another day, `20 Sep 2027 03:00` for
another year. There is no Refresh button: the list redraws itself whenever a timer changes, and so
does a timer's screen.

Tap a row for that timer's screen:

- the title and repository, the schedule — the `cron` expression, or the one-off's time — and the
  next run;
- *⏳ Running since*, and where, while a run is in flight — or *⏳ Queued until 03:30 — waiting for
  an environment slot* while a scheduled run waits for a slot at a full node;
- **Last success** and **Last failure**, kept apart, each with when it started, where it ran, and the
  start of Claude's reply where the run got one. The failure also says skipped or failed and why,
  and lists the environments the run looked at and could not use, in the words of the
  [skip and failure message](#messages-the-bot-sends-on-its-own);
- the prompt, cut short past 800 characters.

**Run now** starts one extra run straight away, without asking first; the screen then follows the
run as it starts and ends. A timer with a run already in flight refuses it. **Delete** asks first,
naming the timer and its repository, with **Yes, delete** and **« Back**. **Yes, delete** lands you
on the list, which the timer leaves a moment later. **« Back** on a timer's screen returns to the
list.

There is no way to create a timer here: use [`kc timer create`](../reference/cli/kc-timer-create.md)
in one of the project's environments, or the automation adapter's
[`create_timer`](automation.md#timers).

A Timers button that no longer matches what is on screen — a row of a list that has since
reordered, a screen from before the bot restarted, a timer since deleted — opens the list as it
stands and does nothing else. When the bot reconnects to KubeCoder, a timer's screen goes back to
the list.

## The capacity view

**Capacity**, one of the five buttons on **Home**, answers one question — how full is the node your
environments run on — and opens with the answer: the node's name, a **Memory usage** line giving its
memory usage against the memory the node has to give, as a figure and a percentage, and a
**Running environments** line giving the count that decides whether the node will take another one.

That usage is the **whole node's**: everything running on it, not only your environments. It
therefore sits above what the environment lines further down add up to, and the difference is
everything else the node is doing rather than anything unaccounted for.

The memory figures are not a limit; the **Running environments** line is. It reads `Running
environments: 4 / 5` — the environments holding a slot on the node against the limit set for that
node, the same pair a [refused create](#creating-an-environment) quotes. Memory does not enter into
that decision, so a full node and a busy one are different things. While scheduled timer runs have
started environments on [overflow
slots](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) above the limit, the line
says how many: `Running environments: 9 / 8 (1 on a timer overflow slot)`.

That count is not the number of lines below it. An environment holds a slot while it is
provisioning, starting or running, and for as long as it has a pod at all — so a **stopped**
environment is a line on this screen that costs the node nothing. Where the node has no limit
configured, the line gives the count alone: there is no limit to state, and every create there is
refused until one is added.

Then one line per environment — name, status, and memory — in the same order the
[environment list](#the-environment-list-and-the-card) uses: by the name on the line, ignoring case
and reading digits as numbers. The two screens therefore list environments the same way round.
Where KubeCoder has a usage reading for an environment, the line shows that usage **against its
limit**; where it has none, the limit **alone**.
Which of the two you get follows the reading rather than the status: a stopped environment has no
reading, and a running environment KubeCoder has no reading for looks exactly the same.

The limit on that line is read from the environment's pod, so it counts the dev container **and**
the sidecars beside it. An environment with no pod — a stopped one, or one still being set up — has
no pod to read, so its line falls back to the size its profile would give the dev container alone,
without whatever sidecars would sit beside it — so an environment that runs any reads larger once it
is up.

Those readings come from the cluster's own metrics API, and the view carries on without them. When
that API is unreachable, or KubeCoder is not permitted to read it, the usage line reads
**unavailable** and names the node's total instead, and there is no percentage. Everything that
needs no reading — the node and its size, each environment's limit — is there as usual.

### Making the usage figures appear

Two things have to hold, and neither of them is a KubeCoder setting you can turn on.

**The cluster has to be serving metrics.** The figures come from the cluster's aggregated metrics
API, `metrics.k8s.io`, which the **metrics-server** add-on provides. That add-on belongs to the
cluster, not to KubeCoder, and KubeCoder does not install it: where it is missing, or registered but
not answering, there is no reading to be had. `kubectl top nodes` reads that same API, so it is the
quickest check — figures there mean metrics are being served.

**KubeCoder has to be allowed to read it.** That permission ships in KubeCoder's own Helm chart, as
two grants on the controller: a cluster-wide one for the node's usage, and one in the environments'
namespace for each environment's own usage. They are not optional and there is no values key for
them — deploying the chart is what puts them in place, so a deployment older than they are shows no
usage however healthy metrics-server is.

The two grants are read separately, so the whole-node figure at the top and the per-environment
figures below can go missing independently of each other. Which of the two things is wrong is in the
controller's log: a failed read leaves one warning naming what came back, where **403** is the
permission and anything else — a 404, a 503, a timeout — is the metrics API itself not
answering.

## Clients that hold a credential

Anything that drives KubeCoder from outside holds a credential of its own — the Telegram bot itself,
the [automation adapter](automation.md), and any machine you have enrolled, such as one running
[the desktop VS Code extension](vscode-desktop.md). **Clients** on the **Home** screen — or
`/clients` — is where you see them and where you take one away.

The list names every client, and says where its credential came from:

- **minted** — KubeCoder created it, for a machine that asked. You can revoke it from here.
- **static** — it came with the deployment. Revoking one of these means changing the deployment and
  rolling it out, which is not something the chat can do; that client's screen says so rather than
  offering a button that would only be refused.

Tap a row to open that client's screen, and **Revoke** on a minted one. It confirms first —
*Revoke the credential for `<name>`?* behind **Yes, revoke** — because there is nothing to put back:
the credential stops working on the machine's very next request, and that machine has to enrol again
to get another. A confirmed revoke lands you back on the list, with the client gone from it.

The screen does not update itself, so use its **Refresh** — or `/clients` again — after something
changes.

**Nothing in the chat creates a credential**, and that is deliberate: a credential is shown exactly
once, at the moment it is created, and a chat keeps its history for ever. New credentials arrive the
other way round — the machine asks, and you approve.

**If KubeCoder cannot read its own record of the minted credentials**, it refuses to write over it
rather than carrying on. That record is a file on the share, and a permissions change or a disk fault
can leave it sitting there unreadable; while that lasts, **Revoke** and **Approve** are both refused
with *the minted client store is unreadable*, every machine you have enrolled is turned away, and
`/clients` lists the static half only — those came with the deployment, the bot included, and keep
working throughout. Nothing has been destroyed — the records are still on the
share, which is exactly what the refusal is protecting. Getting them back takes making the file
readable **and** restarting KubeCoder: it is read once at startup, so the fix on its own changes
nothing until the restart.

### Enrolling a machine

A machine that holds no credential cannot ask for one the normal way, so it asks in the open and you
are the gate. When it does, a prompt arrives in the chat carrying the **name** the machine is asking
for, a six-digit **code**, and **Approve** / **Deny**. [The desktop VS Code
extension](vscode-desktop.md) is what asks, from its first-run panel.

The machine is displaying that same code on its own screen. Compare the two, and approve only if they
match: that comparison is the whole check — it is what ties the credential to the machine actually in
front of you rather than to anything else that could have asked.

**Approve** creates the credential, and the machine collects it on its next check — once, and only
once. Where the name already has a credential the prompt says so, and approving **replaces** it: the
old one stops working immediately, so whatever was holding it has to enrol again too.

**Deny** creates nothing. It is also how you correct a name you do not want: the prompt cannot rename
the request, so deny it and let the machine ask again under a better one.

Either way the prompt rewrites itself into a plain line saying what happened, with its buttons gone.
A request nobody answers expires after five minutes. Answering one that is already settled — because
it expired, or because you answered it from another chat — says *Enrollment closed* and changes
nothing. And if the bot restarts while a request is still waiting, the prompt arrives again as a new
message: answer whichever copy you like, and the other one then reads as closed.

## When the controller says no

A refused action — the node is full, the environment is in the wrong state for the verb, a name
conflicts — names the reason, and the screen you acted from stays where it was. Read it, fix it,
tap again. The reason always arrives as a fresh message at the bottom of the chat: below the card
you tapped, or — for an action you **typed**, a rename or a repository search — below the bot's
own *Searching for …* / *Renaming…* line, which stays put.

## Messages the bot sends on its own

Seven kinds of message arrive without you asking:

- **Lifecycle updates** — the in-place card edits described above, or a fresh message when there
  is no card to edit.
- **Agent notifications** — an agent working inside an environment can ping you; its message is
  delivered to the chat as it sent it, under the environment's name, with a single **Open** button
  that jumps to that environment's card.
- **An environment's problems** — when an environment comes up with leftover repository copies on
  disk (checkouts nothing uses any more), the bot posts a notification listing what that
  environment is reporting, with a single **Clean up** button under it. One tap removes **every**
  leftover copy the environment reports — there is no per-copy choice, and no confirm step — and
  the message rewrites itself with whatever is still outstanding, or *No outstanding issues.* when
  nothing is. That button lives on this message alone: the environment's card lists the copies
  among its warnings, but acting on them happens here.
- **An environment that restarted on its own** — when an environment's dev container restarts
  without being asked to and comes back up **with a reason Kubernetes recorded**, the bot posts a
  message naming it — *Restarted: OOMKilled (exit 137)* — with a single **Open** button that jumps
  to that environment's card. It arrives once, when it happens; the card itself says only that the
  environment restarted, and stops saying even that at its next refresh. A restart that reports no
  reason passes without a message. A **tool container** restarting is not announced this way: it
  goes on the card as a warning naming the container, with no reason recorded
  ([errors and warnings](../behavior/lifecycle.md#errors-and-warnings)).
- **A timer run that was skipped or failed** — the timer's title and repository, skipped or failed
  and why, and each environment the run looked at and could not use ([what it reads
  like](../behavior/timers.md#how-you-hear-about-a-skip-a-failure-or-a-forced-stop)). It carries no
  button: the timer's own screen is under [**Timers**](#timers) on **Home**. A run that succeeded
  sends nothing.
- **An environment a timer run stopped under you** — an environment a scheduled run started on an
  [overflow slot](../behavior/timers.md#an-environment-on-an-overflow-slot-is-always-stopped) is
  always stopped when its run ends, and when that ended sessions besides the run's own, the bot
  names the timer, the environment and those sessions: *⏰ Nightly triage: stopped dev 3 after its
  run. It was started on an overflow slot, which is always freed when the run ends. Sessions ended:
  claude-1.* It carries no button.
- **A machine asking to be enrolled** — the approve/deny prompt above, the only message here that
  waits on an answer from you.

**A new message cancels a flow you are half-way through.** Any of these landing as a *new* message
— as opposed to a card being rewritten where it already sits — ends a create or rename that is
waiting for you to type. The next thing you do in that flow — the name you type, a button on its
prompt — is answered with *Something else arrived, so the rename was cancelled — nothing was
applied.*, naming whichever flow it was, rather than acted on: your prompt is no longer the last
thing in the chat, so what you send next is no longer an answer to it.

**What you are told is what the bot watched happen.** The bot reads each environment's state as the
controller pushes it, and announces the changes it *sees*. While it is restarting, or unreachable for
a stretch, nothing queues up for it: when it comes back it re-reads every environment, so a change
that landed in the gap is never announced. It does bring the screen up to date as it re-reads — the
cards it still has track of and any live environment list are edited onto what it found, and anything
deleted while it was away gets its closing line — so what the gap costs you is the message, not the
picture. An environment the controller could not read at that moment is left exactly as it stands
rather than closed: a storage hiccup never turns a live environment's card into a deleted one.
Tapping **Envs** shows an environment as it is now, either way. Timers work the same way: a run
that was skipped or failed while the bot was away is not announced, and its timer's screen shows it;
nor is an environment a timer run stopped meanwhile.
An **agent notification** is the one exception: while the bot alone is away, one is held for it and
delivered when it comes back.

**What buzzes your phone.** Lifecycle messages are sent *silently* — an environment coming up, going
down, or restarting all arrive without a notification — with one exception: an environment the bot
watches go to **error** is sent loud. Card *edits* never notify at all. The other six kinds each
arrive **loud**, because each is something to look at when it happens: an agent pinging you, an
environment coming up with problems, an environment restarting on its own, a timer run skipped or
failed, a timer run stopping an environment you were in, a machine waiting to be enrolled. So a
phone that stays quiet is not a phone that missed something — it is one that has seen nothing but
environments moving through their normal states.

Nothing is ever deleted from the chat. A prompt you have finished with is rewritten into a plain
line with its buttons removed, so the history stays readable and only the live screen has controls
on it.

## What the bot does not do

- **There is no conversation with the agent here.** The bot manages sessions — list, start, stop —
  and shows you no transcript, no thinking, no tool use and no output. A session's
  **title** is the one thing it surfaces out of the conversation, and that is a label, not content.
  To *talk* to a session, attach to it: [`kc session`](../behavior/sessions.md) in a pod
  shell, or — where your KubeCoder offers one — the [tunnel](../behavior/tunnel.md) or
  [SSH](../behavior/ssh.md) in your editor.
- **No files move through the chat.** The bot uploads and downloads nothing — no logs, no
  artefacts, no documents. Files come off the environment over [the SMB share](files.md), over
  `sftp`, or through the editor you attached.
- **No command takes an argument.** You cannot type an environment id, a repository URL, a branch
  or a profile at it. Create picks a repository from the controller's own recents-or-search list,
  so an arbitrary git URL is not something you can paste.
- **There is no "current environment".** Every action carries its environment with it, from the
  button you tapped, so there is nothing to select and nothing to switch.
- **There is no native `/` command menu.** The bot clears it on every start, deliberately — the
  action bar is the menu, and the handful of typed commands above are the whole rest of it.
- **The bot answers private chats only**, and only from an allow-listed one. Anything else is
  dropped without a reply — there is no "not authorised" message to see.

Taps can also go **stale**: a button belonging to a screen the bot no longer has the context for
answers *That view has expired — open Envs to continue.* and does nothing. That is the safe
outcome by design — a stale tap never acts on the wrong environment. A stale button on a Timers
screen opens [the Timers list](#timers) instead, and acts on no timer.
