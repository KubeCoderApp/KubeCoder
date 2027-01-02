# KubeCoder

KubeCoder gives a project its own development environment inside a Kubernetes cluster.
One environment is one pod: your repositories checked out on a durable shared home, Claude Code
sessions running against them, the services and toolchains the project needs alongside, and — when
you want to look over its shoulder — a VS Code window you attach to from your laptop.

Nothing about an environment is hand-built. You describe it in a file, KubeCoder creates it, and you
drive it from wherever you happen to be.

## The seats you drive it from

**Telegram.** The bot is the remote control. Create an environment, start and stop it, be alerted when
one fails or needs you, manage its Claude sessions, run and delete
[timers](behavior/timers.md), and see what the cluster has room for — from your phone, without a
terminal.

**`kc`, inside the environment.** The in-pod command line is what an agent (and you, in a shell)
uses to get work done: `kc session` to open and drive Claude sessions, `kc project` to run the
project's own setup/build/test/lint commands, `kc env restart` to apply a change to the
environment's configuration, `kc timer` to schedule a prompt for the project, `kc cexec` to reach
into a sidecar container.

**Your editor.** [SSH](behavior/ssh.md) or [the VS Code tunnel](behavior/tunnel.md) attaches your
local editor to the running pod, so the code you are looking at is the code the agent is changing.
SSH also gives you a plain shell and a file transfer; the tunnel reaches an environment from
anywhere. Which of the two you get is your KubeCoder's own decision: one installed with KubeCoder's
chart always has SSH, and the tunnel is a switch that whoever deployed it turns on.

**[The desktop VS Code extension.](using/vscode-desktop.md)** A KubeCoder panel in your own VS Code,
holding the whole fleet with the same verbs the bot offers — including in a window attached to no
environment at all. You install it yourself, once, from your KubeCoder rather than a marketplace.

## The two files you write

An environment is configured from files in the repository, not from a control panel:

- **`.kubecoder/config.yaml`** describes the *environment* — which repositories to check out, which
  catalog services and toolchains to run alongside them, which ports to expose, what the agent is
  allowed to do, and what it should be told about the place it is running in.
- **`.kubecoder/project.yaml`** describes the *project* — the curated entry points for setting up,
  building, testing and linting each component, so that `kc project build` means something specific
  and repeatable rather than "whatever the agent guessed".

## What this manual covers

The navigation on the left is the complete list of what exists today. It is organised as:

- **Reference** — one page per file you author (`.kubecoder/config.yaml`, `.kubecoder/project.yaml`,
  and the deployment's own `controller.yaml`) and one for the `kc` command line: every key, every
  command, what it does and what it defaults to.
- **Behavior** — how an environment behaves once it is running: how a configuration edit is applied,
  the difference between resetting and deleting,
  [what survives a restart and what does not](behavior/persistence.md),
  [what happens when your `config.yaml` is refused](behavior/recovery-mode.md), how sessions live and
  die, [what a timer does to your environments](behavior/timers.md), how the tunnel comes and goes,
  [how you reach an environment over SSH](behavior/ssh.md),
  [what a port with HTTPS takes](behavior/https.md),
  [what a node reboot does to your environments](behavior/node-reboot.md), and
  [how a command reaches a tool container](behavior/cexec.md).
- **Using KubeCoder** — driving environments from Telegram or from
  [a panel in your own VS Code](using/vscode-desktop.md), reaching their files from your desktop,
  completing `kc` in a pod shell, automation,
  [setting up an OAuth sign-in for the MCP adapter](using/mcp-oauth.md), and
  [what a second instance of KubeCoder is for](using/instances.md), where your deployment has one.

Installing KubeCoder isn't in here. Its Helm chart and the steps for a clean machine are in the public
repository [KubeCoderApp/HelmCharts](https://github.com/KubeCoderApp/HelmCharts).

## For agents

The whole manual is also published as machine-readable markdown: an index at `llms.txt`, and every
page inlined into a single file at `llms-full.txt` — both at the root of this site, next to the
page you are reading.
