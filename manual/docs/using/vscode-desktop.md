# The desktop VS Code extension

A KubeCoder panel in your own VS Code, on your own machine. It shows every environment in the
fleet — running or not — with its status, what it is reporting, and the buttons that act on it:
start, stop, kill, retry, restart, reset, delete, rename, create, sessions, and the ways in. It is
the same set of things you can do from [Telegram](telegram.md), in a window you already have open.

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

1. Download <https://kubecoder.home/desktop/kubecoder-desktop.vsix>.
2. In VS Code, open the Extensions view, and from its `…` menu choose **Install from VSIX…**.
3. Pick the file you downloaded.

That is the only manual install you do. From then on the extension keeps itself current — see
[keeping it up to date](#keeping-it-up-to-date) below.

Nothing else has to be set up on your machine. The certificate your browser already trusts for
`kubecoder.home` is the one VS Code uses, so there is no certificate to import and no setting to
turn off. If you drive the dev instance instead, see
[which KubeCoder it talks to](#which-kubecoder-it-talks-to).

## Enrolling this machine

Open the KubeCoder icon in the Activity Bar. The first time, the panel is empty apart from two
buttons, because this machine holds no credential yet.

Press **Enroll This Machine**. It asks for a name to enrol under — your computer's own name,
pre-filled and editable — and then shows a **six-digit code** while it waits.

Meanwhile a prompt arrives in Telegram carrying that same name and code, with **Approve** and
**Deny** ([enrolling a machine](telegram.md#enrolling-a-machine)). Compare the two codes and
approve only if they match; that comparison is the whole check. The moment you approve, the panel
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

**KubeCoder: Clear Credential** on the command palette forgets the credential on this machine. It
does not revoke it — revoking is Telegram's
[`/clients`](telegram.md#clients-that-hold-a-credential).

## The panel

Two sections in the KubeCoder container: **Environments**, and **Capacity** pinned below it. Both
follow the fleet on their own — there is no refresh button anywhere, and none is wanted. When the
window is reconnecting, a spinner in the status bar reads *Connecting to KubeCoder…*.

### An environment row

The row is the environment's name, with an icon for its status. Hovering it shows the card:

- the status, the reason where there is one, and *Recovery mode* where the environment is in
  [one](../behavior/recovery-mode.md);
- the name and the environment id;
- the repository, the branch or tag where one is pinned, and the profile;
- everything it is reporting — [errors and warnings](../behavior/lifecycle.md#errors-and-warnings),
  in full, with no truncation;
- how its start-up setup went — the command still running, or each failed command with the tail of
  its output;
- the exposed port links, while it is running;
- **Open in Headlamp**, where the deployment offers a logs link.

A running environment carrying a warning takes the warning icon, so a row never looks healthy while
its hover reports a problem.

The row of the environment **this window is attached to** carries a coloured dot beside its name,
and loses its *open in this window* arrow for the transport it is attached over — that would open
the folder this window already has. The other transport's arrow stays, because it reaches the same
environment a different way.

### The buttons on a row

Left to right, and only the ones that apply:

| Button | What it does |
| --- | --- |
| **Open over SSH** / **in a New Window** | opens the environment [over SSH](../behavior/ssh.md), here or in a new window |
| **Open over the Tunnel** / **in a New Window** | the same, over [the tunnel](../behavior/tunnel.md) |
| **Start** / **Stop** / **Kill** / **Retry** | one slot, following the status — Stop on a running environment, Start on a stopped one, Kill mid-transition, and both Retry and Kill on an errored one |
| **Create Session** | starts a Claude session, on a running environment |
| **Open Files over SMB** | opens the environment's `/work` in your file manager, on a running environment where this KubeCoder serves the share ([reaching an environment's files](files.md)) |

**Restart, Reset, Delete and Rename have no button.** They live in the row's right-click menu —
Shift+F10 opens the same menu from the keyboard. VS Code draws no `…` on a tree row, so that menu
is their only route to those four verbs.

Kill, Restart, Reset and Delete each ask first, in a dialog naming what that verb costs. Start,
Stop, Retry and Rename do not.

The right-click menu offers its four verbs whatever the status is. Where one cannot run yet,
pressing it tells you so rather than the button being missing.

**The two open pairs appear only where your deployment has that transport**, and they appear on
every environment or on none — SSH and the tunnel are both deployment-wide switches. Where a
transport is configured but not up, the button is still there and pressing it says what is wrong.

The tunnel buttons do more than open: where the environment's tunnel is not running, pressing one
starts it and waits, then opens. The first time ever, that means the
[device login](../behavior/tunnel.md#the-device-login-once-ever) — a notification with the sign-in
link and the code, and the page opened for you. It is one login for the whole fleet, not one per
environment.

### Sessions

Expand a running environment to see its [Claude sessions](../behavior/sessions.md) — the
interactive ones and the headless ones alike, each with its title, its folder and how long since it
last did anything.

- **Attach** (the arrow) opens the session as a terminal panel in this window. It is offered only
  for a running interactive session **of the environment this window is attached to** — attaching a
  session means opening a terminal in its pod, and only an attached window has one.
- **Stop** ends the session, after asking.
- The **Create Session** button on the environment row above starts one, offering the environment's
  own folders to start it in.

The list refreshes itself while the row is open, so a session you started from Telegram or from a
shell shows up within about fifteen seconds. Starting or stopping one from this panel updates it at
once.

### Capacity

The bottom section is what the node has room for: measured memory against the node's allocatable
total, the memory committed to environments that hold a pod, the running-environment count against
the configured cap, and the node's name. Expand the count to see each environment's share.

The count turns yellow at the cap — the next create or start will be refused until a slot frees up
— and also where the node has no configured limit at all, which is not the same as no limit: a node
KubeCoder cannot size refuses every create and start on it.

Capacity is read only while the section is open, so collapsing it costs nothing.

## Creating an environment

The **+** in the Environments title bar opens a picker showing your recently used repositories.
Type to search across the ones you can reach; picking one asks to confirm, then creates it. The new
environment appears in the list and follows its own build from there.

**KubeCoder: Create Environment** on the command palette does the same thing.

## Settings

All four are under **KubeCoder** in Settings, and all four are per-machine rather than per-window
or per-folder.

| Setting | What it is |
| --- | --- |
| `kubecoderDesktop.controllerUrl` | the KubeCoder this window drives. Defaults to `https://kubecoder.home` |
| `kubecoderDesktop.showSshActions` | whether the SSH open buttons appear. On by default |
| `kubecoderDesktop.showTunnelActions` | whether the tunnel open buttons appear. On by default |
| `kubecoderDesktop.updateManifestUrl` | where the extension checks for a newer version of itself. Defaults to `https://kubecoder.home/desktop/latest.json`; empty means never check |

The two visibility settings only hide buttons — they turn nothing off. Where your deployment has
only one of the two transports, you will only ever see that one anyway; turn the other off if you
want the rows narrower.

## Keeping it up to date

When the window opens, and every few hours after, the extension compares itself against the version
your KubeCoder publishes. When there is a newer one it asks, and installs it only if you say yes,
then offers to reload the window.

- **A check that cannot reach your KubeCoder says nothing.** A laptop off the home network is not
  worth a popup; the next check tries again.
- **Declining is remembered for that window only.** You are not asked again until you restart VS
  Code, and a version newer still does get offered.
- **Each open window asks separately**, and each installs in turn.
- **Emptying `kubecoderDesktop.updateManifestUrl` turns the check off** entirely.

## Which KubeCoder it talks to

The controller URL and the update URL are two separate settings, and both default to the production
instance. Pointing a window at [the dev instance](instances.md) means changing both — otherwise it
drives one KubeCoder and updates itself from the other.

One window drives one fleet: there is no way to hold two KubeCoders in one panel, and none is
planned. Use a second VS Code window with a different setting scope if you need both at once.

## When nothing appears

- **The panel shows the first-run buttons again.** The controller has refused this machine's
  credential — it was revoked, or replaced by a later enrolment under the same name. Enrol again.
- **The status bar sits on *Connecting to KubeCoder…***. The controller is not answering at the URL
  in `kubecoderDesktop.controllerUrl`. Check you are on the network that can reach it, and that the
  URL is right for [the instance](instances.md) you meant.
- **A row is there but its buttons are not.** Every button is offered exactly where it is accepted;
  a transport's buttons are absent when the deployment does not have it, and the create-session
  button only appears on a running environment.
- **A session row has no attach arrow.** It attaches only sessions of the environment this window is
  attached to, and only running interactive ones.
