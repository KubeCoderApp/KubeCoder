# Binary modes

The worker is a **single static Go binary** (`CGO_ENABLED=0`, D068) that selects its mode from its own
**argv[0] basename** (D125), not from a subcommand. `dispatch` (`cmd/worker/main.go`) owns the
selection — `main` is just `dispatch(os.Args)` — and it selects the mode **and** the logging channel
before any arm runs.

| basename | Mode |
| --- | --- |
| `cexec` (exact `==`) | the pre-cobra cexec short-circuit; `argv[1:]` passes verbatim to the grammar ([cexec.md](cexec.md)) |
| `kaniko` (exact `==`) | the pre-cobra image-builder **client**; `argv[1:]` is the build's flags ([image-builder-client.md](image-builder-client.md)) |
| `cexecd` | the in-pod **exec daemon** a tool sidecar runs as its container command; its one argument is the socket path to bind ([exec-socket.md](exec-socket.md)) |
| `kanikod` | the image builder's **daemon**, run by the builder sidecar; its first argument is the socket path to bind and the rest are the executor flags it prepends to every build |
| `sandboxinit` (exact `==`) | the write-scope box's **init**, which `sandbox.Start` starts in a fresh user and mount namespace; it lays the box's mounts and execs the boxed command in its own process ([sandbox.md](sandbox.md)) |
| `renderpolicy` (exact `==`) | the managed policy **render**, the `policy-render` init container's command: it takes no arguments, renders the policy once before the dev container starts and exits 0 whatever the render did ([setup/claude-launch.md](setup/claude-launch.md)) |
| `worker` (exact `==`) | the env daemon — binds the three listeners and holds the pod open until SIGTERM ([startup-and-lifecycle.md](startup-and-lifecycle.md)) |
| anything else, canonically `kc` | the user-facing CLI, a cobra tree ([cli-tree.md](cli-tree.md)) |

These properties of that order are load-bearing:

- The **two client checks run first**, before any daemon check and before cobra, so a binary invoked
  as `cexec` or `kaniko` can never serve, whatever else is true. Each is an exact `==`, so `cexecd`
  and `kanikod` — which share their client's prefix — can never fall into a client arm.
- Every daemon match is an **exact `==`**, never a prefix, so an unknown basename falls to the CLI
  (which prints help) and never to a daemon. Only the literal `worker`, `cexecd` and `kanikod`
  invocations serve.
- Each daemon's error maps to **exit 1** directly in its own arm, bypassing cobra, so a daemon
  failure can never collapse into the CLI's usage-error code.
- The box's init is checked after the two clients and before the daemons, on the same exact `==`.
  It returns only when the boxed command never ran, and exits **125** then, with the failed step
  written to the status descriptor its command line names, or to stderr where that is not open.
- The policy render is checked after the box's init and before the daemons, on the same exact `==`,
  and always exits **0**: a failing init container is restarted and holds the pod in its init
  phase, where no worker serves the readiness a failed render belongs on, so the render records its
  outcome for the daemon to report instead.

Bare `kc` prints help; it does **not** serve. There is no `serve` subcommand — the daemon is reachable
only through the `worker` invocation name. Conversely the daemon parses no subcommands and prints no
help: trailing args are ignored.

The argv `dispatch` is handed is authoritative for the command line too, not just for the mode: the
CLI arm pushes `argv[1:]` into cobra explicitly, because cobra falls back to the process-global
`os.Args[1:]` for any root it is given none — and the slice pushed is always set and never `nil`,
`nil` being precisely that fall-back signal. Production is unaffected, `main` passing `os.Args`; what
it buys is that a test can drive any arm, cobra's included, from an argv it composed.

## Why argv[0] selects the mode (D125)

One image file has to be eight things, and each role wants its own name: the controller launches
`/opt/kubecoder/bin/worker` as the dev container's command, `…/bin/cexecd <socket>` as every tool
sidecar's, `…/bin/renderpolicy` as the policy-render init's and
`/kubecoderenvtools/bin/kanikod <socket> …` as the image builder's, the operator and
the in-pod agent type `kc session` / `kc project test` / `kc cexec`, and `cexec esp-idf …` and
`kaniko --destination …` are the two short-circuit symlinks. The eighth, `sandboxinit`, is the
one name no symlink carries: `sandbox.Start` sets it as the argv[0] of its own re-exec of the binary,
so a box needs nothing on any image beyond the mounted worker. One binary, no second artifact, no flag
to remember. The CLI is named `kc` rather than `worker` so the user-facing surface reads as a tool of
its own, with the daemons kept off it entirely.

The module builds one other `package main` — the `claude` shim, `cmd/claude-shim`, a separate binary
in a separate image ([claude-shim/image.md](claude-shim/image.md)). It reads nothing off its own
argv[0] and is no ninth mode of this one.

That the builder's client and daemon are one binary from one mounted image is load-bearing beyond
convenience: a pod can never hold two versions of the protocol between them, so there is nothing to
version-negotiate across the build socket ([exec-socket.md](exec-socket.md)).

## slog is the daemon's channel (D155)

`slog` belongs to the daemons. The `worker`, `cexecd` and `kanikod` arms install a text handler at
`INFO` on stderr — all three are servers; **every other arm gets a dead handler**, the box's init
and the policy render included — not enabled at
any level *and* with no sink, so a record can neither be formatted nor written. A CLI path with something to say must
**print** it; there is no level above which logging leaks back in.

The reason is the shared `internal/exec` runner, which logs every command it runs. That is exactly
right for the daemon — on a *successful* setup step that line is the only place the argv appears — but
under `kc project setup` it interleaved with the terse status output the operator's rule forbids.
Silencing at the **mode seam** rather than at the runner fixes every current and future CLI path at
once, and costs nothing: the CLI packages already print through injected writers. The `cexec` arm is
silenced too, so the same code cannot log differently depending on whether it was reached as
`kc cexec …` or through the symlink; the `kaniko` arm is silenced on the same rule, and the build's
own logging is its daemon's, in the builder container.

The dead handler is deliberately observable — `slog.Default().Enabled` is false at every standard
level under a CLI arm — so the rule is provable from a unit test that drives `dispatch`.

## The generated CLI reference

The operator manual's `kc` section (`manual/docs/reference/cli/`) is **generated from the cobra tree**:
`internal/clidocs` walks the commands and captures each one's rendered `--help` **verbatim** into a
fenced block — one committed page per command, plus the section index. It is deliberately not
`cobra/doc`'s markdown generator, which reflows help into prose: a page is the text the operator sees
in their own shell.

The one thing a page does **not** carry is the manual footer, which is a function of the pod
environment rather than of this tree ([cli-tree.md](cli-tree.md#help)). The test clears
`KUBECODER_MANUAL_URL` from its own process before rendering, so the pages are the same bytes
whichever machine generates them — and because that single test is both the `-update` generator and
the local drift check, the CI gate's regeneration clears it too.

Cobra's built-in `help` and `completion` are materialised **after** the documented set is collected,
so the root page lists them exactly as the CLI does while neither gets a page of its own. A hidden or
deprecated command gets none either — `clidocs.Documented` is that rule, and the coverage test imports
the function rather than restating it, so the gate can never demand a page the generator refuses to
write.

Regenerate from `worker/` and commit the result:

```bash
go test ./cmd/worker -run TestCLIReference -update
```

Two gates keep it honest, and a `kc` change that skips the regen trips both: the `TestCLIReference*`
tests fail in `go test ./...`, naming the stale page, and the `Jenkinsfile`'s CLI-reference drift gate
regenerates, stages and diffs the directory before the manual image bakes it. A **new** command
additionally needs its nav row in `manual/mkdocs.yml` — an un-navved page fails the manual's
`--strict` build ([operator-manual.md](../../docs/conventions/operator-manual.md)).

## Packaging and delivery

The worker ships as a self-contained **`scratch` image** that is mounted, never run — no OS userland,
no `ENTRYPOINT`, no `EXPOSE`. The image root **is** the binaries directory, so a mount of the image
is a mount of `bin`. Its whole layout:

| Path | What |
| --- | --- |
| `worker` | the static binary, built `CGO_ENABLED=0 GOFLAGS=-trimpath -ldflags="-s -w"` |
| `cexec` | a **relative** symlink to `worker`, baked at build time |
| `cexecd` | a **relative** symlink to `worker`, baked at build time |
| `kanikod` | a **relative** symlink to `worker`, baked at build time |
| `kc` | a **relative** symlink to `worker`, baked at build time |
| `renderpolicy` | a **relative** symlink to `worker`, baked at build time |
| `imagebuilder/kaniko` | a **relative** symlink to `../worker` — the one mode that cannot sit at the root |

Every entry is the binary or a link to it: the image carries no script, no interpreter and nothing
that is not this Go module's own output.

Every symlink target is a **bare relative path** — `worker`, or `../worker` for the one entry a
directory down — never an absolute one, so the links are mount-path-agnostic and a tree `COPY` into
the scratch stage preserves them (a per-file `COPY` of a symlink would dereference it).

### Why the client is not at the root

**This image is built by kaniko**, and kaniko cannot ship an entry called `kaniko`. Two independent
mechanisms in its own `pkg/util/fs_util.go` see to that, and both were confirmed against real builds:
saving a cross-stage dependency copies with a skip whose test is `strings.HasSuffix(src, "/kaniko")`,
so **any** entry of that name at **any** depth inside a `COPY --from=` source tree is dropped before
the ship stage sees it; and `/kaniko` is the first entry of kaniko's `defaultIgnoreList`, filtered out
of every snapshot, so the image root is closed to that name whatever the source was called. A
*regular file* of that name fails the build outright; a symlink vanishes silently. `kanikod` survives
because the check is a plain suffix.

So the client is staged under a different name outside the tree and gets its real one from its own
single-source `COPY`, which lands it at `imagebuilder/kaniko`. That `COPY` goes **before** the tree
copy on purpose: kaniko adds a symlink's resolved target to the layer that creates it, so with the
tree first the image would carry a second whole copy of the binary; dangling at snapshot time the
link costs a few hundred bytes.

The controller has to know where it landed, since that directory joins the dev container's `PATH`.
The Dockerfile's landing path and the composer's `WORKER_IMAGE_BUILDER_BIN_DIR` are one contract, and
neither file can see the other's half, so a test on each side pins it.

### Delivery

The controller mounts that image into the env pod as a read-only Kubernetes **ImageVolume** (D121) at
two paths: `/opt/kubecoder/bin` on the dev container, the policy-render init and every parity tool
sidecar, and
`/kubecoderenvtools/bin` on the image-builder sidecar, whose daemon therefore resolves at
`/kubecoderenvtools/bin/kanikod` straight from the image root
([worker-delivery.md](../../controller/docs/kubernetes/worker-delivery.md)). It launches
`/opt/kubecoder/bin/worker` from the dev container with `/opt/kubecoder/bin` and its `imagebuilder`
subdirectory on PATH, which is where the operator's `kc …`, `cexec …` and `kaniko …` invocations
resolve the symlinks. Inside a tool sidecar the exec daemon supplies the lead itself, for the
commands it starts, out of its own executable's directory ([exec-socket.md](exec-socket.md)) — that
directory only and not its `imagebuilder` subdirectory, so `kaniko` is the one mode that does not
resolve by bare name there. The mount root, the launched argv[0] and both PATH leads derive from one
controller constant, so they cannot drift; the composition side is
[pod-composition.md](../../controller/docs/kubernetes/pod-composition.md).

The packaged VS Code extension is **not** in this image; it ships as its own
([vscode-extension.md](vscode-extension.md)).

The dev container *image* the worker runs inside is built separately (in the DockerImages repo); the
worker only relies on `git`, `tmux`, `jq`, `curl` and the VS Code `code` CLI being present there.

## No VS Code tasks

The worker delivers **no** VS Code `tasks.json` into operator trees (D073). VS Code ignores
user/global tasks over a Remote connection, and injecting `.vscode/tasks.json` into an operator's
`/work/<repo>` checkout risks churn and accidental commits. The `kc` commands are the operator- and
extension-invocable surface instead, and session reopening is done by the installed extension.

What the rule bars is the **worker writing VS Code configuration into a tree it does not own**, and
the extension is a companion to that rather than a breach of it: it is installed programmatically
into KubeCoder-owned server infrastructure, it honours no VS Code config file, and the palette
entries it offers — including the ones that run `kc project` verbs — are *contributed commands*, so
what would have been a per-repo task file is now a per-window entry with nothing on disk behind it.
Those `kc project` entries do execute a `vscode.Task`, and that holds the same line rather than
excepting it: the task is built in memory when the entry is invoked, is contributed to no task list,
lives for the length of one run, and puts no file anywhere.
The one file it can put in an operator tree is a `.kubecoder/project.yaml` the operator pressed a
button asking for ([vscode-extension/docs/palette-commands.md](../../vscode-extension/docs/palette-commands.md)),
which is neither VS Code configuration nor unrequested.
