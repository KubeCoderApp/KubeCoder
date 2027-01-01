# The exec socket (D192)

`cexec` reaches a sibling container over a **unix domain socket served by an exec daemon running in
that container** — not the Kubernetes `pods/exec` subresource. `internal/execsock` holds both halves:
the daemon (`cexecd`, [binary-modes.md](binary-modes.md)) and the client `cexec` dials with. The
worker module imports no `k8s.io/*` package at all.

The daemon **is** the sidecar's container command, so serving the socket is what holds the container
open — there is no keep-alive process, and a command it starts is an ordinary child of the
container's own foreground process. It originates nothing: no controller call, no API-server call, no
outbound dial of any kind. It only answers its socket.

Reachability is therefore exactly "**has a daemon**". Tool and toolchain sidecars get one; service
sidecars, samba and the dev container do not, and `cexec` refuses them by name before it dials
anything. The controller composes the daemon argv and the socket path together and publishes the path
on the per-tool activation channel ([cexec-tool-activation.md](cexec-tool-activation.md)); the client
treats it as opaque. Where the two path families live is the composition side
([mounts.md](../../controller/docs/kubernetes/mounts.md)).

The image-builder sidecar runs the **same server in a second mode** — `kanikod`, whose every request
is a build rather than a command of the client's choosing, dialed by the `kaniko` client rather than
by `cexec` ([image-builder-daemon.md](image-builder-daemon.md)). Everything below holds for both
modes except where
it says otherwise.

## One connection is one command

The client connects, sends a single request — the argv, the working directory, the environment
variables to apply, whether the command wants a terminal, and, from a sandboxed session, its write
scope — and the connection then belongs to
that command until it ends. There is no session, no reattach and no multiplexing; a **client
disconnect kills the command's process group**, which is why the daemon gives each child a group of
its own (`Setsid` for a terminal command, which also makes it the session leader that can claim the
pty; `Setpgid` otherwise). A daemon that outlives one client goes back to accepting.

Client and daemon are the same binary from the same mounted image (D121), so a pod can never hold two
versions of the protocol: a message the receiver does not understand is a loud failure, never a
compatibility branch.

## Stdio never traverses the socket

Descriptors ride the request as `SCM_RIGHTS`, and which side passes which is decided by the terminal
flag:

- **Without a terminal** the client passes exactly three descriptors — its **own** stdin, stdout and
  stderr — and the daemon hands them to the child unchanged. The kernel moves the bytes, stdout and
  stderr stay separate streams, and nothing relays. A caller with no stdin to give (the `-s` script
  form, whose stdin is already consumed into the body) passes `/dev/null`.
- **With a terminal** the client passes none. The daemon opens the pty pair itself, gives the child
  the slave on all three streams (so stderr is merged onto the terminal) and passes the **master**
  back on the started reply. A resize is then a local `TIOCSWINSZ` ioctl on that master — there is no
  resize channel on the socket.

The socket carries only the request, the started reply and the final status. Two disposal rules keep
descriptor handling honest: the daemon closes its own copy of everything it hands on — a retained pty
master would keep the pty open past the child's exit and the client's read would never end — and a
message the receiver rejects has its descriptors closed on every error path. The `kanikod` mode keeps
one copy longer, a build's stderr, which it closes before it sends the final status
([image-builder-daemon.md](image-builder-daemon.md#ending-what-a-build-left-running-d313)).

Descriptors arrive **close-on-exec from the kernel** (`MSG_CMSG_CLOEXEC` on a raw-conn `recvmsg`).
`net.UnixConn.ReadMsgUnix` cannot pass that flag, and setting it after the fact races a concurrent
command's fork — the daemon is the one place in the product where two unrelated commands fork out of
one address space, so the window is real, and a descriptor leaking into another command's child is
what silently breaks end-of-input propagation.

### The frame

One JSON message is a **4-byte big-endian length header plus the payload**, capped at 1 MiB (a
corrupt header must not become an enormous allocation). The header is also what makes the rights
legal: a descriptor can only ride with a message carrying at least one byte of ordinary data. The
receive buffer is sized for three descriptors, the most any message in this protocol carries; a
sender that attaches more truncates the control message, and the receiver closes the ones the kernel
installed and rejects the message.

The daemon's replies are `started` (the pty master rides with it when one was requested), `exited`
(an exit code, or the signal that killed the command) and `failed`.

The wait for `started` is the one thing a client may bound: `Command.StartDeadline` sets a read
deadline that is **cleared the moment the command is running**, so no command is ever bounded by it
and expiry closes the connection, which the daemon reads as the client going away. `cexec` leaves it
at the zero value and waits forever; the builder's client sets it, because in front of a serialized
daemon that wait is a queue wait. The error it surfaces wraps `os.ErrDeadlineExceeded`, so a caller
can tell a queue wait apart from a transport failure.

### `failed` carries a reason, and the two classes map apart

- **`setup`** — the daemon refusing the request itself: a malformed request, the wrong descriptor
  count, a pty it could not allocate, a write scope that is invalid or whose box it could not build
  ([below](#a-request-can-carry-a-write-scope)). `cexec`'s own setup class (255).
- **`start`** — the command failing to start: a working directory that does not exist in the target,
  an unresolvable executable. This keeps the **remote-command-failure** class (1) rather than
  becoming a setup error, because that is the class it had when the working directory travelled as a
  `cd '<t>' && …` clause inside the remote shell.

Anything else that goes wrong on the connection is a transport failure (125). The mapping is
[cli-exit-codes.md](cli-exit-codes.md).

## The request's environment layers over the container's

The daemon starts from **its own container environment, with its own bin directory on the front of
`PATH`**, and applies the request's `K=V` pairs on top: a name the container already sets is
replaced in place, a new one is appended, everything else carries through. It never replaces the
environment.

That is the rule the whole transport rests on. `cexec` sends a deliberate subset and cannot know what
the container holds — `PATH` is denylisted from the mirror precisely so the tool image's own
login-shell `PATH` wins ([cexec-env-mirror.md](cexec-env-mirror.md)), the kubelet-set `KUBECODER_*`
block reaches tool sidecars natively, and image- or catalog-declared variables arrive the same way. A
daemon that handed the child only the request's variables would strand `cexec frontend npm run build`
with no way to resolve `npm` at all, and strip every tool sidecar's self-action token. The executable
itself is resolved against the **daemon's** `PATH`, for the same reason.

### The bin-directory lead

The directory is derived once at bind time from `os.Executable`, so it is whichever directory the
running daemon was launched from — `/opt/kubecoder/bin` in an env pod. A derivation failure is a
startup error rather than a per-command one. The directory is **added** to `PATH`, not substituted
for it, so the image's own entries all still resolve and the toolchain the sidecar exists for is
untouched; a login shell that prepends in its own profile still lands ahead of it. A container
environment carrying no `PATH` at all yields `PATH=<bin dir>`.

That lead is what makes `cexec` resolve **by name inside a tool sidecar** — the worker binary answers
to that name through argv[0] ([binary-modes.md](binary-modes.md), D125) — so a command the daemon
starts there can drive another sidecar exactly as one in the dev container does. It reaches the
daemon's children alone: a shell obtained some other way, a `kubectl exec` into the sidecar included,
keeps the image's own `PATH` and resolves nothing new. The **builder** mode is out — its request is
a build of the daemon's own composition rather than a caller's command, so a build runs on the
container's own `PATH` ([image-builder-daemon.md](image-builder-daemon.md)).

Nothing in the request is rendered into shell text, which is the point: no mirrored value reaches the
tool process's argv or its world-readable `/proc/<pid>/cmdline`. It is still in that process's own
`environ` for its lifetime — the accepted residual
([pod-internal-trust.md](../../docs/platform/pod-internal-trust.md)).

## A request can carry a write scope

A `cexec` run inside a sandboxed session's box — by the session's `claude`, or by a command a boxed
`cexec` started — finds the box's scope in its own `KUBECODER_SANDBOX_SCOPE` and sends it as the
request's **`sandbox`** field (`Request.Sandbox`, the scope's JSON, absent outside a box). The env
mirror drops the whole `KUBECODER_` prefix ([cexec-env-mirror.md](cexec-env-mirror.md)), so the
scope crosses as a field of its own. A value that does not parse is `cexec`'s setup error, never
taken for no scope, and the plain and the terminal transport both send the field.

The `cexecd` daemon runs a scoped request's command inside the write-scope box
([sandbox.md](sandbox.md)):

- **It validates the scope first**, so a relative root is a `setup` refusal rather than a root
  dropped below.
- **It leaves out every root its own container has nothing at**, by `Lstat`: the scope was resolved
  in the dev container, and a tool sidecar mounts only part of what that container sees. A root with
  anything at its path stays, for the box to refuse when it is not that directory.
- **It checks the working directory before building the box**, so a missing one is the `start`
  failure it is unboxed rather than a failure of the box's own step.
- **A box it cannot build is a `setup` failure**, and the command never ran: `cexec` exits 255 with
  `cexec: the exec daemon in <tool> refused the request: sandbox: <step>: <cause>`. A sidecar running
  as root refuses every scoped request so, since the box runs its command as its caller's uid.
- **The boxed command's environment carries the request's scope** as `KUBECODER_SANDBOX_SCOPE`, over
  the request's own layer, so a `cexec` it issues boxes its own target in turn.

The `kanikod` mode ignores the field — its request is a build of the daemon's own composition, in a
sidecar that sees no workspace — and so does `cexec`'s on-connect preflight probe, which never sends
it ([cexec-tool-activation.md](cexec-tool-activation.md)). The socket does not demand the field: a
request written to it without one runs unboxed, which is one of the box's known ways out
([pod-internal-trust.md](../../docs/platform/pod-internal-trust.md#a-sandboxed-headless-sessions-box)).

## Filesystem reachability is the whole boundary

The daemon binds **unlink-then-bind** (a container restart leaves the previous socket file behind in
a volume that outlives it, so the path has to be claimed rather than failed on) and then chmods the
socket `0666`. Connecting to a unix socket needs write permission on it, and the image builder's
daemon runs as **root** while its client runs as the env uid, so the mode is set explicitly. A umask
would be wrong: every child the daemon later spawns would inherit it and create its build output with
it.

World-writable is the honest expression of the policy — the socket exists only where its volume is
mounted, and **there is no peer-credential check, token or uid gate on it**. Mounting the volume into
a container is the grant. What that grant *is* differs by mode: on a `cexecd` socket it is "run any
command in this container", and on the builder's it is "run a build", because the daemon replaces the
request's argv with the kaniko executor's whatever the client sent
([image-builder-daemon.md](image-builder-daemon.md)). The mode is set after the bind, which leaves a
window in which the socket
exists unconnectable; that window is at daemon startup, before anything can reach the container
through it.

## What the daemon logs, and what it does not

The daemon takes the live slog channel — it is a daemon (D155) — and leaves one line per lifecycle
step: serving, started (the executable, the working directory, the terminal flag, whether the
command runs in a write-scope box, and the pid),
finished (the pid and the status), and the disconnect kill. **The argv is deliberately not logged**:
it carries the caller's command body, which for the `-s` form is an arbitrary script.

It reaps its own children and nothing else. The env pod shares one PID namespace (D117), so this
process is never pid 1 and an orphan is the infrastructure container's to collect. The `kanikod` mode
is the exception: it adopts, reaps and ends what its builds orphan
([image-builder-daemon.md](image-builder-daemon.md#ending-what-a-build-left-running-d313)).

## Testing

The transport is exercised against a **real in-process daemon** over a real socket, not a fake
(`daemon_test.go`, `protocol_test.go`, and `seams_test.go` driving the production `runOverSocket`) —
descriptor passing, pty allocation, exit-status fidelity and kill-on-disconnect all reach that way
with no cluster, per the module's real-implementation policy ([testing.md](testing.md)). The
interactive arm is covered the same way: the client-side test allocates its own pty and makes it the
test process's stdio, so no coverage waits on a controlling terminal the CI agent does not have. What
is left for a live check there is a human at a real terminal, not an untested code path.
