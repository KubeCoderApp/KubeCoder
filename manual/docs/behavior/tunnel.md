# The VS Code tunnel

The tunnel attaches **your local VS Code** to the environment's pod: same files, same processes, same
Claude sessions the agent is working in — edited from your own editor rather than a browser.

It is a VS Code *dev tunnel* (`code tunnel`, run by the environment itself), so nothing is exposed
to the network and no port is forwarded — the pod dials out, and your editor meets it there.

## It is on by default

The tunnel **starts with the pod**. Every environment gets its own tunnel, with its own identity, so
two environments running side by side never collide. `codeTunnel.autoStart` in
`.kubecoder/config.yaml` turns the automatic start off; the tunnel can still be started on demand
afterwards.

There is no *Stop tunnel* control. The tunnel's life is the pod's life: stopping (or restarting) the
environment takes the tunnel with it, and starting the environment brings it back.

## Opening it

On a running environment, Telegram shows a **single button** whose identity follows the tunnel's
state:

- **Open tunnel** — the tunnel is up and has a link. Tapping it opens the link, which hands your
  local VS Code a `vscode://` deep link and attaches it to the pod.
- **Start tunnel** — the tunnel is not up (yet). Tapping it starts it and re-renders the
  environment; the button becomes *Open tunnel* once the tunnel reports itself active.

The link opens the environment's working directory — or, when the project root holds exactly one
`*.code-workspace` file, that workspace file.

## The device login — once, ever

The first time a tunnel is started, VS Code needs a device login: a URL and a short code you enter in
a browser to sign the tunnel in.

The bot posts that as a **one-off message** carrying the verification link and the code. Complete the
login in your browser, then tap **Start tunnel** again — the message has no button of its own,
because it is not a screen, it is a note.

**You do this once for the whole system, not once per environment.** The login is held centrally and
referenced by every environment, so an environment created next month starts its tunnel already
signed in. A refreshed login is likewise shared: there is no per-environment copy to go stale.

## Once you are attached

- The **session-restore extension** is installed into the tunnel automatically and reopens a terminal
  panel per live Claude session, attached — see [what VS Code restores](sessions.md#what-vs-code-restores).
  It declares a floor of **VS Code 1.93**, so keep your local editor at or above that: an older one
  does not load it, and that costs the panels as well as the window title below.
- The VS Code Remote server (the big download) is **persisted across pod restarts**, so reconnecting
  to an environment you have used before does not re-download it.
- A **restart** — a Stop/Start, or a `full-sync` — takes the tunnel down and brings it back up. Your
  editor reconnects; expect the panels to be reopened for the sessions that survived, which for
  interactive sessions is all of them (see [sessions](sessions.md#what-survives-a-pod-restart)).

## Telling two windows apart — the window title

Two VS Code windows attached to two different environments look identical in the title bar. The
session-restore extension fixes that by contributing **one window-title variable**,
`${kubecoderRootName}`, carrying the environment's identity.

**You write the setting; the extension does not.** It contributes the variable and nothing else — no
VS Code setting is written for you, and there is no title format the extension owns. The variable is
a **complete replacement for the built-in `${rootName}`**, not something to use beside it, so the
short route is to swap one for the other in whatever `window.title` you already have. Everything
else in your title is untouched. For the identity on its own:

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

**It follows a rename live.** Change the display name — [`kc env rename`](../reference/cli/kc-env-rename.md),
or **Rename** in [Telegram](../using/telegram.md) — and the title re-renders on its own. There is no
reload to do and nothing to re-apply.

## When you kill an environment

A graceful **Stop** (or Delete) lets the environment deregister its tunnel on the way out, releasing
the slot it holds with the dev-tunnel service. A **Kill** is a zero-grace pod removal, so that step
does not run and the registration is left behind — untidy, harmless, and the price of the escape
hatch. See [Kill](lifecycle.md#kill).
