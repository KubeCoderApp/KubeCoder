# Driving environments from Telegram

The bot is the remote control: everything an environment does over its life — created, started,
stopped, restarted, deleted — can be driven from a chat on your phone. It works in two kinds of
chat. In an **app chat** it is an app: a welcome message that carries the action bar, and below it a
Home screen and the screens under it, kept to a single message that redraws itself. In an **alerts
chat** it posts what needs your attention: an environment that failed, an agent pinging you, a
machine asking to be enrolled. One chat can be both.

Almost everything is a **button**. There is one command, `/start`, and it takes no argument: tapping a
button shows you the next set of choices rather than acting directly, and you never type an
environment id at the bot.

## The two chats

| | App chat | Alerts chat |
| --- | --- | --- |
| What it is | a private chat with the bot | a private chat, or a group the bot is a member of |
| What you get | a welcome carrying the action bar, and below it Home and every screen under it, as one message | [the alerts](#messages-the-bot-sends-on-its-own), one message each |
| What it answers | every tap, and everything you send | a tap on an alert's own button, by someone allowed to use the app |
| Notifications | none: nothing here makes your phone buzz | every alert arrives with a notification |

Which chats are which is part of the deployment: two lists of Telegram chat ids, the chats the bot is
an app in (the chart value `bot.allowedChatIds`) and the chats it alerts (`bot.alertChatIds`).
Nothing in the chat changes either list. A group's chat id is negative, and a group belongs in the
alerts list only: the app answers private chats alone, so a group on both lists gets the alerts and
nothing else. The bot has to be a member of an alerts group that is allowed to post there.

The bot refuses to start with no alerts chat at all, and on an entry in either list that is not a
chat id, naming the entry. It sends nothing to either chat when it starts.

A chat on neither list gets no answer at all — there is no "not authorised" message to see.

### One chat in both roles

The same private chat can be on both lists, for one chat rather than two. It is then an app chat and
an alerts chat at once. Alerts land below the app's message, with a notification, and the app's
message stays where it is: the bot does not re-post it under an alert. The next thing you send
brings it back down to the bottom, and a tap on it still redraws it where it sits. A tap on an
alert's button changes that alert and leaves the app's message alone. An alert arriving while you
are half-way through a create or a rename does not interrupt it: type your answer as before.

## One message in the app chat

The app is **one message from the bot**, and every screen is drawn into it:

- **A tap redraws the message you tapped**, in place. Tap a button on an older message of the bot's —
  one you scrolled back to — and that message becomes the app's message, and the other one is
  deleted.
- **Anything you send is answered below it** — a press on the action bar, a name you type, a
  sticker. The answer arrives as a new message under yours, and the bot deletes its previous one.
- **Your own messages stay.** The bot deletes only the app's previous message, so the chat is your
  messages and the welcomes, with the app's message at the bottom.

This is best effort. Telegram lets a bot delete its own messages for 48 hours only, so a message of
the bot's older than that stays behind when a newer one replaces it. If you delete the app's message
yourself, the next thing you send brings the screen back.

**The welcome stays above it.** Each `/start` leaves a welcome message above the app's message,
linking this manual and carrying the action bar ([its text is below](#getting-around)). It is not
part of the app, and the bot never deletes it. `/start` is the only thing that installs the bar, and if
the bar is ever gone from under the message box, `/start` brings it back.

**Screens keep themselves current.** A screen that shows something that changes — the environment
list, a card, the sessions, the timers — redraws itself in place as it changes, and never as a new
message. Nothing that happens to your environments makes the app chat buzz: the bot's answers to
what you send arrive silently, and redraws never notify. What needs your attention goes to the
[alerts chat](#messages-the-bot-sends-on-its-own).

**When the bot restarts, it forgets which message is the app's.** The message on screen stops
redrawing itself. Tap any button on it and it is the app again; send anything instead and Home
arrives below, leaving the old message where it is. The action bar stays where it was: the restart
sends no welcome, and the one you have still carries the bar. The old message's environment buttons
keep working across the restart, because each one names its environment. A button that needed what
the bot remembered — a session row, a launch folder, a client, a repository in the create flow —
[lands on a screen that is safe](#stale-taps) and acts on nothing.

When something the bot has to ask KubeCoder for takes more than a moment — a repository search,
which can run to a good many seconds, a session start, a button on an environment's card — it raises
Telegram's **typing…** line in the chat header and keeps re-raising it until the answer is ready,
whether you typed or tapped. Quick answers arrive before the line ever appears, and after a slow one
it clears itself shortly after. Telegram gives the bot no way to switch it off on the spot, so treat
it as "something was running", not as a live progress bar.

## Getting around

Three plain buttons sit under the message box — **Create**, **Envs**, **Home** — and they are the
primary way in:

- **Create** — make a new environment (the flow below);
- **Envs** — the environment list;
- **Home** — a screen of its own carrying the five buttons the bar has no room for: **Create**,
  **Environments** (the same list **Envs** opens), **Timers** — every project's scheduled prompts
  ([below](#timers)) — **Capacity** — how full the node is: its memory usage against what it has,
  and a line per environment ([the view below](#the-capacity-view)) — and **Clients**
  ([the clients that hold a credential](#clients-that-hold-a-credential)).

`/start` installs the bar and opens Home. Telegram's **Start** button sends it the first time you
open the chat — until then the chat shows the bot's description, which says what the three buttons
do. The bar arrives on a welcome message, sent silently, with Home below it:

> I can help you create and manage your KubeCoder environments. If you're new to KubeCoder, please
> see the manual (https://kubecoder.example.com/help/).
>
> You can use the bar below to get around.

The link opens this manual; while your KubeCoder has no address of its own yet, the welcome leaves
that sentence out. The welcome stays in the chat — the bot never deletes it — and the bar stays
under the message box with it. Every `/start` sends a welcome — in the middle of a create or a
rename too — so each one leaves its own above the app's message, and the earlier ones stay where
they are.

**`/start` is the only thing that installs the bar.** Nothing else the bot sends brings it: not the
first thing it answers in a chat where you never sent `/start`, and not its first answer after it
restarts. If the bar is ever gone from under the message box, send `/start` and it is back.

Since a press on the bar is a message you send, the screen it opens arrives at the bottom of the
chat. That is how you bring the app back into view after scrolling, or after alerts have landed
below it in a [chat in both roles](#one-chat-in-both-roles).

**There is nothing else to remember.** `/start` is the only command. Anything else you send — a
command the bot does not know, a stray word, a sticker, a photo — sends the screen you were on again
below it, or Home when the bot has no screen on record. Editing a message you already sent does
nothing. The bot registers no native Telegram `/` command menu: the action bar is the menu.

Back controls are always labelled exactly **« Back**, and take you one step up: from an
environment's card to the list you opened it from, from a session's screen to the list that screen
was opened from, from a confirm dialog back to the screen that raised it, from the launch-folder
picker back to the sessions it was opened from. The repository picker's **« Back** leaves the Create
flow and lands on the environment list. The four screens with nothing above them — the environment
list, the Timers list, the capacity view and the clients list — go back to **Home**, and the
**Stopped** list goes back to the environment list. Not every screen needs one: Home itself has
none, and the action bar is always there to move on with.

And you cannot get trapped in a flow. The two flows that wait for something typed — creating an
environment and renaming one — end the moment you go somewhere else, and nothing asks you to
confirm it:

- **Create** starts the create flow over — mid-rename too, ending the rename.
- **Envs**, **Home**, `/start`, and any button that is not the flow's own — on the screen, or on an
  older message — end the half-finished create or rename and then do what they say.
- Anything that names no screen keeps the flow waiting: another command, a sticker, a forwarded
  message. The bot sends the flow's picker or prompt again below it, and you carry on.

A flow you leave applies nothing — start it again when you are ready.

## Creating an environment

Tap **Create**. The bot shows your recently used repositories as buttons. For anything not in that
list, **type a name**: the ranked matches arrive below what you typed, in place of the list you
were looking at, and each name you type searches again.

Either way, tapping a repository asks once — *Create an environment for `owner/Name`?* — behind a
**Yes, create** button, and **« Back** returns you to the list you tapped from. Every create is
confirmed, whether the repository came from recents or from a search, and even when the search
found exactly one match: a build is heavyweight and a single tap starts it, so naming the exact
repository is your last chance to catch a wrong pick.

The confirm then becomes the new environment's card, headed **Provisioning**, and redraws itself as
the build proceeds — until the environment comes up, or fails with the reason. A build that fails is
also [an alert](#messages-the-bot-sends-on-its-own).

If the node is full, the create is refused, and the refusal sits above the confirm — *Node X is at
capacity (running/cap). Stop or delete an env, then try again.* While scheduled timer runs hold
[overflow slots](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) above the limit,
the figures name them: *(9/8, 1 on a timer overflow slot)*, and they name the
[capacity-exempt](../reference/config-yaml.md#capabilitiescapacityexempt) environments on the node,
which the count leaves out: *(5/5, +2 exempt)*. A create is counted even for a project that is
exempt. You stay in the flow, with **Yes, create** still there: free a slot and tap it again, or
**« Back** to pick a different repository.

A create is refused the same way when the node has no environment limit configured at all. Freeing a
slot will not clear that one: the refusal names the node and the two settings that would give it a
limit, its own [`nodes` entry](../reference/controller-yaml.md#nodes) or
[`defaultMaxEnvironments`](../reference/controller-yaml.md#defaultmaxenvironments), and the fix is a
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

The list is **live**: it redraws itself as environments change status, appear and disappear, so it
follows the fleet without your asking for it again. The **Stopped** list is live the same way, so an
environment that stops moves from one list to the other by itself.

An environment whose record KubeCoder could not read is **not** on the list, and a line under the
header names it: *⚠️ Not shown: `e-2` — record unreadable; the next listing retries.* Its record is
still there and the environment is not gone — the read failed this once. Tap **Envs** again to have
another go. Several unreadable environments are all named on the one line, the line shows on the
**Stopped** list too, and where nothing else is left to list it sits under *No active environments.*
(or *No stopped environments.*). The line appears on a list you open; a list redrawing itself keeps
the row it last drew for that environment.

The card is the environment's home screen:

- a status header — the environment's own status (**Provisioning**, **Starting…**, **Running**,
  **Stopping…**, **Stopped**, **Error**, **Deleting…**), with **Recovery mode** beside it when it is
  in one, and the reason when there is one;
- the environment's name — and, when you have renamed it, the underlying id beneath it;
- what it is: `repository · branch · profile`;
- anything the environment is reporting — **errors** when it cannot run what you asked for,
  **warnings** for everything else ([what the two mean](../behavior/lifecycle.md#errors-and-warnings)).
  Each line is led by its own mark — ❌ for an error, ⚠️ for a warning — and a **running** environment
  carrying a warning swaps the green tick at the top of the card for that same ⚠️, so the header
  cannot read healthy while the body says otherwise;
- on a running environment, the exposed **port links** (tap to open; an `https` one with a number in it
  may take [KubeCoder's root certificate](../behavior/https.md) on your phone); and, where this KubeCoder
  serves the file share at all, a `Files (SMB):` line carrying the environment's address, as
  `\\<env-id>.envs.example.com\work`, for [mounting its `/work` from your desktop](files.md);
- when a build failed, which setup step failed and the tail of its output, and (where KubeCoder
  offers one) an **Open in Headlamp** link to the pod's logs.

A card is a Telegram message, and Telegram messages have a size limit, so **long sections are
clamped rather than allowed to overflow**: at most **three** port links are listed before a
`… and N more` tail, the issue and setup-failure sections have their own ceilings with the same
tail, and a failed step's output is shown as its **last** few hundred characters. A long error or
warning is cut in the **middle** rather than at the end — a `…` marks the gap, and its opening and
its closing sentence both reach you, so what it tells you to do is never the part that goes. The
reason beside the status at the top of the card is the newest error's own words, and is cut the same
way. Nothing is lost — the full picture is inside the environment — but do not read a card as an
exhaustive listing.

The card is **live** while it is on screen: it redraws itself as the environment moves through its
lifecycle and whenever one of the moving parts it watches changes underneath it — the tunnel coming
up, the SSH server becoming reachable or going away, setup progress, a warning appearing or clearing.

There is **no Refresh button on the card** — the only one in the bot is on the
[clients](#clients-that-hold-a-credential) list. A card keeps itself current for the things it
watches, but not for everything on it: a rename made outside the bot
([`kc env rename`](../reference/cli/kc-env-rename.md), or [automation](automation.md)) leaves the old
name on a card or a list that is on screen. Open the environment again from **Envs**, or send
anything, to have the card drawn fresh.

### When an environment is deleted

When an environment is deleted — from this chat or from anywhere else — whatever screen of it you
are on goes back to the list its card was opened from: the card, a confirm dialog, the rename prompt,
the sessions and every screen under them. A **Yes, delete** on an environment that is already gone
lands on that list too. A deletion is not an alert: nothing is sent for it.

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

A confirmed verb lands back on the card, on the same message, showing the status the verb moved the
environment to, and the card then follows it to where it settles. A verb KubeCoder refuses leaves
you on the screen you tapped, with [the reason above it](#when-kubecoder-says-no).

### Destructive actions ask first

Anything destructive on the card raises a confirm dialog: **Yes, delete**, **Yes, reset**,
**Yes, stop**, **Yes, kill**, **Yes, restart** — always paired with **« Back**, which cancels. The
dialog's text names precisely what the tap will do — Delete's enumerates what is removed and that the
shared home is kept, Reset's warns that the environment's storage is wiped (`/work`, the persistent
home folders and the services' data) and that uncommitted changes are lost — so the moment before an
irreversible action is exactly the moment you are told what it means.

A dialog stays exactly as it is while it is on screen, whatever happens to the environment
meanwhile; the one exception is the environment being deleted, which
[takes you to the list](#when-an-environment-is-deleted). A **Yes** on a verb the environment has
since moved past is refused, with the reason above the dialog.

### Restart — one button, one confirmation

**Restart** on a running environment's card is how you apply an edit to its
`.kubecoder/config.yaml` ([restarting an environment](../behavior/restart.md)). It confirms first,
like the other verbs that cost you something: *Restart `<name>`?*, with **Yes, restart** and
**« Back**, and copy saying what the tap does — the pod is recreated from the file on disk, the
sessions running in it are lost, and a configuration KubeCoder refuses is reported without the
running environment being touched.

**Yes, restart** turns the dialog into the environment's card, which then follows it through
`stopping` → `starting` → `running`. A refusal leaves the dialog where it is, with what KubeCoder
said above it, so **« Back** and the retry are both still there. It is the same verb
[`kc env restart`](../reference/cli/kc-env-restart.md) calls from inside the pod.

### Sessions

**Sessions** (on a running environment) lists the environment's interactive Claude sessions as
buttons — **one row per session, labelled with the session's title** — plus **Start new**. The title
is what tells two sessions apart from the list alone, which `claude` and `claude-2` do not
([what a title is](../behavior/sessions.md#titles)); a long one is cut to 60 characters with a
trailing `…`. Where two rows would come out reading the same — two sessions sharing a title, or
sharing enough of a long one to be cut to the same text — each of those rows gains its session's
name in brackets, ` (claude-2)`, with the title trimmed to make room. Rows that read differently
already are left alone.

**The list is live and carries no Refresh.** It redraws itself as sessions start and end anywhere —
from a terminal, from VS Code, from [automation](automation.md) — and as their titles move while
Claude works. An environment with no interactive session says so on the same screen:
*No interactive sessions — start one below.*

Tapping a row opens that **session's own screen** — the list → detail shape the environment list and
its card already have, one level down. It shows the session's name and state, its title, its working
directory (written relative to `/work`) and how long ago it was last active, and it is where the
session's verbs live: **Stop** and **« Back** to the screen the row came from. A session with no
title of its own carries its name, so its screen reads that name twice. The screen does not redraw
itself; when the session ends while you are on it, or on its Stop confirm, you go back to the list
the row came from.

- **Headless (n)** appears beside **« Back** when the environment has
  [headless sessions](../behavior/sessions.md#the-two-kinds), and `n` is how many. They are kept off
  the Sessions list because nothing on it applies to them — there is no terminal to attach and no
  reason to start one from a chat — so they get a screen of their own, one row each, labelled the
  same way. A row there opens the same session screen with the same **Stop**, and every **« Back**
  from it returns you to the Headless screen rather than to the list one level over. While the
  environment is stopped, or its worker cannot be reached, a headless session's screen stays put
  rather than going back: KubeCoder then reports only the sessions the next start would bring back,
  which never include a headless one, so whether that session ended is not known.
- **Start new** asks *where* — a **Launch folder** picker with one row per candidate folder. It
  appears whenever the environment reports at least one candidate, so the ordinary single-repo
  environment still gets a one-row picker; only an environment with *no* candidate skips it and
  starts straight away. Mind that the picker's **« Back** cancels — it is not "start it anyway".
- **Stop** ends the session for good — the slot is not restored. It confirms first, and the confirm
  text says exactly that: *This removes the session and its slot; it won't be restored.* The
  confirm's **« Back** returns you to that session's screen; a confirmed Stop lands you back on the
  list the row came from, which the session leaves a moment later.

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
(tapping opens it in your local VS Code), **Start tunnel** when it is not. The card redraws after a
**Start tunnel** either way. The first-ever start asks for a one-time device login, which arrives in
the **alerts chat** as a message of its own — *Device login required*, with the link, the code and,
where given, when it expires. It is shared by every environment, so it is no part of any one card.
Log in, then tap **Start tunnel** again. Details: [the tunnel page](../behavior/tunnel.md).

### Rename

**Rename** turns the card into a prompt, and the next message you type becomes the environment's
display name — there is no confirm, just type it. **Clear** on the prompt resets the name back to
the environment id, and **« Back** returns to the card with nothing changed. The prompt is live only
while you are answering it: go anywhere else, and the rename is over ([above](#getting-around)).

The card arrives below the name you typed, under its new name, and the prompt above your message is
deleted. Tapping **Clear** works in place instead, since a tap has the prompt on screen already: the
prompt turns into the card.

Renaming changes the **display name and nothing else**. The environment's id, its address, its port
hostnames and its storage are all derived from the id and are untouched — so a rename never breaks a
link, and there is no way to rename an environment's id.

A name **another environment already uses**, compared without regard to case, is refused with a
note — *That name is already used by another environment — try a different one.* — and the prompt
arrives again below your message with the note above it, still waiting: the next thing you type is
the retry. Any other refusal ends the rename and puts the card below your message, with the reason
above it; tap **Rename** to try again. Among those are a name **longer than 64 characters** and a
name carrying a control character (a newline or a tab — ordinary spaces are fine).

## Timers

**Timers**, on **Home**, lists every project's [timers](../behavior/timers.md) — prompts KubeCoder
runs on a schedule. A row reads the timer's title, its repository and when it next runs, behind an
icon for how it is doing:

| Icon | Means |
| --- | --- |
| ⏳ | a run is in flight |
| ⛔ | it is a one-off in error: its retries are used up, and it runs again only on **Run now** |
| ⏭ | its latest run was skipped |
| ❌ | its latest run failed |
| 🕒 | otherwise: its latest run succeeded, or it has not run yet |

The soonest next run comes first. A one-off waiting on a
[retry](../behavior/timers.md#a-one-off-that-fails-is-retried) reads *retry 1 at 10:00* — the
retry's number and when it is due — and sorts by that time. A one-off that has already run, with no
retry waiting, comes last, reading *no next run*, or *in error* once its retries are used up. Every
time shows in the deployment's timezone, the one a timer's `cron` is read in, without naming it:
`03:00` for today, `20 Sep 03:00` for another day, `20 Sep 2027 03:00` for another year. There is no
Refresh button: the list redraws itself whenever a timer changes, and so does a timer's screen.

Tap a row for that timer's screen:

- the title and repository, the schedule — the `cron` expression, or the one-off's time — and the
  next run, *retry 2 at 11:20* while a one-off waits on a retry;
- *⛔ In error. Its retries are used up: it runs again only on Run now.* for a one-off in error;
- *⏳ Running since*, and where, while a run is in flight — or *⏳ Queued until 03:30 — waiting for
  an environment slot* while a scheduled run waits for a slot at a full node;
- **Last success** and **Last failure**, kept apart, each with when it started, where it ran, and the
  start of Claude's reply where the run got one. The failure also says skipped or failed and why,
  and lists the environments the run looked at and could not use, in the words of the
  [skip and failure alert](#messages-the-bot-sends-on-its-own);
- the prompt, cut short past 800 characters.

**Run now** starts one extra run straight away, without asking first; the screen stays as it is and
then follows the run as it starts and ends. On a one-off being retried, a Run now that succeeds ends
the retries: a waiting retry is cancelled, and a one-off in error leaves it. A timer with a run
already in flight refuses it, with the reason above the screen. **Delete** asks first, naming the
timer and its repository, with **Yes, delete** and **« Back**. **Yes, delete** lands you on the
list, which the timer leaves a moment later. **« Back** on a timer's screen returns to the list. A
timer deleted elsewhere while its screen or its delete dialog is open takes you back to the list.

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
It is read when you open it and does not redraw itself: open it again, or send anything, for fresh
figures.

That usage is the **whole node's**: everything running on it, not only your environments. It
therefore sits above what the environment lines further down add up to, and the difference is
everything else the node is doing rather than anything unaccounted for.

The memory figures are not a limit; the **Running environments** line is. It reads `Running
environments: 4 / 5` — the environments holding a slot on the node against the limit set for that
node, the same pair a [refused create](#creating-an-environment) quotes. Memory does not enter into
that decision, so a full node and a busy one are different things. While scheduled timer runs have
started environments on [overflow
slots](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) above the limit, the line
says how many: `Running environments: 9 / 8 (1 on a timer overflow slot)`. Environments whose
project is [capacity-exempt](../reference/config-yaml.md#capabilitiescapacityexempt) hold no slot
and are not in the count; while any is on the node the line names them after it: `Running
environments: 5 / 5 (+2 exempt)`, or `Running environments: 9 / 8 (1 on a timer overflow slot, +2
exempt)`.

That count is not the number of lines below it. An environment that is not exempt holds a slot
while it is provisioning, starting or running, and for as long as it has a pod at all — so a
**stopped** environment is a line on this screen that costs the node nothing. Where the node has no
limit configured, the line gives the count without one: there is no limit to state, and every create
there is refused until one is added.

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
[the desktop VS Code extension](vscode-desktop.md). **Clients** on the **Home** screen is where you
see them and where you take one away.

The list names every client, and says where its credential came from:

- **minted** — KubeCoder created it, for a machine that asked. You can revoke it from here.
- **static** — it came with the deployment. Revoking one of these means changing the deployment and
  rolling it out, which is not something the chat can do; that client's screen says so rather than
  offering a button that would only be refused.

Tap a row to open that client's screen, and **Revoke** on a minted one. It confirms first —
*Revoke the credential for `<name>`?* behind **Yes, revoke** — because there is nothing to put back:
the credential stops working on the machine's very next request, and that machine has to enrol again
to get another. A confirmed revoke lands you back on the list, with the client gone from it.

The screen does not redraw itself, so use its **Refresh** after something changes.

**Nothing in the chat creates a credential**, and that is deliberate: a credential is shown exactly
once, at the moment it is created, and a chat keeps its history for ever. New credentials arrive the
other way round — the machine asks, and you approve.

**If KubeCoder cannot read its own record of the minted credentials**, it refuses to write over it
rather than carrying on. That record is a file on the share, and a permissions change or a disk fault
can leave it sitting there unreadable; while that lasts, **Revoke** and **Approve** are both refused
with *the minted client store is unreadable*, every machine you have enrolled is turned away, and
the **Clients** list shows the static half only — those came with the deployment, the bot included,
and keep working throughout. Nothing has been destroyed — the records are still on the share, which
is exactly what the refusal is protecting. Getting them back takes making the file readable **and**
restarting KubeCoder: it is read once at startup, so the fix on its own changes nothing until the
restart.

### Enrolling a machine

A machine that holds no credential cannot ask for one the normal way, so it asks in the open and you
are the gate. When it does, an *Enrollment request* arrives in the **alerts chat** carrying the
**name** the machine is asking for, a six-digit **code**, and **Approve** / **Deny**.
[The desktop VS Code extension](vscode-desktop.md) is what asks, from its first-run panel.

The machine is displaying that same code on its own screen. Compare the two, and approve only if they
match: that comparison is the whole check — it is what ties the credential to the machine actually in
front of you rather than to anything else that could have asked.

**Approve** creates the credential, and the machine collects it on its next check — once, and only
once. Where the name already has a credential the request says so, and approving **replaces** it: the
old one stops working immediately, so whatever was holding it has to enrol again too.

**Deny** creates nothing. It is also how you correct a name you do not want: the request cannot be
renamed, so deny it and let the machine ask again under a better one.

Either way the message rewrites itself into a plain line saying what happened, with its buttons gone.
A request nobody answers expires after five minutes. Answering one that is already settled — because
it expired, or because it was answered from another alerts chat — says *Enrollment closed* and
changes nothing. A refusal of anything else — the minted client store unreadable, say — goes above
the request with its buttons kept, so you can answer again once it is fixed.

Each request arrives once, however often the bot reconnects to KubeCoder. A bot restart is the
exception: a request still waiting then arrives again as a new message. Answer whichever copy you
like, and the other one then reads as closed.

The buttons answer anyone the deployment lets use the app. In an alerts group, everyone in the group
can see the request, its code and its buttons; a tap from someone not allowed to use the app does
nothing.

## When KubeCoder says no

A refused action — the node is full, the environment is in the wrong state for the verb, a name
conflicts, KubeCoder cannot be reached — leaves you on the screen you acted from, with the reason in
a quoted block **above** it. The screen's buttons are all still there, so read the reason, fix it, and
tap again, or go **« Back**. For a tap, the reason goes onto the message you tapped; for something
you sent, the screen is sent again below your message with the reason on it. The reason clears the
next time the screen is drawn — including when it redraws itself because something changed.

The reason is KubeCoder's own title for the refusal, followed by its explanation. A failure inside
KubeCoder itself shows its title over *That action didn't go through. Please try again in a moment.*
in place of the explanation, and an error inside the bot reads *Something went wrong* over that same
line.

Where the bot cannot draw the screen you acted from again — it has none on record, or it is a create
or a rename that has already ended — the reason arrives over **Home** instead.

On an alert, a refused **Clean up**, **Approve** or **Deny** works the same way: the reason goes above
the alert, its buttons kept, so you can tap again.

## Messages the bot sends on its own

Everything the bot sends without your asking is an **alert**, and alerts go to the alerts chats only,
never to a chat that is only an app chat. Each one arrives as a message of its own in every alerts
chat, with a notification, and none carries a button that opens an environment. There are eight
kinds:

- **An environment that failed** — one the bot watched go to **error**: *❌ dev 3 failed:* and the
  reason, with the first error the environment reports beneath it when it has one. A failed create
  is one of these.
- **An environment that restarted on its own** — when an environment's dev container restarts
  without being asked to and comes back up **with a reason Kubernetes recorded**: *🔁 dev 3
  restarted: OOMKilled (exit 137)*. It arrives once, when it happens. A restart that reports no
  reason passes without a message. A **tool container** restarting is not announced this way: it
  goes on the card as a warning naming the container and why it stopped
  ([errors and warnings](../behavior/lifecycle.md#errors-and-warnings)).
- **Leftover repository copies** — when an environment comes up with leftover repository copies on
  disk (checkouts nothing uses any more), the bot posts the environment's name and what it is
  reporting, with a single **Clean up** button under it. One tap removes **every** leftover copy the
  environment reports — there is no per-copy choice, and no confirm step — and the message rewrites
  itself with whatever is still outstanding, or *No outstanding issues.* with the button gone when
  nothing is. That button lives on this message alone: the environment's card lists the copies among
  its warnings, but acting on them happens here.
- **Agent notifications** — an agent working inside an environment can ping you; its message is
  delivered as it sent it, under the environment's name. A message Telegram will not take as written
  — broken formatting, or too long — arrives with its formatting shown as plain text and cut to fit,
  rather than not at all.
- **A machine asking to be enrolled** — [the request above](#enrolling-a-machine), with its
  **Approve** and **Deny**.
- **A timer run that was skipped or failed** — *⏭ Timer skipped:* or *❌ Timer failed:*, the timer's
  title and repository and why, and each environment the run looked at and could not use, up to five
  ([what it reads
  like](../behavior/timers.md#how-you-hear-about-a-skip-a-failure-or-a-forced-stop)). The timer's
  own screen is under [**Timers**](#timers) on **Home**. A run that succeeded sends nothing, and
  neither does a one-off's run with a [retry](../behavior/timers.md#a-one-off-that-fails-is-retried)
  still to come: a one-off being retried alerts once, when its retries are used up, closing with
  *Its retries are used up: it runs again only on Run now.*
- **An environment a timer run stopped under you** — an environment a scheduled run started on an
  [overflow slot](../behavior/timers.md#an-environment-on-an-overflow-slot-is-always-stopped) is
  always stopped when its run ends, and when that ended sessions besides the run's own, the bot
  names the timer, the environment and those sessions: *⏰ Nightly triage: stopped dev 3 after its
  run. It was started on an overflow slot, which is always freed when the run ends. Sessions ended:
  claude-1.* Where the sessions could not be listed, it says that any you had open there have ended.
- **The tunnel's device login** — the one alert you cause yourself, by tapping
  [**Start tunnel**](#the-tunnel-button) when the tunnel needs a login.

An environment being created, coming up, stopping or starting sends nothing at all: watch its card
for that. Only the cleanup and enrollment alerts carry buttons, and a tap on one changes that
message and nothing else. No other alert is ever changed after it is sent.

**What you are told is what the bot watched happen.** The bot reads each environment's state as
KubeCoder pushes it, and alerts on the changes it *sees*. While it is restarting, or unreachable for
a stretch, nothing queues up for it: when it comes back it re-reads every environment, so a change
that landed in the gap is never alerted. After a break in its connection to KubeCoder it brings the
app up to date as it re-reads — the screen on display is redrawn onto what it found, and a screen of
an environment deleted meanwhile goes back to the list — so what the gap costs you is the alert, not
the picture; after a restart of the bot itself, the app's message waits for your next tap
([above](#one-message-in-the-app-chat)). An environment KubeCoder could not read at that moment is
left exactly as it stands: a storage hiccup never takes you off a live environment's screen. Timers
work the same way: a run that was skipped or failed while
the bot was away is not alerted, and its timer's screen shows it; nor is an environment a timer run
stopped meanwhile. Two things are the exception: an **agent notification** sent while the bot alone
is away is held for it and delivered when it comes back, and an
[enrollment request](#enrolling-a-machine) still waiting arrives when the bot does.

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
  or a profile at it. Create picks a repository from KubeCoder's own recents-or-search list,
  so an arbitrary git URL is not something you can paste.
- **There is no "current environment".** Every action carries its environment with it, from the
  button you tapped, so there is nothing to select and nothing to switch.
- **There is no native `/` command menu.** The bot clears it on every start — the action bar is the
  menu, and `/start` is the one command.
- **Nothing in an alerts chat opens the app.** An alert names its environment and stops there: to
  look at the environment, open it from **Envs** in your app chat.
- **The bot deletes none of your messages.** It deletes only the app's previous message, to keep the
  app to one; the welcomes `/start` leaves stay too.

### Stale taps

A button belonging to a screen the bot has lost track of — a session row, a launch folder or a
client from before the bot restarted, or a client from a list since opened again — lands on the
environment list with *That view expired* above it, and does nothing else. A stale button on a
Timers screen opens [the Timers list](#timers) instead, and a stale repository in the create flow
starts the flow over. That is the safe outcome by design: a stale tap never acts on the wrong
environment, the wrong session or the wrong client.
