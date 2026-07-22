# Driving environments from Telegram

The bot is the remote control: everything an environment does over its life — created, started,
stopped, synced, deleted — can be driven from a chat on your phone, and the same chat is where the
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

Three plain buttons sit under the message box — **Create**, **Envs**, **Capacity** — and they are
the primary way in. The bar appears with the bot's intro message and then stays for the chat:

- **Create** — make a new environment (the flow below);
- **Envs** — the environment list;
- **Capacity** — what the node has room for: allocatable, in-use and available memory, and which
  environments are taking it.

The typed commands do the same jobs, and this is all of them:

| Command | Does |
| --- | --- |
| `/create` | the Create flow |
| `/ls` | the environment list |
| `/capacity` | the capacity view |
| `/start`, `/help` | the intro — and a way out of any flow you are half-way through |

There is nothing to memorise beyond that: any other command, and any stray text the bot is not
expecting, just brings the intro back. (Deliberately, the bot registers no native Telegram `/`
command menu — the action bar is the menu.)

Back controls are always labelled exactly **« Back**, and take you one step up: from an
environment's card to the list, from a confirm dialog back to the card, from a picker to where
you came from. Not every screen needs one — the environment list, for one, has no back button;
the action bar is always there to move on with.

And you cannot get trapped: the action bar keeps working even in the middle of a flow. Tapping
**Create** mid-create starts the flow over; **Envs** or **Capacity** abandon it and do their job.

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

The message then becomes the new environment's card, headed **Creating…**, and updates itself as
the build proceeds — to **Ready** when it comes up, or **Failed** with the reason when it does not.

If the node is full, the create is refused with a message telling you so — *Node X is at capacity
(running/cap). Stop or delete an env, then try again.* You stay in the flow, with the confirm still
above it: free a slot and tap **Yes, create** again, or **« Back** to pick a different repository.

## The environment list and the card

**Envs** lists every environment as a button — status icon, name, status — plus a **Create**
button at the bottom. Tap one to open its **card**.

The card is the environment's home screen:

- a status header (**Running**, **Stopped**, …), with the reason when there is one;
- the environment's name — and, when you have renamed it, the underlying id beneath it;
- what it is: `repository · branch · profile`;
- anything the environment is reporting — **errors** when it cannot start, **warnings** for
  everything else ([what the two mean](../behavior/lifecycle.md#errors-and-warnings));
- on a running environment, the exposed **port links** (tap to open) and — where this KubeCoder
  serves the file share at all — a `\\host\work` line for mounting its `/work` from your desktop;
- when a build failed, which setup step failed and the tail of its output.

The card is **live**: as the environment moves through its lifecycle — ready, stopped, resumed,
failed — the bot edits the card in place rather than flooding the chat. When something happens to
an environment the chat has no card for (one created by automation, say), the bot posts a fresh
one.

## The controls on the card

Which buttons you get depends on the status — every verb is offered exactly where it is accepted:

| Status | Buttons |
| --- | --- |
| `running` | *Open/Start tunnel*, Sessions, Stop, Delete, Sync, Rename |
| `stopped` | Start, Delete, Reset, Rename |
| `provisioning` / `starting` | Kill, Delete, Rename |
| `stopping` | Kill, Rename |
| `error` | Retry, Kill, Delete, Rename |
| `deleting` | Delete (re-trigger) |

What Stop, Start, Kill, Reset and Delete actually do — what each destroys and what survives — is
[the lifecycle page](../behavior/lifecycle.md). What follows is how the bot hands them to you.

### Destructive actions ask first

Anything destructive on the card raises a confirm dialog: **Yes, delete**, **Yes, reset**,
**Yes, stop**, **Yes, kill** — always paired with **« Back**, which cancels. The dialog's text
names precisely what the tap will do — Delete's enumerates what is removed and that the shared home
is kept, Reset's warns that `/work` is wiped and uncommitted changes are lost — so the moment before
an irreversible action is exactly the moment you are told what it means.

### Sync — three buttons, three modes

The **Sync** button fires a `safe-sync` — the cautious mode, described with the other two on
[the sync page](../behavior/sync.md). When the configuration changes turn out to need a pod
restart, nothing is applied; instead the bot shows what is changing and asks you to choose:

| Button | Mode |
| --- | --- |
| **Sync** (on the card) | `safe-sync` |
| **Sync + restart** (in the dialog) | `full-sync` |
| **Sync only (no restart)** (in the dialog) | `partial-sync` |

That is the whole mapping: the three buttons *are* the three sync modes that
[`kc env sync --mode …`](../reference/cli/kc-env-sync.md) takes inside the pod. Either way the
result lists the repositories that were cloned (or that nothing needed cloning), and after a *Sync
only* it names what was left unapplied and still needs the restart.

After a **Sync + restart** the dialog you tapped turns into that per-repository result, and the
environment's card is re-sent underneath it — so the card tracking the restart is the bottom-most
message, and there is only one of it.

### Sessions

**Sessions** (on a running environment) lists the environment's Claude sessions — name, state,
folder, last activity — with a **Stop `<name>`** and a **Clear `<name>`** button per session,
plus **Start new** and **Refresh**.

- **Start new** first asks *where*: a launch-folder picker with one row per candidate folder. Mind
  that the picker's **« Back** cancels — it is not "start it anyway".
- **Stop** ends the session for good — the slot is not restored. **Clear** abandons the
  conversation and starts a fresh one under the same name, in the same folder. Both confirm first.

The full story of sessions — the two kinds, what survives a restart, what VS Code reopens — is
[the sessions page](../behavior/sessions.md).

### The tunnel button

One button, whose label follows the tunnel's state: **Open tunnel** when it is up (tapping opens
it in your local VS Code), **Start tunnel** when it is not. The first-ever start asks for a
one-time device login, posted as a separate message with the link and the code — log in, then tap
**Start tunnel** again. Details: [the tunnel page](../behavior/tunnel.md).

### Rename

**Rename** turns the next message you type into the environment's display name — there is no
confirm, just type it. **Clear** on the prompt resets the name back to the environment id. A name
already used by another environment is rejected with a note, and the prompt stays open, so the
next thing you type is a retry.

When you send a name, the bot first posts a *Renaming…* line beneath it, and the environment's
card follows as a new message under that — the bot replies where you were looking, rather than
editing a card that has scrolled above your own message. The *Renaming…* line stays put; the
prompt above shrinks to a plain *Renamed to …* line with no buttons left on it, so there is only
ever one live card for an environment. Tapping **Clear** works the other way round, because a tap
has a card on screen already: that card is edited in place, and no new message appears.

## When the controller says no

A refused action — the node is full, the environment is in the wrong state for the verb, a name
conflicts — names the reason, and the screen you acted from stays where it was. Read it, fix it,
tap again. The reason always arrives as a fresh message at the bottom of the chat: below the card
you tapped, or — for an action you **typed**, a rename or a repository search — below the bot's
own *Searching for …* / *Renaming…* line, which stays put.

## Messages the bot sends on its own

Three kinds of message arrive without you asking:

- **Lifecycle updates** — the in-place card edits described above, or a fresh message when there
  is no card to edit.
- **Agent notifications** — an agent working inside an environment can ping you; its message is
  delivered to the chat as it sent it.
- **An environment's problems** — when an environment starts with leftover repository copies on
  disk (checkouts nothing uses any more), the bot posts a notification listing what that
  environment is reporting, with a single **Clean up** button under it. One tap removes **every**
  leftover copy the environment reports — there is no per-copy choice, and no confirm step — and
  the message rewrites itself with whatever is still outstanding, or *No outstanding issues.* when
  nothing is. That button lives on this message alone: the environment's card lists the copies
  among its warnings, but acting on them happens here.
