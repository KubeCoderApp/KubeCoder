# cexec — exec into a sibling container

`cexec` runs a command in a sibling container in the **same** env pod, so the operator and the in-pod
agent can drive a tool sidecar (`cexec esp-idf idf.py build`) against the same `/work` and the same
home (D079). It is a foreground mode of the worker binary, reached either as `kc cexec …` or through
the bare `cexec` symlink ([binary-modes.md](binary-modes.md)).

Three companion topics: the transport it runs over ([exec-socket.md](exec-socket.md)), the
environment it carries across ([cexec-env-mirror.md](cexec-env-mirror.md)), and the per-tool shell,
activation wrapper and preflight ([cexec-tool-activation.md](cexec-tool-activation.md)).

It runs **from a tool or toolchain sidecar as it does from the dev container**: the exec daemon there
leads a spawned command's `PATH` with its own bin directory, so the name resolves, and the sidecar
mounts the activation channel a target is resolved against. Nothing about the target set, the
transport or the messages turns on where the client ran; the one thing that does is the ambient
environment it mirrors, which is the calling container's.

## How it reaches the sibling

`cexec` dials the target container's **exec socket** — never the controller, never the Kubernetes API
server. It reads one file to find it: the controller-projected activation channel, whose per-container
entry carries the socket path along with the run properties.

That path **is** reachability, and the ways it can fail to produce a socket are told apart, because
they put the blame in different places — and, within the environment's half, because they call for
different repairs.

An activation channel `cexec` cannot read says nothing about the name that was typed, so the
environment is at fault and the tool ought to be there. **Which** fault it is, is the part the
operator can act on, so that case is three messages, split on whether the file read at all and — for
one that did not — on whether this env's config still loads.

**Read but unparseable** — malformed, a 0-byte file, or an old array-form value: the environment
wrote a tool list `cexec` cannot read. `env.json` is untouched by that fault, so the restart hint
stands.

```
cexec: this environment wrote a list of its tools that cannot be read, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`
```

**Unreadable while `env.json` still loads** — a partial projection. `kc env restart` resolves its env
id through that same loader, so the hint is live here too.

```
cexec: this environment cannot report which tools it has, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — run `kc env restart`
```

**Neither loading** — `kc env restart` would answer `cannot load env config`, so the message offers
no command and names no replacement surface. It asserts no physical cause either: the loader rejects
unknown fields, so a present, healthy `env.json` carrying a key this worker binary does not know
fails it too. What is left is what the operator can and cannot do from inside the environment, which
stays true under that skew.

```
cexec: this environment cannot report which tools it has, so "esp-idf" cannot be started; the tool should be available and this is a fault in the environment, not a wrong name — and this environment cannot be restarted from inside itself, so the fault has to be repaired from outside it
```

The probe is `env.json` **loading**, through the worker's own config loader — a false is exactly the
state in which `kc env restart` answers `cannot load env config` — and it is an injected seam like
every other external effect here. It separates those two arms and nothing else: a file that read is
diagnosed without consulting it.

None of the three names an internal noun: `container`, `socket`, `pod`, `JSON`, `sidecar` and
`activation` are barred from them, as from the not-available message below, because the mechanism
is nothing the person at the prompt can act on. That is also why the unparseable arm describes the fault in `cexec`'s own
words instead of carrying the decoder's error, which would smuggle one back in. A test asserts the
bar on every message.

A channel that reads and parses but does not carry the name is the other case: this environment does
not have that tool. It names the tools it **does** have, off the same map and the same read, and
carries the restart hint unconditionally, which is what answers the caller who added a tool to
`.kubecoder/config.yaml` and has not applied it yet:

```
cexec: tool "postgres" is not available in this environment; the tools it has are: esp-idf, go; if you just added it to .kubecoder/config.yaml, run `kc env restart` to apply it
```

An entry carrying no socket is that case too — a name `cexec` will not run is a name it offers
nowhere. On an empty map (recovery mode) the middle clause reads *it has no tools at all*. Neither
message explains how to *add* a tool: the likely cause is a typo.

All of them are setup errors (255), raised before anything is dialed, so a wrong name fails as a
usage error rather than as an opaque transport failure. A socket that resolves but will not connect
is an environment fault one step later and says so, as a transport failure (125) rather than a setup
error ([cli-exit-codes.md](cli-exit-codes.md)).

A transport failure prints one of **two** lines, both exit 125, told apart by the socket's own phase:
whether the daemon had answered `started`. A session exists only after that answer, so the seam
marks every error `Wait` returns — a reply of the wrong kind included — as a `*ConnectionLost`
(`waitStarted`, `seams.go`), on the plain and the terminal transport alike, and `mapExit` reads the
marker off the error chain:

- **never reached** — the dial failed, or the daemon closed the connection before `started`. The line
  says the tool should be available, so the environment is at fault, and sends the reader to
  `kc env describe`, which reports a tool container that restarted and why, and to `kc env restart`
  only if that reports nothing about the tool.
- **lost** — the connection broke under a running command, which then reported no exit status. The
  line says the loss was abrupt and abnormal and needs looking into, and sends the reader to
  `kc env describe` alone: an abnormal loss is looked into before anything is restarted.

Neither line names a cause. The exec daemon is the sidecar's own process, so the socket cannot tell an
out-of-memory kill from a crash or a pod deletion, and `cexec` asks nothing outside the pod for one
(D192): the cause is the controller's to report, on the tool-restart warning `kc env describe` shows
([issues-channel.md](../../controller/docs/state/issues-channel.md)).

That verdict waits out a sidecar still coming up. A tool sidecar is a native sidecar with no startup
probe, so a command run at pod start — a walked checkout's setup statement — can reach its socket
before the daemon has bound it, or while the previous container's socket file is still there and
refusing ([exec-socket.md](exec-socket.md#filesystem-reachability-is-the-whole-boundary)). Every dial
`cexec` makes, the preflight probe's and the command's own, therefore retries a missing or refusing
socket every 100 ms for up to 3 s (`dialExecSocket`, `seams.go`), then returns the last dial error;
any other dial error returns at once. The window is shorter than the
[preflight's](cexec-tool-activation.md#the-on-connect-preflight) bound, so a socket that binds inside
it leaves the probe time to run. A sidecar that never serves costs about 6 s before the 125 — the
probe's window, which warns, then the command's own. The `kaniko` client dials once.

`cexec` reads no `.kubecoder/config.yaml`, makes no controller call and no Kubernetes call, so every
one of these is decided from the activation map and this env's own config alone. A **service**
sidecar has no entry in that map, so its name lands in the not-available case like any other name
this environment does not have: `cexec` cannot tell a service from a typo, and does not try. The pod
is never chosen — it is always this pod.

All decision logic — parsing the grammar, building the request, mapping the result — is pure and
fakeable. The socket round-trip, the pty master copy, local raw mode and the SIGWINCH wiring live
behind seams in `seams.go`.

## The grammar

`parse` turns argv into an invocation in two phases, and the phases have different rules.

**Before the container**, a dash-leading token must be a known `cexec` flag. A leading `-h`/`--help`
prints usage to **stdout** and exits 0, the manual footer after it when this pod carries the manual's
address ([cli-tree.md](cli-tree.md#help)). A `--` here is an error — a container name is required
first. A bare `-` is not dash-leading, so `cexec - ls` targets a container literally named `-`.

**The first non-flag token is the container.** From there only `-t`/`-T`/`-s` are recognised as flags;
**any other dash-leading token is a remote-command word, not an error**, so `cexec c idf.py --clean`
works. A `--` consumes itself and ends flag parsing, letting a remote command begin with a dash.
Everything from the first remote-command word on is captured verbatim.

**With no command at all**, the command form defaults the remote argv to the [login
shell](cexec-tool-activation.md#the-login-shell-is-always-bash), so a bare `cexec <container>` opens
a shell the way `ssh host` does. The default is applied after validation, so it can never manufacture
the `-s`-plus-command usage error, and everything downstream sees an ordinary one-word command — the
activation wrapper composes with it, so a tool declaring one runs the wrapper **around** the shell.

`-s` reads the script body from stdin and is mutually exclusive with a remote command and with `-t`;
`-T` plus `-s` is legal. PTY is forced on by `-t` and off by `-T` and by `-s`; otherwise it defaults on
iff **both** stdin and stdout are TTYs — the ssh default. Off a PTY the child gets the caller's own
descriptors, so `-T` allocates no PTY but hides no terminal the caller has: a stdout that is the
caller's terminal is still a tty in the child, and a piped stream arrives byte-exact.

### The remote command is argv-exact (D214)

Each captured argv element is **single-quote-escaped and then joined** into the `-lc` body, so the
remote login shell re-parses the clause back to exactly the argv the caller passed — boundaries,
embedded quotes, newlines and empty-string elements all survive, as with `kubectl exec`. Expansion
of `~`, `$VARS` and globs therefore happens in the **caller's** shell (whose cwd and env are
mirrored anyway); remote shell features take an explicit wrapper — `cexec c sh -c 'cd web && npm
run build'` — which now works because the wrapper's argv survives. The flip side: a bare compound
string (`cexec c 'cd web && npm run build'`) is one argv word and fails loudly with *command not
found*, instead of silently becoming a different valid command.

This retires the original ssh-style flattening (space-join and remote re-parse), whose failure
mode was silent re-interpretation — `sh -c 'exit 7'` collapsed to `sh -c exit 7`, exit 0.

The body carries the command and **nothing else**. The working directory and the mirrored environment
are request fields the daemon applies before the shell starts, so neither is ever rendered into shell
text or onto the tool process's argv. So is a sandboxed session's write scope, which the daemon builds
the command's box from ([exec-socket.md](exec-socket.md#a-request-can-carry-a-write-scope)).

## The cwd mirror

The local working directory is mirrored into the remote command, which is valid only because `/work`,
the home, `/tmp` and `/run/user/<uid>` are identical paths on both sides — the last two are the pod's
shared runtime emptyDirs (D117/A5). A pwd under any of them is sent verbatim as the request's working directory; anything else — a path the calling container alone has,
or a failed `getwd` — falls back to the remote home with a stderr warning. The command degrades; it
never fails.
The containment test is a plain string-prefix check with no symlink resolution and no filesystem
probe.

A working directory that does **not** exist in the target is the daemon's `start` failure, so it
keeps the remote-command-failure class rather than becoming a `cexec` setup error. Because the kernel
reports a failed chdir as an errno on the *executable* (`fork/exec /usr/bin/sh: no such file or
directory`), the daemon's own reason cannot say which of the two was missing — so `cexec`'s message
names the container **and** the working directory it asked for.

## Terminal and signal handling

On a PTY the local terminal is put in raw mode with a restore on every return path, stderr is merged
onto stdout, and SIGWINCH resizes the pty master with a **local** `TIOCSWINSZ` ioctl. Off a PTY the
two streams stay separate. `-s` attaches no stdin in either form — it passes `/dev/null`.

A terminating signal (SIGINT, SIGTERM, SIGHUP) restores the terminal, closes the session — which is
what kills the remote process group — and exits **128+N**, a third exit-code family alongside the
transport and setup codes ([cli-exit-codes.md](cli-exit-codes.md)).

A terminal session ends with **its own command**, not with the last process holding the pty. Once the
command exits, the copy off the pty master gets a bounded 2s drain: everything the command wrote is
already in the pty's buffer, so the copy normally ends microseconds later, when the last slave
descriptor closes — and the bound is what stops a descendant the command left behind from parking
`cexec` for as long as that descendant lives. Such a survivor is not killed. Ignoring the hangup that
follows the session leader's exit is exactly what `nohup` asks for, and `cexec` inherits an ignored
SIGHUP wholesale when it runs under a parent that ignored one (a `nohup`'d CI step, for instance), so
the survivor is legitimate and cexec stops waiting instead. That makes a terminal command's contract
the same as the non-terminal path's, which hands the child the caller's own descriptors and returns
when the command exits.

## Testing boundary

The decision logic is driven through fakes, and no test needs a cluster. Everything below it is real:
`seams_test.go` drives the production socket path against an in-process daemon — including the Exec
seam's own stdin decision, asserted both ways, so inverting it turns the suite red rather than leaving
`cexec tool cat < file` silently reading nothing — and `seams_pty_test.go` allocates a pty, installs
it as this process's stdio and runs the interactive arm through it: the copy pair both ways, raw mode
and its byte-identical restore, a SIGWINCH that really resizes the child's terminal, and the bounded
drain. The same file runs the **assembled command bodies** over that transport against the real
`bash` the test host carries — the argv round-trip, the wrapper-then-heredoc form, the `-s` body
verbatim, and a login profile beating the mirror on a name it assigns — so the quoting and the
interaction between a natively applied environment and a login profile are checked against a real
shell rather than only against expectations.
