# The VS Code tunnel

The tunnel attaches **your local VS Code** to the environment's pod: same files, same processes, same
Claude sessions the agent is working in — edited from your own editor rather than a browser.

It is a VS Code *dev tunnel* (`code tunnel`, run by the environment itself), so nothing is exposed
to the network and no port is forwarded — the pod dials out, and your editor meets it there.

## Your deployment decides whether there is one

The tunnel is **deployment-wide and off unless it is turned on**:
[`codeTunnel.enabled`](../reference/controller-yaml.md#codetunnel) in the deployment's
`controller.yaml` is the whole switch. Where it is off, no environment has a tunnel and no surface
offers one: there is no button on the card and no link to open, and [SSH](ssh.md) is then the way
to attach an editor — where the deployment turns *that* on, since it is a switch of its own.
Nothing in a repository's [`.kubecoder/config.yaml`](../reference/config-yaml.md) changes that —
there is no per-repository key for the tunnel, so one environment cannot have one where its
neighbour does not.

Where it is on, **every** environment gets its own tunnel, with its own identity, so two
environments running side by side never collide. The same block's `autoStart` decides when it comes
up: with `autoStart: true` the tunnel **starts with the pod**, and otherwise it waits to be started
on demand — one tap, described below.

There is no *Stop tunnel* control. The tunnel's life is the pod's life: stopping (or restarting) the
environment takes the tunnel with it, and starting the environment brings it back.

## Opening it

Where the tunnel is on, a running environment's card in Telegram shows a **single button** whose
identity follows the tunnel's state:

- **Open tunnel** — the tunnel is up and has a link. Tapping it opens the link, which hands your
  local VS Code a `vscode://` deep link and attaches it to the pod.
- **Start tunnel** — the tunnel is not up (yet). Tapping it starts it and re-renders the
  environment; the button becomes *Open tunnel* once the tunnel reports itself active. You do not
  have to tap anything or re-open the card to see that: the card follows the tunnel's state on its
  own, so a tunnel that comes up during a start-up flips the button by itself.

The link opens the environment's working directory — or, when the project root holds exactly one
`*.code-workspace` file, that workspace file — in a **new** VS Code window, leaving whatever you
already had open where it was.

[The desktop extension](../using/vscode-desktop.md) is the other way in, and it gives you the choice
of window: two buttons on the environment's row, one opening it where you are and one opening a new
window. Both do the starting for you — press one on an environment whose tunnel is down and it
starts the tunnel, waits, and opens when it is up. The device login below still happens the first
time ever, as a notification rather than a Telegram message. There is no `window.openFoldersInNewWindow` to set on your machine
for that, and nothing to configure per environment.

## The device login — once, ever

The first time a tunnel is started, VS Code needs a device login: a URL and a short code you enter in
a browser to sign the tunnel in.

The bot sends that as a **one-off alert** to its alerts chats, carrying the verification link and the
code. Complete the login in your browser, then tap **Start tunnel** again — the alert has no button
of its own, because it is not a screen, it is a note.

**You do this once for the whole system, not once per environment.** The login is held centrally and
referenced by every environment, so an environment created next month starts its tunnel already
signed in. A refreshed login is likewise shared: there is no per-environment copy to go stale.

## Once you are attached

- The **session-restore extension** is put there for you, in a tunnel window and in a
  [Remote-SSH](ssh.md) one alike, and reopens a terminal panel per live Claude session, attached — see
  [what VS Code restores](sessions.md#what-vs-code-restores). You install nothing either way.
  It is not the same thing as [the desktop extension](../using/vscode-desktop.md), which you do
  install yourself and which holds the whole fleet rather than this one environment; both can run
  in one window.
- The same extension carries the environment's **errors and warnings** into the window. When the
  environment reports any, a **status-bar indicator** appears — *KubeCoder:
  1 error and 2 warnings*, or *KubeCoder: Recovery mode* when the environment is in
  [one](recovery-mode.md) — and hovering it lists the entries in full: each one's severity and
  title, plus the detail and the time on the entries that carry them. These are the environment's
  own entries, the ones [errors and warnings](lifecycle.md#errors-and-warnings) describes. One
  message appears with it, carrying the first entry and a `(+N more)` tail when there are others.
  Clicking the indicator, or the **Restart** button on that message, opens the restart dialog —
  [where you run it](restart.md#where-you-run-it).

  **The indicator is live.** The window holds an open connection to the environment and is sent its
  whole state whenever it changes, so an entry the environment picks up while you are attached
  appears on the indicator without you reopening anything — with its message, once — and an entry
  that stops being true takes itself off again. When the list empties, the way into that restart
  dialog goes with it — nothing brings it back — and the indicator goes too, unless the environment
  is still running its start-up setup (below). Restarting an environment that is reporting nothing is
  the palette's job instead: **KubeCoder: Restart Environment**, below. If the window loses touch
  with the environment it keeps showing what it last knew rather than clearing — and picks up again
  when the connection comes back.

  While the environment is still running its **start-up setup** — the
  [`packages:`](../reference/config-yaml.md#packages) installs and the
  [`setup:`](../reference/config-yaml.md#setup) commands — and reporting nothing, the indicator
  reads *KubeCoder: setup running* with a spinning icon. No message comes with it and clicking it
  does nothing: there is nothing to read and nothing to act on yet. It goes when the setup finishes,
  and it shows on a window that attached partway through as readily as one that was there from the
  start. Anything the environment does report takes the indicator over, spinner or no spinner.

  While a restart you started **from the indicator** is running, it turns into *KubeCoder:
  restarting* with a spinning icon, in place of the counts, and turns back when the restart ends
  however it ends — showing what the environment reports at that moment. It is the only progress you
  get — nothing announces that it finished. A restart started from the palette entry instead leaves
  the indicator alone, still showing whatever the environment last reported. (An accepted restart
  takes the pod down with the window, so what you see after it is whatever the reconnecting window is
  sent.)

  The **setup read** is what makes a window that came up while the environment was still installing
  packages hear about an install that then failed: it attaches to an environment reporting nothing,
  gets no indicator, and gains one — message included — the moment setup is over. Where setup had
  already finished before the window attached, that read only confirms what the attach read found;
  where it never finishes, no read is taken and nothing appears.
- The VS Code Remote server (the big download) is **persisted across pod restarts**, so reconnecting
  to an environment you have used before does not re-download it. Each start keeps the servers the
  tunnel ran most recently and deletes older ones
  ([what is kept](persistence.md#per-environment-the-persistent-overlays)).
- **Settings you save at *Machine* scope are shared by every environment.** They land in one file for
  the whole KubeCoder rather than in the environment's own VS Code directory, so an editor
  preference you set once in an attached window is there in the next environment you attach to, and
  a [Reset](lifecycle.md#reset) does not take it back. KubeCoder writes nothing into it — it is
  created as an empty `{}` the first time any environment starts and never touched again. That one
  file is the only VS Code settings file KubeCoder shares; anything you save at another scope is
  where VS Code normally puts it. See
  [what survives](persistence.md#the-one-home-every-environment-shares).
- A **restart** — [the verb](restart.md), or a Stop and a Start — takes the tunnel down and brings it
  back up. Your editor reconnects; expect the panels to be reopened for the sessions that survived,
  which for interactive sessions is all of them (see
  [sessions](sessions.md#what-survives-a-pod-restart)).
- **A disconnection you did not ask for costs you the session panels**, within a few minutes —
  a closed lid, a dropped network, the tab closed. A window you only left in the background keeps
  them. The sessions themselves are untouched and
  reopening the panels is one palette command; the reason it works this way is
  [a window that goes away loses its panels](sessions.md#a-window-that-goes-away-loses-its-panels).

## The KubeCoder commands

The same extension puts the environment's own verbs on the **command palette** — press `F1` and type
`KubeCoder` — so you can reach them without opening a terminal and typing `kc`:

| Palette entry | What it does |
| --- | --- |
| **KubeCoder: Start Claude Session** | opens a terminal panel running the [session picker](sessions.md#the-picker) and attaches the session you choose *in that panel* |
| **KubeCoder: Restore Session Terminals** | re-runs the startup restore — [what VS Code restores](sessions.md#what-vs-code-restores) |
| **KubeCoder: Setup Project**, **Build Project**, **Test Project**, **Lint Project** | runs that [`kc project`](../reference/project-yaml.md) verb in a terminal |
| **KubeCoder: List Project Components** | `kc project list`, in a terminal likewise |
| **KubeCoder: Project Info** | `kc project info`, in a terminal likewise |
| **KubeCoder: Stop Environment** | asks for confirmation, then [stops the environment](lifecycle.md#stop) — this window loses its connection |
| **KubeCoder: Restart Environment** | asks for confirmation, then [restarts the environment](restart.md) — this window loses its connection while the pod is recreated |

**Start Claude Session also has a button.** It sits in the terminal panel's own title bar as a
sparkle icon that hovers as *KubeCoder: Start Claude Session*, the same name the palette gives it,
and pressing it does what the palette entry does — the same panel, the same picker.

There is nothing to set up and nothing to copy from one repository to the next — attach the window
and they are there. Nothing is written into your repository's `.vscode/` to provide them, and nothing
appears under "Tasks: Run Task". The `kc project` entries *do* run their verb as a VS Code task, but
that task is built when you press the entry and belongs to no task list; pressing the palette entry
is the only way to reach it.

Two things behave differently from a terminal you opened yourself:

- **The session entry closes its panel; the `kc project` entries keep theirs.** *Start Claude
  Session* has no shell underneath it, the way a [session panel](sessions.md#what-vs-code-restores)
  has none — the session *is* the panel, so leaving it closes the tab instead of dropping you at a
  prompt, and nothing lands in your shell history. The `kc project` entries run as tasks for the
  opposite reason: a task's terminal outlives the command in it, so cancel a run or watch a build
  fail and the output is still there to read. Each verb keeps a terminal of its own — re-running
  *Build Project* comes back to the same one, while *Test Project* opens its own.
- **The `kc project` entries always run in the environment's own repository** — the one
  `.kubecoder/config.yaml` was taken from — whatever folder you have open in the editor. They pass no
  component selection either, so they run the whole project, exactly as bare `kc project build` does
  from that repository's root. A repository with no `.kubecoder/project.yaml` gets a message saying
  so, with a button that [creates a starter one](../reference/project-yaml.md#starting-one-from-vs-code).
  If the repository is missing, is not a directory, or cannot be read at all, you get a notification
  naming the path and what is wrong with it, and nothing runs.

*Start Claude Session* runs the picker from `/work` with the *Current folder* row left off, so the
tab offers the environment's project folders and nothing else — there is no reason to start a session
in `/work` itself. The session attaches **in the panel the command opened**, so that panel is the
session, and the extension is told which session landed in it: a later *Restore Session Terminals*
recognises it and opens no second panel onto it. Close the panel and the session is still running —
the next restore reopens it, like any other.

## Telling two windows apart — the window title

Two VS Code windows attached to two different environments look identical in the title bar. The
session-restore extension fixes that by contributing **two window-title variables**,
`${kubecoderRootName}` and `${kubecoderEnvironmentName}`. They are alternatives to each other — pick
the one that suits the title you want.

**You write the setting; the extension does not.** It contributes the variables and nothing else — no
VS Code setting is written for you, and there is no title format the extension owns.

### `${kubecoderRootName}` — the environment's identity, in place of `${rootName}`

This one is a **complete replacement for the built-in `${rootName}`**, so the short route is to swap
one for the other in whatever `window.title` you already have. Everything else in your title is
untouched. For the identity on its own:

```json
"window.title": "${kubecoderRootName}"
```

What it renders, for an environment whose id is `pvginkel-iotsupport-123456`:

| Window opened as | Display name | `${kubecoderRootName}` renders |
| --- | --- | --- |
| folder | unset | `IoTSupport [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | unset | `IoTSupport (Workspace) [KubeCoder: pvginkel-iotsupport-123456]` |
| folder | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |
| workspace | set | `IoTSupport-Env-1 [KubeCoder: pvginkel-iotsupport-123456]` |

So the label is the environment's **display name** when one is set, and the folder or workspace name
otherwise; the ` (Workspace)` marker appears **only** on that fallback; and the environment's id is
always appended in brackets.

### `${kubecoderEnvironmentName}` — the name on its own

This one carries the environment's name and nothing else: no folder or workspace name, no
` (Workspace)` marker, no bracketed id. It is for a title you are composing yourself — drop it into a
template of your own, beside whichever of VS Code's own variables you already use:

```json
"window.title": "${kubecoderEnvironmentName}"
```

| Display name | `${kubecoderEnvironmentName}` renders |
| --- | --- |
| set | `IoTSupport-Env-1` |
| unset | `pvginkel-iotsupport-123456` |

With no display name set it falls back to the environment's **id** — never to the folder or workspace
name, which this variable does not look at.

**Both follow a rename live.** Change the display name — [`kc env rename`](../reference/cli/kc-env-rename.md),
or **Rename** in [Telegram](../using/telegram.md) — and the title re-renders on its own. There is no
reload to do and nothing to re-apply.

## Stopping, restarting, and the reservation limit

A running tunnel holds one **reservation** with VS Code's dev-tunnel service, and an account has only
a small number of them to give out. KubeCoder keeps its own count of the reservations it holds and
manages them for you.

**A stopped environment keeps its tunnel for ten minutes.** Stopping or restarting an environment does
not release its tunnel reservation straight away — it lingers. Start the environment again within that
window and it comes back on the **same tunnel**: your local VS Code reconnects to the identity it
already knew, without the cascade of error popups a brand-new tunnel identity would trigger.
If the environment is still stopped ten minutes on, the reservation is released.

**A Reset is different here.** The tunnel's identity is one of the environment's own persistent home
directories, and [Reset](lifecycle.md#reset) wipes those — so a reset environment cannot come back
on the tunnel it had. KubeCoder releases that reservation before the wipe rather than leaving it
stranded on the account, and the environment registers a fresh one as it comes back up, which puts
it under the limit below exactly as a Start is.

**A Kill is no different here.** [Kill](lifecycle.md#kill) removes the pod with zero grace, but it
still records the same *stopped* intent, so its tunnel reservation lingers and is released on the same
ten-minute schedule as a graceful Stop — a Kill leaves no tunnel registration orphaned behind it.

**At the limit, an idle environment gives up its slot.** KubeCoder holds at most
[`maxTunnels`](../reference/controller-yaml.md#maxtunnels) reservations (10 by default). Start an
environment when every slot is taken and KubeCoder reclaims the slot of whichever environment has been
**shut down the longest**, releasing that tunnel immediately — ahead of its ten-minute linger — and
gives the slot to the one you are starting. A *running* environment's tunnel is never taken this way.

**If every slot belongs to a running environment, the new one starts without a tunnel.** When the
limit is reached and no shut-down environment is available to reclaim from, the environment you start
still comes up normally — but KubeCoder reserves no slot for its tunnel, and its card carries a
**warning** saying so. Its tunnel may stay inactive until a slot frees up.
