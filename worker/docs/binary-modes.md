# Binary modes

The worker is a **single static Go binary** that selects its mode from its own **argv[0] basename**
(D125), not from a subcommand:

- invoked as **`worker`** → it runs the env daemon directly (the job the old `serve` subcommand did):
  it binds the three listeners and holds the pod open until SIGTERM. It does **not** build the cobra
  tree, parse subcommands, or print help; trailing args are ignored.
- invoked as **`cexec`** → the pre-cobra cexec short-circuit (unchanged; see below).
- invoked under **any other name** — canonically **`kc`** — → it is the user-facing connect/exec
  CLI, a **cobra** command tree built by `newRootCmd` (`cmd/worker/cli.go`). Bare `kc` prints help —
  it does **not** serve. Every CLI command is a short-lived **foreground CLI** process that exits its
  own code: none is part of the worker daemon's lifecycle, and none adds a worker→controller surface
  (they dial the localhost sub-path or the Kubernetes API server, never the controller; D002).

`dispatch` (`cmd/worker/main.go`) owns this selection — `main` is just `dispatch(os.Args)`, and
`dispatch` selects both the mode **and** its logging channel (D155, below) before any arm runs. The
basename match is an **exact `==`** on `worker`, so an unknown basename can
never fall through to the daemon (the footgun-safe reading of D125): only the literal `worker`
invocation name ever serves. The `kc` symlink and the `worker` binary are the **same image file**;
the mode is purely argv[0]-driven (see Packaging).

## The command taxonomy

Under the `kc` CLI, commands follow a simple rule: an action verb that takes arguments or composes
lives under a **category**; a small, vetted set of verbs sits at the top level. The daemon is **not**
a CLI command — it is reached only via the `worker` invocation name. The tree:

| Invocation | What it does |
| --- | --- |
| basename `worker` (any args) | the env daemon — binds the three listeners, serves until SIGTERM (see [startup-and-lifecycle.md](startup-and-lifecycle.md)); reached only by this invocation name, never a CLI subcommand |
| `kc session [--new\|--ui] [--attach\|--no-attach] [--cwd P]` | the **one** interactive connect verb: bare is the smart default (create, or the picker on Reconnect when the cwd holds a running session), `--new` always creates, `--ui` always opens the two-tab `New \| Reconnect` picker ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `kc session attach <name>` | non-interactive attach to a named live session ([sessions/attach.md](sessions/attach.md)) |
| `kc session list [--output=json]` | list every session, both kinds, one `mode`-carrying row each; read-only ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `kc session create-headless [--cwd P] [--resume ID] [--agent A] [--model M] [--reasoning-effort E] [-e\|--env NAME=VALUE]…` | create a headless (programmatic) session and print its name; `-e/--env` passes env vars through to the spawned `claude` ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session send <name> [--prompt-file F] [--response-file F] [-v]` | synchronous send: POST the prompt, stream the response to stdout, condensed logs to stderr under -v (headless-only; [sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session interrupt <name>` | interrupt a headless session's in-flight turn (headless-only; [sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session status <name> [--output=json]` | render a session's status, both kinds ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session end <name>` | end a session, both kinds, idempotent ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc env` | per-env operations — a category parent; `env sync` and `env rename` are its members |
| `kc env sync [--mode <m>]` | reconcile this pod's own env via the controller's sync API (the in-pod self-action; D101) |
| `kc env rename <new name>` | rename this env's display name via the controller's rename API (the in-pod self-action; D101), then wait for it to propagate to the in-pod prompt |
| `kc env describe [--output=json]` | a full rundown of this env — the per-service/tool instruction blurbs joined with the controller self-read's env facts (ports, DNS name, capabilities, status, memory limit); read-only, needs the env self-action token (D186) |
| `kc project` | project automation — a category parent; `setup`/`build`/`test`/`lint` are its members ([project.md](project.md)) |
| `kc project setup\|build\|test\|lint [--project NAME]... [-v]` | run each selected component's statements from `.kubecoder/project.yaml`, in file order, fail-fast (pure-local, no daemon/controller/k8s; [project.md](project.md)) |
| `kc catalog [--output=json]` | list the deploy-time catalog — the service / toolchain / secret / profile **names** for authoring `config.yaml`; a **token-less** read of the controller's open `GET /catalog` (needs only `KUBECODER_CONTROLLER_URL`) |
| `kc status` | system-health check: the worker daemon (loopback `GET /healthz`) and the controller (reachable **and** authenticated via the env self-read); both checks always print, exit 0 iff both pass |
| `kc cexec <container> <cmd…>` | exec into a sibling container ([cexec.md](cexec.md)) |
| `kc help` / `kc <cmd> --help` | cobra's built-in help |

`cexec`, `catalog`, and `status` are the vetted top-level verbs on `kc`; `session`, `env`, and
`project` are categories. `catalog` and `status` earn the top level because each is a **whole-system**
read — neither is per-env nor per-session (the taxonomy rule's actual constraint) — and `kc status`
deliberately does **not** collide with the per-session `kc session status <name>`: the top-level one
takes no argument (`Args: cobra.NoArgs`), the per-session one takes exactly one, so both resolve
(D185). New per-env or per-session verbs are still added as one-row registrations under their
category, not as fresh top-level names. The cobra root is constructed with `Use: "kc"` (a hardcoded
literal, not derived from argv[0]), so help always reads `kc` regardless of how the CLI was invoked.

Adding a top-level verb is a **vetting act**, not a default: the taxonomy table and the sentence above
are amended in lockstep with the registration, and the choice is recorded (D185), never silently made.

## D185 — `catalog` and `status` are vetted top-level verbs

**Decision.** `kc catalog` and `kc status` (slice 089) sit at the **top level**, alongside `cexec`,
not under a category. The taxonomy's real constraint is that an action verb which is **per-env** or
**per-session** belongs under its category (`env`, `session`); `catalog` and `status` are neither —
each is a **whole-system read** (`catalog` reads the deployment's catalog; `status` reports the
worker + controller health), so a category would be a misnomer. Adding them is recorded here rather
than done silently, because widening the vetted top-level set is exactly the kind of change the
taxonomy exists to gate.

`kc status` **must not collide** with the existing per-session `kc session status <name>`. It does
not: the top-level command carries `Args: cobra.NoArgs` and the per-session one `Args:
cobra.ExactArgs(1)`, they hang off different parents (`kc` vs. `kc session`), and cobra resolves each
unambiguously — `kc status` never reaches the session subtree, and `kc session status foo` never
reaches the top-level verb.

## Help model

- Bare `kc`, `kc help`, `kc --help`, and `kc -h` print the help page (the full top-level command
  listing) to **stdout** and exit **0**. Bare `kc` never serves — this footgun-guard carries over
  verbatim from the old bare-`worker`; the daemon is reached only via the `worker` invocation name.
- `kc <command> --help` prints that command's usage to stdout and exits 0 — including
  `kc session --help` (which lists `attach`/`list` and the headless-drive verbs) and the
  bare-category `kc env`.
- The `worker` invocation name has **no help**: it does not parse subcommands, so a bare `worker` (or
  `worker anything`) serves rather than printing help.
- Every help render ends with the **manual footer** — `Full manual: https://kubecoder.home/help/`
  (`internal/manual`, the single source). There is **no `kc man` subcommand**; the footer is the whole
  pointer. It has **two renderers**, because the CLI has two help engines:
  - the **cobra tree** — the footer is appended to cobra's **default usage template** (extended, not
    forked) on the **root**, in `newRootCmd`. Cobra resolves an unset help/usage template by walking
    up to the parent, and every help render ends with the usage string, so that one line puts the
    footer on every command's help **and** on the usage block cobra prints on a usage error (exit 2).
  - **cexec's grammar** — `kc cexec -h` (and the bare `cexec` symlink) never reaches cobra
    (`DisableFlagParsing`, WK-08), so `cexec.Run`'s leading-help path prints `cexec.Usage()` and
    appends the same footer itself. It is appended, never baked into `usageText`: cobra renders that
    text as the command's `Long`, so a footer inside it would print **twice** under `kc help cexec`
    (which renders the Long *and* the usage block).

## The generated CLI reference

The operator manual's `kc` section (`manual/docs/reference/cli/`) is **generated from this tree**:
`internal/clidocs` walks the cobra commands and captures each one's rendered `--help` **verbatim**
into a fenced block — one committed page per command, plus the section index. It is deliberately not
`cobra/doc`'s markdown generator (which reflows help into prose): a page is the text the operator
sees in their own shell, footer included. Cobra's built-in `help` / `completion` are materialised
before capture — so the root page lists them, exactly as the CLI does — but get **no page of their
own** (they are the framework's commands, not KubeCoder's; the section index says so). A **hidden or
deprecated** command gets none either — `clidocs.Documented` is that rule, and the coverage test
shares the function rather than restating it, so the gate can never demand a page the generator
refuses to write.

Regenerate (from `worker/`) and commit the result:

```bash
go test ./cmd/worker -run TestCLIReference -update
```

Two gates keep it honest, and a `kc` change that skips the regen trips both: the `TestCLIReference*`
tests fail in `go test ./...` (naming the stale page), and the `Jenkinsfile`'s **CLI reference drift
gate** regenerates, stages, and diffs the directory before the manual image bakes it. A **new**
command additionally needs its nav row in `manual/mkdocs.yml` — an un-navved page fails the manual's
`--strict` build ([operator-manual.md](../../docs/conventions/operator-manual.md)).

## No rejection is ever silent

**No command in the `kc` tree silences cobra** — there is no `SilenceErrors`/`SilenceUsage` anywhere in
the tree. So every rejection cobra raises (an unknown command, an unknown/bad flag, a parse error, an
`Args`-validator failure) **prints its own diagnostic to stderr** and exits with the usage code **2**:
it never silently starts the service, and never exits with zero bytes of output. An in-pod agent that
gets a bare exit code has no way to correct itself, so the diagnostic is the contract.

Cobra has **two** rejection shapes, and both are in use here:

- a **resolved command** (`kc session status` with no name, `kc project list --project x`, a stray
  `kc session bogus`) prints the `Error: …` line **plus the full usage block** — self-correcting: the
  flags and arguments the command *does* accept are right there;
- a **root-level unknown command** (`kc bogus`) prints the `Error: …` line **plus a
  `Run 'kc --help' for usage.` pointer**, and no usage block — cobra rejects it during resolution, before
  execution, which is a different branch. This is by design; the root is not "aligned" to the other shape.

Both halves land on **stderr**, including the usage block: cobra writes it through the *root's out
writer*, and the binary binds no writer on the root, so it falls back to `os.Stderr`. That is also why
production must never `SetOut` the root — the same writer field carries every **help** render, which
must keep going to **stdout** (above).

A handful of exit-2 rejections are raised by the **command itself**, not cobra — `env sync`'s invalid
`--mode`, `kc session create-headless`'s malformed `-e/--env` token, and `kc session attach`'s wrong
positional count. Those print their own one-line message to stderr and **no usage block** (their `RunE`
exits through the `exit` seam and returns nil, so cobra adds nothing). Same code, deliberately terser
shape.

## D155 — slog is the daemon's channel; the `kc` CLI emits no slog

**Decision.** `slog` belongs to the **daemon**. The `kc` CLI — the whole cobra tree *and* the `cexec`
symlink short-circuit — **emits no slog at all**; it speaks to the user on **stdout/stderr** only.
`dispatch` installs the channel per mode, at the same point it selects the mode: the `worker` name
gets the text handler at `INFO` on stderr (unchanged in level, destination, and format); every other
arm gets a **dead** handler — not enabled at any level *and* with no sink, so a record can neither be
formatted nor written. A CLI path with something to say must **print** it; there is no level above
which logging leaks back in.

**Why.** The shared `internal/exec` `OSRunner` logs every command it runs (`slog.Info("run", "cmd",
…)`), which is exactly right for the daemon — on a *successful* setup step that line is the only
place the argv appears — but under `kc project setup` it interleaved with the terse init.d status
output the operator's rule forbids (*no output beyond the status line except when the command
fails*):

```
time=… level=INFO msg=run cmd="echo setup" cwd=/work/KubeCoderTestRepo
root: echo setup    [  OK  ]
```

Silencing at the **mode seam** rather than at the runner (or per command tree) fixes every current
*and future* CLI path at once, and costs nothing: the CLI packages already print through injected
writers and already document "never slog" (`sessioncli`, `projectcli`, `synccli`, `renamecli`,
`cexec`), and the statement text a CLI user needs is already in the user-facing transcript. The
`cexec` arm is silenced too, so the same code cannot log differently depending on whether it was
reached as `kc cexec …` or through the symlink.

The **daemon keeps full observability** — the setup steps, the serving lines, the shutdown handlers,
and the surface-③ `/projects` fan-out (whose transcript is captured into buffers while its `run`
lines go to pod stderr). Nothing about the daemon's channel changes.

The dead handler is deliberately observable: `slog.Default().Enabled(ctx, …)` is **false** at every
standard level under a CLI arm, so the rule is provable from a unit test that drives `dispatch` —
no file-descriptor capture, no extra seam.

## Exit-code convention

A single `exit` seam (`var exit = os.Exit`, overridable in tests) routes every exit:

- **0** — success, including bare `kc` and any help render, and a clean daemon return.
- **2** — a usage error on the `kc` CLI: an unknown command, a bad flag, or an `Args`-validator
  failure. These are the only paths that reach `dispatch` through cobra's `Execute()` error, and **each
  one prints** — the error line plus the usage block (or, at the root, the `--help` pointer), on stderr;
  see [No rejection is ever silent](#no-rejection-is-ever-silent) above. A few commands raise their own
  exit 2 from inside `RunE` instead (marked below); those print their own message and no usage block.
- **1** — a generic runtime failure. The **daemon** run() failure maps to **1**: `dispatch`'s
  `worker`-name arm logs `slog.Error("worker failed", …)` and exits 1 directly (bypassing cobra), so
  a daemon failure never collapses into the usage→2 path.
- The connect/exec commands surface their **own** integer codes directly from `RunE`:
  `session attach` → 3 (never live) / 2 (wrong positional count — **its own** message, no usage block:
  `attach` deliberately carries no cobra `Args` validator, so `Attach` owns the check) / 1 (attach
  failure);
  `cexec` → 125 (transport) / 255 (setup or usage) / the remote exit code verbatim;
  `env sync` → 0 (success) / 3 (a `409` controller refusal — both env-not-running and a safe-sync
  restart-required) / 4 (a `403` authorization refusal) / 5 (controller unreachable / transport
  failure) / 2 (a bad flag — **cobra's** error line + usage block — or an invalid `--mode` value,
  **its own** message with no usage block, raised in the cli layer before any call) /
  1 (any other controller status — `401`/`404`/`422`/`500` — or the missing-precondition case where
  `KUBECODER_ENV_TOKEN` / `KUBECODER_CONTROLLER_URL` is unset);
  `env rename` → 0 (success — the rename applied; the propagation-wait observed the new name **or**
  timed out as the non-failing "renamed, propagation unobserved") / 3 (a refusal — a `422` invalid
  name **or** a `409` name-conflict / env-deleting) / 4 (a `403` authorization refusal) / 5
  (controller unreachable / transport failure) / 2 (the wrong positional count — cobra's `ExactArgs(1)`,
  so the error line + usage block print before any call) / 1 (any other controller status —
  `401`/`404`/`500` — or the
  missing-precondition case). **Note `env rename` folds `422` into exit 3** (a `422` invalid name is
  a refusal), whereas `env sync` maps `422` to exit 1 — these are different rows, not the same code.
- The `kc project` execution verbs (`setup`/`build`/`test`/`lint`) → 0 (all selected components'
  statements succeeded, all-skips included) / 1 (the first non-zero statement — fail-fast — or an
  absent/malformed `.kubecoder/project.yaml`) / 2 (a bad flag or a stray arg — **cobra's** error line +
  usage block — or an unknown component named in `--project`, the runner's **own** message; all raised
  before any statement runs) ([project.md](project.md)).
- `kc session list` → 0 (the list rendered — an empty list is a normal exit-0 outcome, `no sessions`
  on stdout / `[]` under `--output=json`) / 1 (the list call failed: daemon unreachable or a transport
  error) / 2 (a stray positional or a bad flag — **cobra's** error line + usage block, raised before
  RunE by its `Args: cobra.NoArgs`). It adds no code beyond the shared three
  ([sessions/connect-cli.md](sessions/connect-cli.md)).
- `kc catalog` → 0 (the catalog rendered — hand-aligned human columns, or a JSON object under
  `--output=json`) / 1 (controller unreachable / transport, a decode failure, an unexpected controller
  status, or the missing-precondition case where `KUBECODER_CONTROLLER_URL` is unset) / 2 (a stray arg
  or a bad flag — **cobra's** error line + usage block, raised before RunE by its `Args:
  cobra.NoArgs`). It is **token-less**: it needs only `KUBECODER_CONTROLLER_URL` and sends no bearer
  (the endpoint is open), so it works in a pod whose self-action token is unset.
- `kc status` → 0 (BOTH health checks passed) / 1 (either check failed — the worker `/healthz` loopback
  probe **or** the controller self-read — or the missing-precondition case where `KUBECODER_ENV_TOKEN`
  / `KUBECODER_CONTROLLER_URL` / the env-id is unset) / 2 (a stray arg or a bad flag — **cobra's**
  error line + usage block). Both checks always run and print, so "worker down", "controller
  unreachable", and "controller reachable but not authenticated" are distinguishable in the **text**;
  the exit code is the scriptable 0-iff-healthy / non-zero-otherwise signal.
- `kc env describe` → 0 (the rundown rendered — human sections, or kc's projected view under
  `--output=json`) / 1 (controller unreachable / transport, reachable-but-not-authenticated, an
  unexpected controller status, or the missing-precondition case where `KUBECODER_ENV_TOKEN` /
  `KUBECODER_CONTROLLER_URL` / the env-id is unset) / 2 (a stray arg or a bad flag — **cobra's** error
  line + usage block, raised before RunE by its `Args: cobra.NoArgs`). It self-reads the controller
  with this env's self-action token and adds no new wire surface: it joins the worker's local
  instruction fields with the self-read's env facts (D186).
- The `kc session` headless-drive verbs (`create-headless`/`send`/`interrupt`/`status`/`end`) share
  one map ([sessions/headless-cli.md](sessions/headless-cli.md)): **0** success / **1** a generic
  runtime failure (daemon unreachable, transport error, a `send` prompt-read failure, a persistent
  response-stream failure, or a `send` turn that resolved as error/interrupted) / **2** a usage error
  (wrong positional count / bad flag, raised — and **printed**, error line + usage block — by cobra
  before RunE; `create-headless`'s malformed `-e/--env` token is the one exit 2 the command raises
  itself, with its own message and no usage block) / **3** (`send` only) the session
  is busy with an in-flight turn (the localhost `409 session-busy`) — "retry later" / **4** the named
  session cannot serve this op (unknown for `send`/`interrupt`/`status`; interactive for
  `send`/`interrupt`, which are headless-only) / **130** (`send` only) killed by SIGINT/SIGTERM after
  firing an interrupt so a killed send never strands the turn. `end` is idempotent (an unknown name is
  a 204 no-op → 0).

Because each action command exits its own code from inside `RunE`, only cobra's usage/resolution
errors reach `dispatch`'s exit-2 path, and only a help render reaches its exit-0 path — a daemon
failure or a command-specific code can never collapse into the generic usage code.

## The cexec symlink form

`cexec` is also reached without the `kc` prefix: `dispatch` checks `filepath.Base(os.Args[0])`
(`isCexecSymlink`) **before** the basename switch and cobra, so when the binary is invoked through a
`cexec` symlink (on the dev container's PATH) the container is the first arg after `argv[0]`
(`os.Args[1:]`, passed verbatim to `cexec.Run`). This is how the operator runs `cexec esp-idf idf.py
build` ergonomically; the `kc cexec …` subcommand form is the same code. The `cexec` command sets
`DisableFlagParsing`, so pflag never reinterprets the post-container argv — `internal/cexec`'s
grammar remains the sole parser (see [cexec.md](cexec.md)).

## Packaging

The worker ships as a **single static Go binary** (`CGO_ENABLED=0`, D068) inside a self-contained
`scratch` image laid out `bin/worker` + `bin/cexec` + `bin/kc` (two baked **relative** symlinks to
`worker`) + `share/extension.vsix` — there is no `/opt/kc` bundle or interpreter to distribute. The
`cexec` and `kc` symlinks are baked at **build time** alongside the binary (`ln -s worker cexec` and
`ln -s worker kc`); they are never created at pod runtime, and a tree COPY into the scratch stage
preserves them. The image is mounted into the env pod as a read-only ImageVolume at `/opt/kubecoder`
(D121, never run as a container, so no ENTRYPOINT); the controller launches `/opt/kubecoder/bin/worker`
(the daemon, by that invocation name) from the kube-coder-dev main container with `/opt/kubecoder/bin`
on PATH, which is where the operator's `kc …` and `cexec …` invocations resolve the symlinks. The
session-restore extension ships as the image file `share/extension.vsix`, which the worker locates
relative to its own executable (the sibling `../share/extension.vsix`) and installs read-only — no
runtime write (see [vscode-extension.md](vscode-extension.md)). The dev container *image* it runs
inside is built separately (in the DockerImages repo); the worker only relies on `git`, `tmux`, `jq`,
and the VS Code `code` CLI being present.

## Why argv[0] selects the mode (D125)

The worker is one image file that has to be three things: the long-lived env **daemon** the
controller launches, the **cexec** transport into sibling tool containers, and the operator's
**connect/exec CLI**. argv[0]-basename selection keeps that one binary while giving each role its own
ergonomic name on PATH: the controller launches `/opt/kubecoder/bin/worker` (the daemon), the
operator types `kc session` / `kc env sync` / `kc cexec` (the CLI), and `cexec esp-idf …` is the
short-circuit symlink — all the same binary, no second artifact, no flag to remember. The CLI is
named **`kc`** (not `worker`) so the user-facing surface reads as a tool of its own, with the daemon
kept off the CLI entirely.

The mode selector is deliberately an **exact `==` on `worker`**, not a prefix or a default-to-serve:
the bare-invocation **footgun-guard** — "print help, never serve" — carries over verbatim to `kc`,
and an unknown basename routes to the CLI (help), never the daemon. Only the literal `worker`
invocation name serves. The daemon's `run()`-error → **exit 1** contract is enforced directly in
`dispatch`'s `worker`-name arm (a `slog.Error` + `exit(1)`, bypassing cobra), so a daemon failure can
never collapse into the CLI's generic usage→2 path. There is **no `serve` subcommand** — it is
retired entirely; the daemon is reachable only via the `worker` invocation name.

## No VS Code tasks

The worker delivers **no** VS Code `tasks.json` into operator trees (D073). VS Code ignores
user/global tasks over a Remote connection, and injecting `.vscode/tasks.json` into an operator's
`/work/<repo>` checkout risks churn and accidental commits. The connect/attach commands above are
the operator- and extension-invocable surface instead; session reopening is done by the installed
extension (see [vscode-extension.md](vscode-extension.md)), not a tasks file.
