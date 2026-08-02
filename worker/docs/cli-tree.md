# The `kc` command tree

`kc` is the in-pod user CLI — what the operator types in a pod shell and what the in-pod agent shells
out to. It is a cobra tree built by `newRootCmd`, reached through any invocation name that is not
`worker` or `cexec` ([binary-modes.md](binary-modes.md)). The root's `Use` is the hardcoded literal
`kc`, so help always reads `kc` however the binary was invoked.

Every command is a short-lived **foreground process** that exits its own code; none is part of the
daemon's lifecycle.

## The taxonomy rule (D100)

An action verb that is **per-env** or **per-session** lives under its category — `env`, `session`,
`project`. A small, vetted set of verbs sits at the top level. Adding one is a **vetting act**: the
table below and the rule are amended in lockstep with the registration, and the choice is recorded,
never silently made.

`catalog` and `status` earn the top level because each is a **whole-system read** — neither per-env nor
per-session, so a category would be a misnomer (D185). `kc status` deliberately does not collide with
the per-session `kc session status <name>`: the top-level one takes `NoArgs`, the per-session one
`ExactArgs(1)`, and they hang off different parents, so cobra resolves each unambiguously.

## The tree

| Command | What it does |
| --- | --- |
| `kc session [--new\|--ui] [--attach\|--no-attach] [--cwd P] [--omit-current-folder]` | the **one** interactive connect verb: bare is the smart default, `--new` always creates, `--ui` always opens the two-tab picker; `--omit-current-folder` leaves the current-folder row off its New tab ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `kc session attach <name>` | non-interactive attach to a named live session; never creates ([sessions/attach.md](sessions/attach.md)) |
| `kc session list [--output=json]` | read-only, cross-kind list, one `mode`- and `title`-carrying row each ([sessions/session-list-cli.md](sessions/session-list-cli.md)) |
| `kc session create-headless [--cwd] [--resume] [--agent] [--model] [--reasoning-effort] [-e NAME=VALUE]…` | create a headless session and print its name ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session send <name> [--prompt-file F] [--response-file F] [-v]` | synchronous send; headless-only ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session interrupt <name>` | interrupt an in-flight turn; headless-only |
| `kc session status <name> [--output=json]` | render one session's status, both kinds |
| `kc session end <name>` | end a session, both kinds, idempotent |
| `kc env sync [--mode m]` | reconcile this pod's own env via the controller (D101) |
| `kc env rename <new name>` | rename this env's display name via the controller, then wait for it to reach the in-pod prompt |
| `kc env describe [--output=json]` | full rundown of this env ([env-describe.md](env-describe.md)) |
| `kc project setup\|build\|test\|lint [--project N]… [-v]` | run the selected components' statements, fail-fast ([project.md](project.md)) |
| `kc project list [--output=json]` | the component-keyed introspection primitive |
| `kc project info` | the human capability report |
| `kc catalog [--output=json]` | the deploy-time catalog names for authoring `config.yaml`; a **token-less** read of the controller's open endpoint |
| `kc status` | system health: the worker daemon over loopback `/healthz` **and** the controller (reachable *and* authenticated); both always print, exit 0 iff both pass |
| `kc cexec <container> [-s \| <cmd>…]` | exec into a sibling container ([cexec.md](cexec.md)) |

`env` and `project` are **runnable** category parents: each carries `Args: cobra.NoArgs` **and** a
`RunE` that renders its own help. The pair is load-bearing together, not separately — cobra's
`execute()` returns `flag.ErrHelp` at its `!Runnable()` check *before* it reaches `ValidateArgs`, so
a validator on a parent carrying no `Run`/`RunE` is never consulted. So bare `kc env` and bare
`kc project` print that category's help on **stdout** and exit **0**, while a typo'd
`kc env <unknown>` is a usage rejection like `kc session <unknown>`
([cli-exit-codes.md](cli-exit-codes.md)) — no category parent reports a command that did nothing as
success. Cobra's own `help` and `completion` are materialised on execute and appear in the root
listing.

The five `[--output=json]` rows above share one accepted value set and one rejection, and the human
renders share one column-width convention — [cli-output.md](cli-output.md).

## Which commands leave the pod

This is the split that matters when reading the tree. Most verbs are pure-local or talk to the
worker's own loopback listeners. **Five dial the controller's surface ①** through
`internal/controllerclient`, each for this env only, as a short-lived client process acting as the
operator:

| Verb | Call | Bearer |
| --- | --- | --- |
| `env sync` | `POST /environments/{envId}/sync` | the env self-action token |
| `env rename` | `POST /environments/{envId}/rename` | the env self-action token |
| `env describe` | `GET /environments/{envId}` | the env self-action token |
| `status` | `GET /environments/{envId}` | the env self-action token |
| `catalog` | `GET /catalog` | **none** — the endpoint is open, so `catalog` works in a pod whose self-action token is unset |

The **daemon** still originates no controller call — nothing in the serve path imports that package.
The rule is about the server surface, not the binary: there is no worker→controller *server* surface,
while the binary's CLI modes may self-serve over surface ① (D101/D102). See
[wire-surfaces.md](../../docs/architecture/wire-surfaces.md).

`kc cexec` dials the Kubernetes API server, and the session verbs dial the worker's own localhost
sub-path ([api/localhost-subpath.md](api/localhost-subpath.md)).

## Help

Bare `kc`, `kc help`, `kc --help` and `kc -h` print the help page to **stdout** and exit **0**. `kc
<command> --help` prints that command's usage the same way. The `worker` invocation has no help at all.

Every help render ends with the **manual footer** — `Full manual: https://kubecoder.home/help/`, from
the single `internal/manual` source. There is no `kc man` subcommand; the footer is the whole pointer.
It has **two renderers**, because the CLI has two help engines:

- **the cobra tree** — the footer extends cobra's default *usage* template on the root. Cobra resolves
  an unset template by walking up to the parent and every help render ends with the usage string, so
  that one line puts the footer on every command's help **and** on the usage block printed on a usage
  error.
- **cexec's grammar** — `kc cexec -h` and the bare `cexec` symlink never reach cobra
  (`DisableFlagParsing`), so the grammar's help path appends the same footer itself. It is appended,
  never baked into the usage text: cobra renders that text as the command's `Long`, so a footer inside
  it would print twice under `kc help cexec`.
