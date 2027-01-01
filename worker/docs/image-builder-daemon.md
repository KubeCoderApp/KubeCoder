# `kanikod`: the image builder's daemon

The builder sidecar's container command, and the second mode of the exec transport `cexecd` serves
([exec-socket.md](exec-socket.md)): a serialize gate plus a request transform, in which every request
is a build rather than a command of the client's choosing. Its one client is
[`kaniko`](image-builder-client.md); what the capability is for and how it is switched on is
[image-builder.md](../../docs/platform/image-builder.md).

## It owns executor argv

**A request is not a command — it is the executor's arguments.** The daemon builds the argv itself:

```
/kaniko/executor  <chart-supplied executor flags>  <the client's arguments>  --context=tar://stdin  --dockerfile=/kaniko/buildcontext/<rel>
```

The chart flags arrive as trailing argv on the daemon's own command line, so no flag name lives in Go
and changing one is a chart change. The daemon's own two flags go **last** because kaniko parses with
pflag, where the last occurrence of a flag wins: a client argv that names `--context` or
`--dockerfile` is overridden without the daemon having to strip flags out of an argv it otherwise
passes through byte-identical. `--dockerfile` is rewritten **even when the client sent none** —
kaniko's default is the bare `Dockerfile` resolved against the process working directory, and kaniko
itself writes a `Dockerfile` into `/kaniko` on every build, so the omitted case is precisely the one
that would otherwise resolve against whatever is lying around.

That every request runs `/kaniko/executor` and nothing else is the security half: the daemon's socket
is mode `0666` like every exec socket, and this mode turns it from an arbitrary root shell in a
container into "run a build".

Builds are serialized behind a FIFO gate held for the whole build. The daemon imposes **no build
timeout at all** — a client that goes away has its build killed by the transport's existing
disconnect path, and the client's own lifetime is the only bound a build has. Do not add a
server-side timer.

## Ending what a build left running (D313)

A process a build starts can outlive it: a service a `RUN` step put in the background, one that made
itself a daemon, or the running step of a build whose client went away. It would run on as root in the
builder and keep its port, which is the whole pod's, until the environment restarts. So once the
executor has exited, **however the build ended**, the daemon kills every process the build left, and
only then answers the client and frees the build slot. Killing the executor's process group is not
enough: kaniko gives each step a group of its own, and a daemon leaves even that.

**Ancestry says whose a process is.** Every container of the pod is in one PID namespace (D117), so
`kanikod`, which is root, sees every process of the environment, and a pid says nothing about its
container. The daemon is therefore a **child subreaper**: a process that loses its parent becomes
`kanikod`'s own child instead of pid 1's, however it detached. Everything a build started is then below
`kanikod`, and nothing another container runs ever is. The daemon kills its children round by round,
each round adopting what the killed ones had below them, until it has no child left. A child's pid
cannot be reused before the daemon reaps it, so no signal can land on another process.

Two things follow from adopting:

- **The daemon reaps orphans while the build runs**, on `SIGCHLD`. A step that stops its own service
  and waits for the pid to disappear would otherwise wait on a zombie. The executor is the one child
  left alone, because `os/exec` waits for it.
- **A process that survives its `SIGKILL`** is stuck in the kernel. After 5 seconds the daemon gives up
  on it, says so, and goes on, so that it does not hold the build slot.

**The build's output says so.** One line goes to the client's stderr, where everything that is not the
executor's goes ([image-builder-client.md](image-builder-client.md)); a build that left nothing gets
none:

```
kanikod: ended 17 processes this build left running: nginx
```

It names programs and never their arguments. The daemon keeps its copy of the client's stderr for this
line and closes it before it sends the build's status, so the line arrives while the client still
listens. It is written for a client that went away too, since its stderr can still have a reader, such
as the log it was redirected to. The write goes straight to that descriptor and can block on a full
pipe: the client's lifetime bounds it, plus one second once the client is gone.

## Clearing the files the last build left

Every build runs in the same container as the one before it, and kaniko clears neither kind of
leftover that produces. What lands under `/kaniko` survives `--cleanup`, because that directory is
kaniko's blanket self-exclusion; what lands *outside* it survives a build that failed part-way,
because kaniko reclaims the root on its success path only. So the daemon does both itself, inside the
build slot, before every exec: **reset the root, then sweep `/kaniko`** — that order, because the
reset stages its own files under `/kaniko` and the sweep is what takes them out again.

### The root reset (D210)

The daemon runs a throwaway `FROM scratch` build through kaniko's own `--cleanup`, which reclaims the
container root. That is the residue nothing else reaches: a build that fails after extracting some of
its layers leaves them lying in `/`, and the next build meets them — which is how a `kube-coder-dev`
build came to fail on `ln: /usr/local/bin/code: Already exists`.

It runs before **every** build, whatever the build ahead of it did, so there is no last-outcome state
to get wrong and one code path to reason about. Each one opens with `reclaiming the container root
before this build` in the daemon's log, which is where to look to see that a build was preceded by
one.

The reset carries **its own flags**, not the chart-supplied executor flags: `--cleanup` rides that
list today, but an empty list is legal there, and this guarantee must not rest on chart
configuration. `FROM scratch` is the smallest build kaniko accepts — a zero-byte Dockerfile is
refused with `no build stages` — and it reaches no registry: no base image to pull, no step to run,
nothing pushed. It is also the one build this daemon runs from a `dir://` context rather than from
stdin, because the stdin it holds belongs to the build that follows. What the reset has to say goes
to the daemon's log, never to the client's streams, which carry the build the client asked for and the
one line about [what it left running](#ending-what-a-build-left-running-d313).

A reset that itself fails is a **warning, not a refusal** — `resetting the container root failed;
running the build anyway`, and the build runs. What a failed reset left behind is not knowable from
there (an executor that exits non-zero says nothing about how far `--cleanup` got), and a root with
residue in it is a root most builds still build on: the failure is the daemon's to report, not the
build's to pay.

The reset is bounded the way the build is: by its client, with no server-side timer. The disconnect
watcher starts as soon as a request holds the build slot, before its reset, so a client whose
`--timeout` gives up on a reset that never returns kills the reset's whole process group, builds
nothing, and hands the slot to the next build.

Pointing `--cleanup` at the root of a running daemon is safe because of three facts that hold
together, and it stops being safe if any one of them changes:

- kaniko deletes no mount point — it ignore-lists every path it reads out of `/proc/self/mountinfo`;
- nothing of ours is outside a mount: the daemon binary comes from the `/kubecoderenvtools`
  ImageVolume and its socket from the `emptyDir` mounted beside it;
- the daemon's own working directory is one of those mounts, pinned there by the composer — which is
  also why the request's own working directory is blanked (below).

### The `/kaniko` sweep

`/kaniko` is kaniko's own directory and its blanket self-exclusion, so the executor's `--cleanup` —
the reset's included — never deletes anything under it. Three kinds of residue survive there and each
one silently corrupts the *next* build in the same container:

- **The unpacked context.** Tar extraction is additive, so build N+1 unpacks over build N's leftovers
  and a file deleted from the repo between two builds reappears in the new image via `COPY .`.
- **The numeric per-stage scratch directories.** Nothing prunes them, so a second multi-stage build
  in the same container meets the first one's files where it expects an empty directory — which both
  fails builds outright and lets a `COPY --from=` pick up what the previous build left.
- **The `Dockerfile` / `Dockerfile.dockerignore` pair the executor copies in on every build.** The
  ignore file is the dangerous one: kaniko takes `<dockerfile>.dockerignore` first and whole, so the
  next build — a different repo, a different context — silently builds under the previous build's
  exclusions.

So the daemon **sweeps before every exec**, inside the build slot: it lists `/kaniko` once at boot
and deletes every entry that was not in that listing. A container restart always gives a fresh
writable layer, so the boot listing is exactly what the stock kaniko image shipped — the keep-set
cannot be got wrong by hand and cannot drift when the upstream image changes, which a hand-written
name list against a binary we do not control could do both of. The reset's own staged directory — its
`dir://` context and the Dockerfile in it — sits under that root and was not there at boot, so the
sweep collects it along with everything else. `--cleanup` in the chart's flag list is kept because it
bounds idle disk, but nothing relies on it: the reset passes its own.

Nothing of ours lives under `/kaniko` — the daemon runs off the ImageVolume and its socket is in the
`emptyDir` — which is what lets the sweep be a plain "delete what was not there at boot" with no
carve-out.

Three things the daemon refuses outright, each `FailSetup` and each naming what it refused:

- **`KANIKO_DIR` and `--kaniko-dir`**, in either spelling: both move kaniko's directory out from
  under the sweep, leaving residue outside the swept root and taking the executor with it, so every
  later build on that daemon finds neither. The flag takes precedence over the variable, and the
  client passes flags through unchanged by design, so closing one spelling and not the other would
  leave the guarantee resting on client goodwill.
- **A `--dockerfile` that is absolute or climbs out of the context** — kaniko's own error for that
  case carries no path at all, so the refusal is ours and names the value.
- **A request asking for a terminal** — a build passes stdin, stdout and stderr.

The request's working directory is **blanked**, so the build inherits the daemon's own — the composer
pins it to a mount that survives `--cleanup`. A cwd the client could choose is a cwd a stale file
could be shadowed from.
