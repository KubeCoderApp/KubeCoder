# Binary modes

The worker is a **single static Go binary** (`CGO_ENABLED=0`, D068) that selects its mode from its own
**argv[0] basename** (D125), not from a subcommand. `dispatch` (`cmd/worker/main.go`) owns the
selection — `main` is just `dispatch(os.Args)` — and it selects the mode **and** the logging channel
before any arm runs.

| basename | Mode |
| --- | --- |
| `cexec` (exact `==`) | the pre-cobra cexec short-circuit; `argv[1:]` passes verbatim to the grammar ([cexec.md](cexec.md)) |
| `cexecd` | the in-pod **exec daemon** a tool sidecar runs as its container command; its one argument is the socket path to bind ([exec-socket.md](exec-socket.md)) |
| `worker` (exact `==`) | the env daemon — binds the three listeners and holds the pod open until SIGTERM ([startup-and-lifecycle.md](startup-and-lifecycle.md)) |
| anything else, canonically `kc` | the user-facing CLI, a cobra tree ([cli-tree.md](cli-tree.md)) |

Three properties of that order are load-bearing:

- The **cexec check runs first**, before either daemon check and before cobra, so a binary invoked as
  `cexec` can never serve, whatever else is true. It is an exact `==`, so `cexecd` — which shares the
  prefix — can never fall into the client arm.
- Both daemon matches are an **exact `==`**, never a prefix, so an unknown basename falls to the CLI
  (which prints help) and never to a daemon. Only the literal `worker` and `cexecd` invocations
  serve.
- Each daemon's error maps to **exit 1** directly in its own arm, bypassing cobra, so a daemon
  failure can never collapse into the CLI's usage-error code.

Bare `kc` prints help; it does **not** serve. There is no `serve` subcommand — the daemon is reachable
only through the `worker` invocation name. Conversely the daemon parses no subcommands and prints no
help: trailing args are ignored.

## Why argv[0] selects the mode (D125)

One image file has to be four things, and each role wants its own name: the controller launches
`/opt/kubecoder/bin/worker` as the dev container's command and `…/bin/cexecd <socket>` as every tool
sidecar's, the operator and the in-pod agent type `kc session` / `kc project test` / `kc cexec`, and
`cexec esp-idf …` is the short-circuit symlink. One binary, no second artifact, no flag to remember.
The CLI is named `kc` rather than `worker` so the user-facing surface reads as a tool of its own,
with the daemons kept off it entirely.

## slog is the daemon's channel (D155)

`slog` belongs to the daemons. The `worker` and `cexecd` arms install a text handler at `INFO` on
stderr — both are servers; **every other arm gets a dead handler** — not enabled at any level *and*
with no sink, so a record can neither be formatted nor written. A CLI path with something to say must
**print** it; there is no level above which logging leaks back in.

The reason is the shared `internal/exec` runner, which logs every command it runs. That is exactly
right for the daemon — on a *successful* setup step that line is the only place the argv appears — but
under `kc project setup` it interleaved with the terse status output the operator's rule forbids.
Silencing at the **mode seam** rather than at the runner fixes every current and future CLI path at
once, and costs nothing: the CLI packages already print through injected writers. The `cexec` arm is
silenced too, so the same code cannot log differently depending on whether it was reached as
`kc cexec …` or through the symlink.

The dead handler is deliberately observable — `slog.Default().Enabled` is false at every standard
level under a CLI arm — so the rule is provable from a unit test that drives `dispatch`.

## The generated CLI reference

The operator manual's `kc` section (`manual/docs/reference/cli/`) is **generated from the cobra tree**:
`internal/clidocs` walks the commands and captures each one's rendered `--help` **verbatim** into a
fenced block — one committed page per command, plus the section index. It is deliberately not
`cobra/doc`'s markdown generator, which reflows help into prose: a page is the text the operator sees
in their own shell, footer included.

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
no `ENTRYPOINT`, no `EXPOSE`. Its layout, all at the image root:

| Path | What |
| --- | --- |
| `bin/worker` | the static binary, built `CGO_ENABLED=0 GOFLAGS=-trimpath -ldflags="-s -w"` |
| `bin/cexec` | a **relative** symlink to `worker`, baked at build time |
| `bin/cexecd` | a **relative** symlink to `worker`, baked at build time |
| `bin/kc` | a **relative** symlink to `worker`, baked at build time |
| `cexecd` | a **relative** symlink to `bin/cexecd`, at the image root |
| `share/extension.vsix` | the packaged VS Code extension ([vscode-extension.md](vscode-extension.md)) |

The controller mounts that image into the env pod as a read-only Kubernetes **ImageVolume at
`/opt/kubecoder`** (D121) — on the dev container and on every parity tool sidecar — and launches
`/opt/kubecoder/bin/worker` from the dev container with `/opt/kubecoder/bin` on PATH, which is where
the operator's `kc …` and `cexec …` invocations resolve the symlinks. The mount root, the launched
argv[0] and the PATH lead all derive from one controller constant, so they cannot drift; the
composition side is [pod-composition.md](../../controller/docs/kubernetes/pod-composition.md).

The **root-level `cexecd`** exists for the one container that mounts this image somewhere else: the
isolated build tool takes the image root at `/kubecoderenvtools/bin`, so the entry is what makes its
daemon resolve at `/kubecoderenvtools/bin/cexecd`
([build-toolchains.md](../../controller/docs/kubernetes/build-toolchains.md)).

Every symlink target is a **bare relative path** — `worker`, `bin/cexecd` — never an absolute one, so
the links are mount-path-agnostic and a tree `COPY` into the scratch stage preserves them (a per-file
`COPY` of a symlink would dereference it). The `.vsix` rides in from the build context; the build
context is the repo **root**, so `scripts/package-extension.sh` must have run first — a build with no
prior packaging hard-fails at the `COPY`.

The dev container *image* the worker runs inside is built separately (in the DockerImages repo); the
worker only relies on `git`, `tmux`, `jq`, `curl` and the VS Code `code` CLI being present there.

## No VS Code tasks

The worker delivers **no** VS Code `tasks.json` into operator trees (D073). VS Code ignores
user/global tasks over a Remote connection, and injecting `.vscode/tasks.json` into an operator's
`/work/<repo>` checkout risks churn and accidental commits. The `kc` commands are the operator- and
extension-invocable surface instead, and session reopening is done by the installed extension. Its
counterpart — installing a programmatic extension into KubeCoder-owned server infrastructure — is
consistent with this rule, not a reversal of it: it touches no operator tree.
