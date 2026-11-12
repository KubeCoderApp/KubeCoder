# Running a command in a tool container

`kc cexec <container> <command…>` runs a command in one of the environment's **tool sidecars** — a
container in the same pod as the dev container, sharing the same `/work` and the same home directory.
It is installed as a bare `cexec` too, so `cexec <container> go build ./...` and
`kc cexec <container> go build ./...` are the same command.

The flags it takes are on [its reference page](../reference/cli/kc-cexec.md). This page is the rest:
which containers it reaches, where you can run it from, how your command crosses, what directory and
environment it lands in, what a terminal changes, and what comes back.

## Which containers you can reach

Exactly the [`tools:`](../reference/config-yaml.md#tools) entries of the repository's
`.kubecoder/config.yaml` — catalog `use:` selectors and inline tools alike. KubeCoder gives each of
those containers the small agent `kc cexec` talks to, and nothing else in the pod has one:

- a [`services:`](../reference/config-yaml.md#services) sidecar — a database, a queue — runs its own
  program and is **not** a `kc cexec` target;
- neither is the [image builder](../reference/config-yaml.md#imagebuilder); `kaniko` in the dev
  container is how you reach that;
- and there is no other pod to reach. `kc cexec` never leaves this environment's pod, and no flag
  points it elsewhere.

The names it accepts are the ones the **running** pod carries, not the ones the file names today:
`kc cexec` reads no `.kubecoder/config.yaml` and calls nothing outside the pod. A tool you have just
added to the file is reachable once [`kc env restart`](../reference/cli/kc-env-restart.md) has built
the pod that has it. [Tab completion](../using/shell-completion.md) offers the names that are there.

Naming anything else fails with **255**, before your command goes anywhere, and the message you get
says where the fault is.

**The environment answered, and does not have that name:**

```
cexec: tool "postgres" is not available in this environment; the tools it has are: esp-idf, go; if you just added it to .kubecoder/config.yaml, run `kc env restart` to apply it
```

The list is the whole of what this pod carries, so a typo is usually answered inside the message. A
`services:` name lands here as well — `kc cexec` cannot tell a service from a misspelling, and does
not try. In [recovery mode](recovery-mode.md) no tool exists at all, and the middle clause reads *it
has no tools at all*.

**The environment could not say what it has.** Nothing is wrong with the name here — what tells `kc
cexec` which tools this pod has is broken. Which of three messages comes back says how, and that is
what decides how it is repaired.

**A tool list that is there but garbled:**

```
cexec: this environment wrote a list of its tools that cannot be read, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`
```

**No readable tool list at all, with the environment's own configuration still intact:**

```
cexec: this environment cannot report which tools it has, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`
```

Neither is a fault in your `.kubecoder/config.yaml`, and
[`kc env restart`](../reference/cli/kc-env-restart.md) clears both: the new pod is written a fresh
tool list along with everything else it is composed from.

**Neither the tool list nor the environment's own configuration can be read.** That message offers no
command, because `kc env restart` reads that configuration to know which environment it is — asked
from inside this pod it answers `cannot load env config` and stops there:

```
cexec: this environment cannot report which tools it has, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — and this environment cannot be restarted from inside itself, so the fault has to be repaired from outside it
```

Restart it from outside instead — **Restart** on the environment's Telegram card, or any other
[route that rebuilds the pod](restart.md).

A tool container that is still starting — a new pod's first moments — gets a few seconds to start
answering, so a command sent then waits for it rather than failing. A name that resolves to a
container that still will not answer fails one step further on instead: after about six seconds,
exit **125**, with a line naming the tool, saying the environment is at fault, and sending you to
[`kc env describe`](../reference/cli/kc-env-describe.md) first and to a restart only if that says
nothing about the tool:

```
cexec: could not reach the <tool> tool (<the connection's error>); the tool should be available, so this is a fault in the environment — run `kc env describe`, which reports a tool container that restarted and why, and `kc env restart` if it reports nothing about this tool
```

Two lines come out on that path, because [the check `kc cexec` makes first](#the-checks-it-makes-first)
could not reach the container either; the second one is the failure.

**A connection lost while your command runs** is the other exit **125**. The tool answered and
started your command, then the connection broke before the command reported how it ended — the
tool container stopping under it, for instance:

```
cexec: the connection to the <tool> tool container was lost while the command was running (<the connection's error>); the loss was abrupt and the command reported no exit status, which is abnormal and needs looking into — run `kc env describe`, which reports a tool container that restarted and why
```

`kc cexec` cannot see why the connection broke, so it names no cause and offers no restart.
`kc env describe` shows the [*a tool container restarted*](lifecycle.md#errors-and-warnings) warning
when the container went down: why it stopped and, for an out-of-memory kill, the memory limit and
the key that raises it.

## Where you can run it

From the dev container, and from **inside a tool container**: a command `kc cexec` starts in a tool
container finds `cexec` on its own `PATH` and reaches the same containers, by the same rules, as one
typed in the dev container. That is what lets one tool drive another —
`kc cexec go sh -c 'cexec python ./generate.py'` runs the second hop in the `python` container.

- **The environment it carries across is the calling container's.**
  [What crosses](#the-environment-it-runs-in) is the ambient environment of the container the command
  was typed in, and a tool container does not hold what the dev container does — no `GH_TOKEN`, none
  of your [`secrets:`](../reference/config-yaml.md#secrets) or the ones your deployment gives every
  environment, none of your top-level [`env:`](../reference/config-yaml.md#env). A command that authenticates off one of those works from
  the dev container and fails, unauthenticated, from a tool container.
- **`cexec` is on the command's `PATH`, not the container's.** It resolves in what `kc cexec` starts
  in a tool container; a shell you get into that container by some other route does not find it under
  that name.

## Your command crosses exactly as you typed it

Everything after the container name reaches the tool **verbatim**, argument by argument, the way
`kubectl exec` does: quoting, spaces inside an argument, embedded newlines and empty arguments all
survive.

- **`~`, `$VARS` and globs are expanded by your own shell**, before `kc cexec` runs. The directory and
  the environment are mirrored anyway, so that is normally the value you meant.
- **Remote shell features take an explicit `sh -c '…'`** — `kc cexec <container> sh -c 'cd web && npm
  run build'`. The `sh -c` and its single argument arrive intact, so the tool's own shell runs the
  compound command.
- **A bare compound string is one argument.** `kc cexec <container> 'cd web && npm run build'` asks
  the tool for a command literally named `cd web && npm run build`, and fails with *command not
  found* rather than quietly running something else. Add the `sh -c`.

A dash-leading word is already part of the remote command, so `kc cexec <container> idf.py --clean`
needs nothing special. `--` is for the three words that are `kc cexec`'s own flags:
`kc cexec <container> -- -s` runs a command named `-s` in the tool.

**A container with no command opens a shell in it.** `kc cexec <container>` runs `bash` in the tool
the way `ssh host` opens a shell: with a terminal it is an interactive shell, and with stdin coming
from somewhere else it runs what it reads — `echo ls | kc cexec <container>` lists the directory you
are in. Both your streams have to be terminals for the interactive form, as [the table
below](#when-you-get-a-terminal) says: `kc cexec <container> | less` takes the no-terminal path,
where no prompt comes back and the shell reads your keyboard line by line.

### A whole script instead of a command

`-s` reads the script body from stdin and runs that:

```sh
kc cexec <container> -s <<'EOF'
cd /work/MyRepo
go build ./...
EOF
```

The body passes through unchanged. `-s` and a command are mutually exclusive, and the script gets **no
stdin of its own** — it is handed `/dev/null`, stdin being where the script came from.

## Which directory it runs in

`kc cexec` runs the command in **the directory you are standing in**, which works because `/work`,
the home directory, `/tmp` and `/run/user/<uid>` are the same paths in every container of the pod —
the last two are scratch space the dev container and every tool share.

A directory under none of those — `/etc`, anything that exists only in the dev container — falls back to the home directory, with a warning on stderr naming both:

```
cexec: cwd /etc not present in container go; running from /home/ubuntu
```

The command still runs; nothing fails over the directory. The test is on the path text alone, with no
symlink resolved, so a directory you reached *through* a symlink from outside `/work` falls back the
same way.

A directory that exists here but **not in the tool** is the tool failing to start the command: exit
**1**, with a message naming both the container and the directory it asked for.

## The environment it runs in

Every command runs under **`bash -lc`** in the target container — a login shell, always `bash`, with
no per-tool override. A [toolchain image therefore has to carry
`bash`](../reference/controller-yaml.md#toolchains); one that does not fails to start the command,
exit **1**.

On top of the target container's own environment, `kc cexec` layers **the environment of the
container you ran it in**, normally the dev container's: every
ambient variable except the `KUBECODER_*` platform block — [the tool carries its
own](../reference/config-yaml.md#the-variables-every-tool-sidecar-carries) — and a curated set of
names that never cross. Those names, and the `_PORT` trap among them, are [on `config.yaml`'s
page](../reference/config-yaml.md#the-cexec-name-caveat-some-names-never-reach-a-tool). `HOME` always
crosses. That linked table is the whole of the block a tool carries: a `KUBECODER_*` name outside it —
`KUBECODER_SESSION_NAME`, `KUBECODER_ENVIRONMENT_NAME` — crosses neither way, so a command run in a
tool reads it as unset.

**Your secrets cross with it.** Run from the dev container, which is where they live, `kc cexec`
carries `GH_TOKEN`, your [`secrets:`](../reference/config-yaml.md#secrets), the secrets your
deployment gives every environment and your [`env:`](../reference/config-yaml.md#env) into the tool: a tool sidecar is part of the same
pod and is trusted with what the dev container holds. Values are applied to the remote process
directly and never written into its command line, so nothing mirrored shows up in the tool's process
list.

**The tool image's login profile wins over what crossed.** The remote shell is a login shell, so the
image's own profile is sourced *over* the mirrored environment: a profile that assigns a name you also
mirrored overrides your value, and the `PATH` that profile leaves behind is what resolves your command
— so the toolchain's own installation is what runs.

## From a sandboxed session

Run from inside a [sandboxed headless session](../using/automation.md#boxing-what-a-session-can-write),
`kc cexec` takes the session's write scope with it: the command runs in the tool container with
everything read-only except the same folders — the ones that container has; a folder it does not
have is left out. A write outside them fails there with `Read-only file system`, as it would in the
session, and a `kc cexec` that command issues in turn is boxed in its own target the same way.

A tool container that cannot build the box refuses the command before it runs: exit **255**, with
`cexec: the exec daemon in <tool> refused the request: sandbox: …` naming the step that failed. A
tool image that runs as root is one such case — the box runs your command as the user the tool
container runs as, and never as root.

## What runs before your command

A toolchain can declare an [`activationWrapper`](../reference/controller-yaml.md#toolchains) — an argv
prefix KubeCoder puts in front of every command `kc cexec` runs in that container, typically an
entrypoint that activates the toolchain and then runs what it was handed. A `-s` script is wrapped the
same way, so a piped build activates as a plain command does. A tool declaring none runs your command
unchanged.

The wrapper has to be an **executable** entrypoint that ends up running its arguments (`exec "$@"`). A
sourced fragment such as `[".", "/opt/esp/export.sh"]` is not one: it sources the file with your
command sitting in the positional parameters and never runs it, and nothing reports that.

### The checks it makes first

`kc cexec` makes one cheap probe in the tool before running your command, bounded by **5 seconds**.
Two things it **warns** about, leaving your command and its exit code alone:

- **your uid has no passwd entry** in the image — the `I have no name!` shell — with the suggestion to
  use an Ubuntu-based image or add a uid-1000 user;
- **`HOME` is unset or not writable** there, checked with a touch and a remove that cleans up after
  itself.

Both are muted for a toolchain whose catalog entry sets
[`skipParityChecks`](../reference/controller-yaml.md#toolchains), for an image whose passwd database
nobody here controls.

One thing **stops** the command: a declared activation wrapper whose first element cannot be found in
the tool, or is not executable there. That is exit **255**, naming the wrapper and the container, and
`skipParityChecks` never mutes it.

If the probe itself fails or runs out of time, you get a warning and your command runs anyway. Where a
wrapper was declared, that warning says the wrapper was **not verified** — so a *command not found*
after it is the command's, not a wrapper the probe cleared.

## When you get a terminal

| What you pass | PTY |
| --- | --- |
| `-t` | forced on |
| `-T` | forced off |
| `-s` | never — a script reads no terminal |
| neither | on exactly when **both** stdin and stdout of `kc cexec` are terminals |

The last rule is ssh's: `kc cexec <container> bash` typed at your own terminal gets one, the same
command in a script or on either side of a pipe does not. `-t` and `-s` are mutually exclusive; `-T`
with `-s` is fine.

**Forcing `-t` where you have no terminal is accepted and rarely what you want.** The tool gets a
terminal sized 0×0, so anything that reads the window size sees nothing, and the output comes back
with carriage returns in it the way a terminal writes them. In a script or a pipeline, leave `-t` off.

**On a terminal** your local terminal goes into raw mode — restored on every way out but
[Ctrl-\\](#when-the-command-ends) — stderr is merged into stdout as it is on any terminal, and
resizing your window resizes the tool's. A terminal that will not go raw is reported on stderr and the command runs regardless, with
keystroke handling left to your own terminal.

**Off a terminal** the two streams stay separate, so
`kc cexec <container> go build ./... 2>build.err` splits them, and the command reads **your** stdin:
`kc cexec <container> python - < script.py` feeds it the file.

**Without a PTY the command gets your own streams**, not copies of them: your stdin, stdout and
stderr are handed to it as they are. A pipe or a file stays that pipe or file and its bytes arrive
unchanged, line endings included, so `printf '%s' "$value" | kc cexec <container> <command>` hands
the command exactly what you piped. A stream that is your terminal stays your terminal: with `-T`,
or with only stdin piped, a stdout on your terminal is still a tty to the command. Only a PTY — `-t`, or both
streams on a terminal — puts a terminal between you and the command, and its carriage returns with it.

## When the command ends

*On a terminal* below means the **session** got one, which [the table above](#when-you-get-a-terminal)
decides — not where you are sitting. A `-T` invocation, or either side of a pipe, is off a terminal
even when you type it at your own.

**A terminal command ends with your command, not with whatever else is holding the terminal.** Once
your command exits, `kc cexec` gives the output still in flight at most **2 seconds** to arrive and
then returns. A process your command left running in the background goes with it: your command is what
holds the tool's terminal, so the hangup when it exits kills the background process too. One that
ignores the hangup survives, and even then it cannot hold `kc cexec` open beyond that bound.

**Off a terminal there is no such bound**, because the command is handed your own stdout and stderr: a
background process it leaves behind holds those open for as long as it lives, so
`kc cexec <container> sh -c 'mydaemon &' | cat` sits there until the daemon exits even though
`kc cexec` is gone. Redirect what you background — `>/dev/null 2>&1` inside the remote command — or
do not background it there.

**Ctrl-C on a terminal reaches the tool.** Your own terminal is raw, so `^C` crosses as a keystroke and
the tool's terminal raises the interrupt there, in your remote command: a `trap … INT` inside it runs,
and what comes back is the command's own exit code — **130** where it dies of the interrupt instead.

**A terminating signal that reaches `kc cexec` itself** — `SIGINT`, `SIGTERM`, `SIGHUP`, which is where
Ctrl-C lands when the session has no terminal, a `-T` invocation or a pipe included even though you
typed it at your own — restores your terminal, closes the session, and exits
**128+N**. That signal does not travel to the tool: closing the session is what ends the command, and
the tool kills its process group outright, so a `trap` inside your remote command does not run. It holds
off a terminal too — a signal that kills `kc cexec` takes the remote command with it, ungracefully.

**Ctrl-\\ (`SIGQUIT`) is not one of the three.** It kills `kc cexec` with your terminal still in raw
mode, and `reset` is what gets your shell back. Use Ctrl-C.

## Exit codes

| Exit code | What happened |
| --- | --- |
| the command's own | your command ran and exited; a signal-killed remote command reports **128+N**, as a shell reports one |
| **1** | the tool could not *start* the command — a working directory that does not exist there, an image with no `bash`. A remote failure, not a `kc cexec` one |
| **125** | the connection to the tool failed — the tool could not be reached, or the connection was lost while your command ran — with a line on stderr saying which ([above](#which-containers-you-can-reach)) |
| **255** | a `kc cexec` problem: a tool this environment does not have, an environment that cannot report its tools, a declared activation wrapper that cannot be run, a request the tool refuses — a [sandboxed session's](#from-a-sandboxed-session) command it cannot box among them — a bad invocation |
| **128+N** | a terminating signal reached `kc cexec` itself |

`kc cexec -h` prints usage on stdout and exits **0**. After a container name `-h` belongs to the
remote command, so `kc cexec <container> -h` asks the tool to run `-h`.
