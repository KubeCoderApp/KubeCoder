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

## The pre-exec sweep

`/kaniko` is kaniko's own directory and its blanket self-exclusion, so the executor's `--cleanup`
never deletes anything under it. Three kinds of residue survive there and each one silently corrupts
the *next* build in the same container:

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
name list against a binary we do not control could do both of. `--cleanup` is kept because it bounds
idle disk, but nothing relies on it.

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
