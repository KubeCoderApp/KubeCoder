# The desktop VS Code extension

A KubeCoder panel in your own VS Code, on your own machine. It holds every environment in the
fleet, with its status, what it is reporting, and the buttons that act on it: start, stop, kill,
retry, restart, reset, delete, rename, create, sessions, and the ways in. The list opens on the
environments that may need you; the stopped ones and the ones a program manages wait one click
away ([which environments the list shows](#which-environments-the-list-shows)). It is the same set
of things you can do from [Telegram](telegram.md), in a window you already have open.

It works whether or not that window is attached to an environment. That is the point: it is how you
reach an environment you have not opened yet, and how you create one without leaving the editor.

**This is not the extension that appears inside an attached window.** That one is installed for you
into the environment's own VS Code server and carries *that* environment's state — the restored
session terminals, the errors-and-warnings indicator, the `KubeCoder:` commands
([once you are attached](../behavior/tunnel.md#once-you-are-attached)). This one you install
yourself, on your laptop, once. The two are separate and both can be running in the same window.

## Installing it

The extension is published by your KubeCoder, not by a marketplace. Download it and install it from
the file:

1. Download <https://kubecoder.example.com/desktop/kubecoder-desktop.vsix>.
2. In VS Code, open the Extensions view, and from its `…` menu choose **Install from VSIX…**.
3. Pick the file you downloaded.

That is the only manual install you do. From then on the extension keeps itself current — see
[keeping it up to date](#keeping-it-up-to-date) below.

Nothing else has to be set up on your machine: no certificate to import, no setting to turn off and
no address to fill in. The extension drives the KubeCoder you downloaded it from —
[which KubeCoder it talks to](#which-kubecoder-it-talks-to) has the two settings that point it at
another one.

If the download is not found, that KubeCoder has no address of its own yet, which it writes into the
copy you download. Try again a little later; if it stays that way, it is one for whoever runs
KubeCoder.

## Enrolling this machine

Open the KubeCoder icon in the Activity Bar. The first time, the panel is empty apart from two
buttons, because this machine holds no credential yet.

Press **Enroll This Machine**. It asks for a name to enrol under — your computer's own name,
pre-filled and editable — and then shows a **six-digit code** while it waits.

Meanwhile a prompt arrives in the Telegram bot's alerts chat carrying that same name and code, with
**Approve** and **Deny** ([enrolling a machine](telegram.md#enrolling-a-machine)). Compare the two
codes and approve only if they match; that comparison is the whole check. The moment you approve, the panel
fills with the fleet.

A few things worth knowing about that wait:

- **Cancelling the wait does not cancel the request.** The prompt in Telegram stays answerable
  until it expires, five minutes after it was made. Enrolling again before then leaves two live
  requests with two different codes — so if you cancel, either answer the first prompt or let it
  expire before starting over.
- **Enrolling under a name that already has a credential replaces it.** The Telegram prompt says so.
  Whatever was holding the old credential has to enrol again.
- **A credential can be pasted instead.** **Enter a Credential** takes one you already hold. It is
  the fallback for a machine that cannot wait on a prompt, and it is how you move a credential you
  minted elsewhere.
- **Each VS Code window enrols on its own.** A window that was already open when you enrolled keeps
  showing the first-run panel until you reload it.
- **A slow keychain shows *KubeCoder: waiting for the keychain*.** Enrolling and entering a
  credential both wait for your machine's secret storage to answer before they store anything, so
  if it asks you to unlock it, that prompt is what they are waiting on.

**KubeCoder: Clear Credential** on the command palette forgets the credential on this machine. It
does not revoke it — revoking is the Telegram bot's
[**Clients**](telegram.md#clients-that-hold-a-credential) screen, on **Home**.

## The panel

Three sections in the KubeCoder container: **Environments**, **[Timers](#timers)** below it, and
**Capacity** pinned at the bottom. All three follow the fleet on their own — there is no refresh
button anywhere, and none is wanted. When the
window is reconnecting, a spinner in the status bar reads *Connecting to KubeCoder…*.

### Which environments the list shows

**The Environments list opens on the environments that may need you.** It leaves out two kinds
that need nothing:

- **stopped ones** — stopped, not in [recovery mode](../behavior/recovery-mode.md), and carrying no
  [error or warning](../behavior/lifecycle.md#errors-and-warnings);
- **managed ones** — environments a program created as its own (with the automation adapter's
  [`managed`](automation.md#the-tools), for one), in any status but *error*, not in recovery mode,
  and carrying no error or warning.

A managed environment that has gone wrong — errored, in recovery mode, or reporting a problem — is
in the list whoever manages it, because at that point it is yours to look at. The environment this
window is attached to is always in the list, whatever its state.

When the list leaves anything out, the dimmed text after the *Environments* title counts what, by
kind, as in *7 stopped · 3 managed*, and a kind with none left out is not shown. A managed
environment counts as managed whatever its status, so a stopped managed one is counted once, as
managed.

**The eye icon** in the Environments title bar, *Show hidden environments*, swaps the list for
exactly the environments it leaves out: one list, not grouped by status, with *hidden* in the
dimmed text after the title. A **Back** arrow takes the eye's place there and brings the first list
back. Starting a stopped environment from the second list brings the first one back as well, since
that is where the environment goes as it starts; a managed environment stays in the second list
whatever its status, so starting one leaves you there. The rows and their buttons work the same in
either. Nothing is remembered: every window opens on the first list.

When the first list has nothing to show, the panel reads *No environments are running.*, with a
**Show stopped and managed environments** button under it where anything is left out.

Both lists are in name order — the display name, or the environment id where there is none — with
the numbers in a name in their order: `dev 2` comes before `dev 10`.

### An environment row

The row is the environment's name, with an icon for its status. Hovering it shows the card:

- the status, the reason where there is one, and *Recovery mode* where the environment is in
  [one](../behavior/recovery-mode.md);
- the name and the environment id;
- the repository, the branch or tag where one is pinned, and the profile;
- *Managed by* and the client's name, where a program manages it;
- everything it is reporting — [errors and warnings](../behavior/lifecycle.md#errors-and-warnings),
  in full, with no truncation;
- how its start-up setup went — the command still running, or each failed command with the tail of
  its output;
- the exposed port links, while it is running;
- **Open in Headlamp**, where the deployment offers a logs link.

A running environment carrying a warning takes the warning icon, so a row never looks healthy while
its hover reports a problem. After you press **Start**, the stopped icon spins until the controller
has accepted the start, and the row offers no second Start meanwhile.

The row of the environment **this window is attached to** carries a coloured dot beside its name,
and loses **both** open buttons for the transport it is attached over — this window already has that
folder open, and neither button takes you anywhere new. The other transport's two buttons stay,
because they reach the same environment a different way.

The row of a **managed** environment carries an **M** beside its name — beside the dot, where this
window is attached to it — and its card names the client that manages it.

### The buttons on a row

Left to right, and only the ones that apply:

| Button | What it does |
| --- | --- |
| **Open over SSH** / **in a New Window** | opens the environment [over SSH](../behavior/ssh.md), here or in a new window |
| **Open over the Tunnel** / **in a New Window** | the same, over [the tunnel](../behavior/tunnel.md) |
| **Start** / **Stop** / **Kill** / **Retry** | one slot, following the status — Stop on a running environment, Start on a stopped one, Kill mid-transition, and both Retry and Kill on an errored one |
| **Create Session** | starts a Claude session, on a running environment |
| **Open Files over SMB** | opens the environment's `/work` in your file manager, on a running environment where this KubeCoder serves the share ([reaching an environment's files](files.md)) — on Windows, once the share has answered |

**Restart, Reset, Delete and Rename have no button.** They live in the row's right-click menu —
Shift+F10 opens the same menu from the keyboard. VS Code draws no `…` on a tree row, so on the row
that menu is the only route to those four verbs;
[**KubeCoder: Open Environment…**](#reaching-any-environment) reaches them too.

Kill, Restart, Reset and Delete each ask first, in a dialog naming what that verb costs. Start,
Stop, Retry and Rename do not.

**The menu shows only the verbs the status allows** — the same four, at the same statuses, that the
environment's Telegram card offers:

| Verb | Where it appears |
| --- | --- |
| **Restart** | a running environment |
| **Reset** | a stopped one |
| **Delete** | every status except *stopping* |
| **Rename** | every status except *deleting* |

So the menu is often short: a *deleting* environment offers Delete alone, a *stopping* one Rename
alone. A verb you cannot see is one that would have been refused.

**The two open buttons of a pair come and go together, and only on a running environment.** Stop an
environment and both pairs disappear from its row, along with Create Session and Open Files over
SMB. Its [session rows](#sessions) do not disappear — they stay, muted and with no buttons. A pair
also needs your deployment to have that transport at all — SSH and the tunnel are both
deployment-wide switches, so a pair is on every running environment or on none. The one exception is
an environment that [has no address](../behavior/lifecycle.md#errors-and-warnings): it has no SSH
pair until it gets one. Where a transport is configured but not up, its buttons are still there and
pressing one says what is wrong.

The tunnel buttons do more than open: where the environment's tunnel is not running, pressing one
starts it and waits, then opens. The first time ever, that means the
[device login](../behavior/tunnel.md#the-device-login-once-ever) — a notification with the sign-in
link and the code, and the page opened for you. It is one login for the whole fleet, not one per
environment.

**On Windows, Open Files over SMB checks the share before it opens anything.** The press checks
that `\\<env-id>.envs.example.com\work` can be reached first, and hands the share to the file
manager only once that check has answered. Where it cannot be reached, nothing opens. What you get
instead is a warning naming the path — that it could not be reached, or that there was no answer
within sixty seconds — and then *Open Explorer and paste the path into its address bar.* A
**Copy path** button on that warning puts the path on your clipboard, so it never has to be retyped.
A check still going after two seconds raises a *KubeCoder: connecting to
`\\<env-id>.envs.example.com\work`* notification you can cancel; cancelling ends the press with a
warning saying the share was still connecting, carrying that same instruction and button, and
nothing opens even if the share answers a moment later.
Pasting the path into Explorer yourself is the ordinary route to the share — see
[reaching an environment's files](files.md). On Linux the share goes straight to the file manager,
with no check in front of it.

### Sessions

Expand an environment to see its [Claude sessions](../behavior/sessions.md) — each with its title,
its folder and how long since it last did anything. **An environment row opens only when it has
sessions**: no expander arrow means none right now, and the arrow appears the moment one starts.

The rows keep themselves current. A session started or ended anywhere — Telegram, a shell in the
pod, [automation](automation.md) — appears and disappears here on its own, and a title changes as
Claude works. Nothing is polled and there is nothing to refresh.

**Headless sessions sit at the bottom of the list, below the interactive ones and in a muted
colour.** They have no terminal to attach, so **Stop** is the only button they carry.

**A stopped environment shows the interactive sessions it will bring back**, muted and with no
buttons at all — they say what is waiting inside it rather than offering anything to do about it,
and a hover marks the state they show as last known. Headless sessions are not among them: they do
not survive the pod, so listing one would promise a session the next start does not restore. Nothing
clears the rows while the environment is down; start it, and they become whatever it then actually
has.

- **Attach** (the arrow) opens the session as a terminal panel in this window. It is offered only
  for a running interactive session **of the environment this window is attached to** — attaching a
  session means opening a terminal in its pod, and only an attached window has one. Pressing it on a
  session that already has a panel brings that panel up and puts the cursor in it, rather than
  opening a second one — so it also works as a way back to a terminal you have hidden.
- **Stop** ends the session, after asking.
- The **Create Session** button on the environment row above starts one. It asks which folder to
  launch in, listing the environment's project folders and — first, when it is not already one of
  them — the folder the environment is configured to start in. An environment with no project
  folders at all is not asked: the session starts in its configured folder.

The list refreshes itself while the row is open, so a session you started from Telegram or from a
shell shows up within about fifteen seconds. Starting or stopping one from this panel updates it at
once.

### Timers

The middle section lists every project's [timers](../behavior/timers.md) — prompts KubeCoder runs on
a schedule — by title and then repository, so a row stays where it is as its timer runs. A row is
the timer's title, with its repository and next run beside it: `03:00` for today, `20 Sep 03:00` for
another day, `20 Sep 2027 03:00` for another year, or *no next run* for a one-off that has already
run. A one-off waiting on a [retry](../behavior/timers.md#a-one-off-that-fails-is-retried) shows
*retry 1 at 10:00*, the retry's number and when it is due, and one whose retries are used up shows
*in error*. Times show in the deployment's timezone, the one a timer's `cron` is read in, without
naming it; a zone this machine's VS Code does not know reads as UTC. While a scheduled run waits for
an environment slot at a full node, the next run gives way to *Queued until 03:30 — waiting for an
environment slot*, under the spinning icon.

| Icon | Means |
| --- | --- |
| spinning, blue | a run is in flight |
| slashed circle, red | a one-off is in error: its retries are used up, and it runs again only on Run Now |
| warning, yellow | its latest run was skipped |
| error, red | its latest run failed |
| clock | otherwise: its latest run succeeded, or it has not run yet |

Hovering a row shows the rest: the schedule, the next run, *In error. Its retries are used up: it
runs again only on Run Now.* for a one-off in error, the run in flight and where it is running
— or the *Queued until* line while it waits — then the last success and the last failure, kept
apart, each with when it started and where it ran. The failure also says skipped or failed and why,
and names every environment the run looked at and could not use, with the reason.

- **Run Now** (the play button) starts one extra run of the timer straight away. It is absent while
  a run is in flight. On a one-off being retried, a Run Now that succeeds ends the retries: a
  waiting retry is cancelled, and a one-off in error leaves it.
- **Delete**, in the row's right-click menu, asks first, naming the timer and its repository.

A timer deleted elsewhere since its row was drawn says so rather than being acted on, and a refusal
is reported with KubeCoder's reason. Neither verb touches the row: it moves when the timer does, as
it does in every other window.

There is no way to create a timer here: use [`kc timer create`](../reference/cli/kc-timer-create.md)
in one of the project's environments, or the automation adapter's
[`create_timer`](automation.md#timers). Nothing pops up when a run is skipped or fails: the row's icon
changes, and [Telegram](telegram.md#messages-the-bot-sends-on-its-own) is where it is announced. The
same goes for an environment on a timer
[overflow slot](../behavior/timers.md#an-environment-on-an-overflow-slot-is-always-stopped) stopped
at a run's end: only Telegram tells you, and nothing here shows it.

### Capacity

The bottom section is what the node has room for: measured memory against the node's allocatable
total, the memory committed to environments that hold a pod, the running-environment count against
the configured cap, and the node's name. Expand the count to see the share of each environment
that is running, starting or stopping; stopped environments are not listed.

While scheduled timer runs have started environments on
[overflow slots](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) above the cap,
the count names them: *9 / 8 (1 on a timer overflow slot)*. Environments whose project is
[capacity-exempt](../reference/config-yaml.md#capabilitiescapacityexempt) hold no slot and are not
in the count; while any is on the node, the count against the cap names them after it:
*5 / 5 (+2 exempt)*.

The count turns yellow at the cap — the next create or start will be refused until a slot frees up,
though a scheduled timer run may still take an overflow slot and a capacity-exempt environment still
starts — and also where the node has no configured limit at all, which is not the same as no
limit: a node KubeCoder cannot size refuses every create and start on it.

Capacity is read only while the section is open, so collapsing it costs nothing. While it is open
the figures keep themselves current: they are re-read every five minutes, and again whenever an
environment changes state — which is when the numbers actually move.

## Creating an environment

The **+** in the Environments title bar opens a picker showing your recently used repositories.
Type to search across the ones you can reach; picking one asks to confirm, then creates it. The new
environment appears in the list and follows its own build from there.

**KubeCoder: Create Environment** on the command palette does the same thing.

## Reaching any environment

**KubeCoder: Open Environment…** on the command palette reaches every environment, the ones the
list leaves out included. It lists them all under three headings — *running*, *stopped* and
*managed* — with each one's status beside it, in name order under each heading, and typing filters
them. A managed environment is under *managed* whatever its status, and *running* holds every other
environment that is not stopped: an errored one, and one in the middle of a start or a stop,
included.

Pick one, and the next list is what you can do with it: exactly the buttons and right-click verbs
its row offers at that status — the open buttons, the Start, Stop, Kill or Retry of its slot,
Create Session, Open Files over SMB, Restart, Reset, Delete and Rename, as they apply. Each does what
its button or menu entry does, asking first where that one asks. An environment deleted while the
first list was open says so instead.

The command is there once this machine holds a credential the controller has not refused.

## Opening this manual

The question-mark icon beside the **+** in the Environments title bar opens this manual in your
browser. It is always there: it needs no credential and no environment, so it works on a machine
that cannot enroll.

It opens the manual belonging to the KubeCoder the window is pointed at, so a window on
[the dev instance](instances.md) opens that instance's copy. Nothing to configure — the address
comes from the controller setting below. When nothing opens, a message says which of the two
reasons it was: the controller setting is empty or not a usable address, or your desktop turned the
address down.

**KubeCoder: Open Help** on the command palette does the same thing.

## Settings

All four are under **KubeCoder** in Settings, and all four are per-machine rather than per-window
or per-folder.

| Setting | What it is |
| --- | --- |
| `kubecoderDesktop.controllerUrl` | the KubeCoder this window drives. Defaults to the one you downloaded the extension from |
| `kubecoderDesktop.showSshActions` | whether the SSH open buttons appear. On by default |
| `kubecoderDesktop.showTunnelActions` | whether the tunnel open buttons appear. On by default |
| `kubecoderDesktop.updateManifestUrl` | where the extension checks for a newer version of itself. Defaults to `/desktop/latest.json` on the KubeCoder you downloaded the extension from, beside the VSIX; empty means never check |

The two visibility settings only hide buttons — they turn nothing off. Where your deployment has
only one of the two transports, you will only ever see that one anyway; turn the other off if you
want the rows narrower.

## Keeping it up to date

When the window opens, and every few hours after, the extension compares itself against the version
your KubeCoder publishes. When there is a newer one it downloads and installs it without asking,
and then offers to reload the window. Until you reload, that window goes on running the version it
started with.

- **Nothing is reported when an update fails.** A laptop off the home network, a download that did
  not finish, an install VS Code turned down — none of them is worth a popup, and the next check
  tries again.
- **Each open window updates itself**, so with several windows open the reload offers arrive at
  different times rather than together. Reload each one when it suits you.
- **Emptying `kubecoderDesktop.updateManifestUrl` turns updating off** entirely.

## Which KubeCoder it talks to

The controller URL and the update URL are two separate settings, and both default to the KubeCoder
you downloaded the extension from. Every update comes from the KubeCoder in the update URL and
carries that one's address in both defaults, so an extension whose settings you leave alone stays
with the KubeCoder it came from.

It stays with that *address*. Where your KubeCoder is reached at an IP address and gets another one,
install the extension again from the new address.

Pointing a window at another one — from production at [the dev instance](instances.md), say — means
changing both to the address you reach that instance on in a browser. Change the controller URL
alone, and the window drives one KubeCoder while updating itself from the other. Change the update
URL alone, and the next update moves the window to that other KubeCoder as well. The help button
needs no setting of its own: it follows the controller URL, so it always opens the manual of the
KubeCoder you are driving.

One window drives one fleet: there is no way to hold two KubeCoders in one panel, and none is
planned. Use a second VS Code window with a different setting scope if you need both at once.

## When nothing appears

- **The panel shows the first-run buttons again.** The controller has refused this machine's
  credential — it was revoked, or replaced by a later enrolment under the same name. Enrol again.
- **The panel says your secret storage could not be read.** VS Code could not read the credential
  off your machine's keychain, so KubeCoder does not know which one this machine holds. Unlock the
  keychain and reload the window. If it stays that way, **Enroll This Machine** or **Enter a
  Credential** writes a fresh credential over whatever is stored, and **KubeCoder: Clear
  Credential** throws away what is there.
- **The status bar sits on *Connecting to KubeCoder…***. The controller is not answering at the URL
  in `kubecoderDesktop.controllerUrl`. Check you are on the network that can reach it, and that the
  URL is right for [the instance](instances.md) you meant.
- **An environment is not in the list.** It is stopped or managed, and needs nothing from you: the
  line above the list counts what is left out. The eye in the title bar shows them all, and
  **KubeCoder: Open Environment…** reaches any one of them by name.
- **A row is there but its buttons are not.** Every button is offered exactly where it is accepted.
  A transport's buttons are absent when the deployment does not have it; the open pairs, Create
  Session and Open Files over SMB all need a running environment; Open over SSH and Open Files over
  SMB also need the environment to have an address; and the right-click menu carries only the verbs
  that environment's status allows.
- **Open Files over SMB opened nothing, and warned about the path instead.** On Windows the
  extension checks that `\\<env-id>.envs.example.com\work` can be reached before opening it, and
  opens nothing when it cannot — the machine cannot reach the share, or you cancelled the wait. Take
  the path off the message with **Copy path** and paste it into Explorer's address bar yourself;
  [reaching an environment's files](files.md) has the address and the credentials the share asks
  for.
- **A session row has no attach arrow.** It attaches only sessions of the environment this window is
  attached to, and only running interactive ones.
- **A session row has no buttons at all.** Its environment is not running. The rows are the
  interactive sessions it will bring back when it starts, kept so you can see what is inside it;
  start the environment to act on them.
- **An environment row has no expander.** It has no sessions right now. The arrow appears as soon as
  one starts, wherever it was started from.
- **A timer row has no Run Now button.** Its timer has a run in flight; the button comes back when
  the run ends.
