# The `kc` command tree

`kc` is the in-pod user CLI — what the operator types in a pod shell and what the in-pod agent shells
out to. It is a cobra tree built by `newRootCmd`, reached through any invocation name that is not
`worker` or `cexec` ([binary-modes.md](binary-modes.md)). The root's `Use` is the hardcoded literal
`kc`, so help always reads `kc` however the binary was invoked.

Every command is a short-lived **foreground process** that exits its own code; none is part of the
daemon's lifecycle.

## The taxonomy rule (D100)

An action verb that is **per-env** or **per-session** lives under its category — `env`, `session`,
`project`, `timer`. A small, vetted set of verbs sits at the top level. Adding one is a **vetting act**: the
table below and the rule are amended in lockstep with the registration, and the choice is recorded,
never silently made.

`catalog` and `status` earn the top level because each is a **whole-system read** — neither per-env nor
per-session, so a category would be a misnomer (D185). `kc status` deliberately does not collide with
the per-session `kc session status <name>`: the top-level one takes `NoArgs`, the per-session one
`ExactArgs(1)`, and they hang off different parents, so cobra resolves each unambiguously.

`sandbox-hook` earns the top level because no operator and no agent runs it (D293): it is the
**PreToolUse hook** a sandboxed headless session's `claude` runs before each file-tool call, deciding
the payload on its stdin against the write scope its own environment carries
([sandbox.md](sandbox.md#the-write-scope-hook)). It acts on no env and
on no named session, so neither category fits, and under `session` it would read as a verb on one.
Its exit codes are the hook contract's rather than the tree's — 0 lets the call through, 2 denies it,
1 is a hook error the call runs past — so cobra's exit-2 usage rejection reads as a denial; the
registration passes no argument.

## The tree

| Command | What it does |
| --- | --- |
| `kc session [--new\|--ui] [--attach\|--no-attach] [--cwd P] [--omit-current-folder]` | the **one** interactive connect verb: bare is the smart default, `--new` always creates, `--ui` always opens the two-tab picker; `--omit-current-folder` leaves the current-folder row off its New tab ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `kc session attach <name>` | non-interactive attach to a named live session; never creates, and needs a terminal ([sessions/attach.md](sessions/attach.md)) |
| `kc session list [--output=json]` | read-only, cross-kind list, one `mode`- and `title`-carrying row each ([sessions/session-list-cli.md](sessions/session-list-cli.md)) |
| `kc session create-headless [--cwd] [--resume] [--agent] [--model] [--reasoning-effort] [-e NAME=VALUE]… [--disable-slash-commands] [--strict-mcp-config] [--enable-cross-session-messaging] [--mcp-config V]… [--disable-fleet-admin] [--sandbox] [--sandbox-writable-dir D]… [--sandbox-ro-cwd]` | create a headless session and print its name ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session send <name> [--prompt-file F] [--response-file F] [-v]` | synchronous send; headless-only ([sessions/headless-cli.md](sessions/headless-cli.md)) |
| `kc session interrupt <name>` | interrupt an in-flight turn; headless-only |
| `kc session status <name> [--output=json]` | render one session's status, both kinds |
| `kc session end <name>` | end a session, both kinds, idempotent |
| `kc env restart` | apply this pod's own env config by having the controller recreate the pod (D101); no flag, no argument |
| `kc env check <config.yaml>` | restart's composition check on a file, restarting nothing; the file is checked as the config of the repo its git checkout's `origin` names ([lifecycle/restart.md](../../controller/docs/lifecycle/restart.md#step-2-on-its-own-the-manifest-check-d302)) |
| `kc env stop` | stop this pod's own env, and with it this pod; fires immediately, asks nothing |
| `kc env rename <new name>` | rename this env's display name via the controller, then wait for it to reach the in-pod prompt |
| `kc env describe [--output=json]` | full rundown of this env ([env-describe.md](env-describe.md)) |
| `kc project setup\|build\|test\|lint [component]… [--project N]… [-v]` | run the selected components' statements; `setup`/`build` stop at the first failing one, `test`/`lint` run them all ([project.md](project.md)) |
| `kc project list [--output=json]` | the component-keyed introspection primitive |
| `kc project info` | the human capability report |
| `kc timer create --title T (--at TIME \| --cron EXPR) --prompt-file F\|- [--model M] [--reasoning-effort E]` | create a timer for this env's own project ([timer-cli.md](timer-cli.md)) |
| `kc timer list [--output=json]` | this project's timers, each with its next run, last success and last failure |
| `kc timer delete <timer-id>` | delete one of this project's timers |
| `kc catalog [--output=json]` | the deploy-time catalog names for authoring `config.yaml`; a **token-less** read of the controller's open endpoint |
| `kc status` | system health: the worker daemon over loopback `/healthz` **and** the controller (reachable *and* authenticated); both always print, exit 0 iff both pass. The report also names the env's status, with the setup state beside a `running` one ([env-describe.md](env-describe.md#the-status-line-setup-beside-running-d303)), its `mode:` and, when the channel is non-empty, its `issues:` |
| `kc sandbox-hook` | the write-scope PreToolUse hook a sandboxed headless turn registers in its `--settings` value: reads the payload on stdin and the scope from `KUBECODER_SANDBOX_SCOPE`, and exits 2 with the reason, naming the scope, when the target lies outside it |
| `kc cexec <container> [-s \| <cmd>…]` | exec into a sibling container ([cexec.md](cexec.md)) |

`env`, `project` and `timer` are **runnable** category parents: each carries `Args: cobra.NoArgs`
**and** a `RunE` that renders its own help. The pair is load-bearing together, not separately —
cobra's `execute()` returns `flag.ErrHelp` at its `!Runnable()` check *before* it reaches
`ValidateArgs`, so a validator on a parent carrying no `Run`/`RunE` is never consulted. So bare
`kc env`, `kc project` and `kc timer` print that category's help on **stdout** and exit **0**, while
a typo'd
`kc env <unknown>` is a usage rejection like `kc session <unknown>`
([cli-exit-codes.md](cli-exit-codes.md)) — no category parent reports a command that did nothing as
success. Cobra's own `help` and `completion` are materialised on execute and appear in the root
listing.

The six `[--output=json]` rows above share one accepted value set and one rejection
([cli-output-flag.md](cli-output-flag.md)), and their human renders follow the tree's shared column
([cli-output.md](cli-output.md)) and folding ([cli-text-fold.md](cli-text-fold.md)) conventions.

## Which commands leave the pod

This is the split that matters when reading the tree. Most verbs are pure-local or talk to the
worker's own loopback listeners. **Ten dial the controller's surface ①** through
`internal/controllerclient`, each for this env only, as a short-lived client process acting as the
operator:

| Verb | Call | Bearer |
| --- | --- | --- |
| `env restart` | `POST /environments/{envId}/restart` | the env self-action token |
| `env stop` | `POST /environments/{envId}/stop` | the env self-action token |
| `env rename` | `POST /environments/{envId}/rename` | the env self-action token |
| `env check` | `POST /environments/{envId}/manifest-check` | the env self-action token |
| `env describe` | `GET /environments/{envId}` | the env self-action token |
| `status` | `GET /environments/{envId}` | the env self-action token |
| `timer create` | `POST /environments/{envId}/timers` | the env self-action token |
| `timer list` | `GET /environments/{envId}/timers` | the env self-action token |
| `timer delete` | `DELETE /environments/{envId}/timers/{timerId}` | the env self-action token |
| `catalog` | `GET /catalog` | **none** — the endpoint is open, so `catalog` works in a pod whose self-action token is unset |

The **daemon** still originates no controller call — nothing in the serve path imports that package.
The rule is about the server surface, not the binary: there is no worker→controller *server* surface,
while the binary's CLI modes may self-serve over surface ① (D101/D102). See
[wire-surfaces.md](../../docs/architecture/wire-surfaces.md).

`kc cexec` dials the target sidecar's in-pod exec socket ([cexec.md](cexec.md)), and the session
verbs dial the worker's own localhost sub-path
([api/localhost-subpath.md](api/localhost-subpath.md)).

## Help

Bare `kc`, `kc help`, `kc --help` and `kc -h` print the help page to **stdout** and exit **0**. `kc
<command> --help` prints that command's usage the same way. The `worker` invocation has no help at all.

Every help render ends with the **manual footer** — a `Full manual:` line carrying the manual's own
address. There is no `kc man` subcommand; the footer is the whole pointer. The address is **not the
binary's to know**: the controller stamps it on the dev container as `KUBECODER_MANUAL_URL`
([config-input.md](config-input.md)), and `internal/manual` renders the line from whatever the pod
carries. A pod that carries none renders help with **no footer at all**: the line is omitted rather
than printed pointing nowhere, so `kc` keeps working in a pod that was composed while KubeCoder had no
address.

The line has **three renderers**, because three help engines run across the binary's user-facing modes
([binary-modes.md](binary-modes.md)) and none may drift from the others:

- **the cobra tree** — the footer extends cobra's default *usage* template on the root. Cobra resolves
  an unset template by walking up to the parent and every help render ends with the usage string, so
  that one line puts the footer on every command's help **and** on the usage block printed on a usage
  error.
- **cexec's grammar** — `kc cexec -h` and the bare `cexec` symlink never reach cobra
  (`DisableFlagParsing`), so the grammar's help path appends the same footer itself. It is appended,
  never baked into the usage text: cobra renders that text as the command's `Long`, so a footer inside
  it would print twice under `kc help cexec`.
- **the `kaniko` client** — no part of this tree, reached only through its own argv[0] symlink, so its
  `-h` never meets cobra either and the client appends the footer to its own usage
  ([image-builder-client.md](image-builder-client.md)).

The cobra tree and the `kaniko` client read the address from the **process** environment; `cexec`
takes it from the ambient-environment map it is already handed
([cexec-env-mirror.md](cexec-env-mirror.md)) rather than reading the environment itself, so its whole
help path stays drivable from an injected environment.

## Shell completion (D195)

Cobra writes the script — `kc completion bash|zsh|fish|powershell` — and the operator sources it from
their shell rc, `source <(kc completion bash)`. Nothing else is wired: the generated bash script
registers with `complete -o default -F __start_kc kc`, naming the literal `kc`, which is both the
root's hardcoded `Use` and the symlink name on PATH. A TAB press re-invokes the name the operator
typed, so the request arrives through that symlink and lands on the cobra arm like any other `kc`
invocation ([binary-modes.md](binary-modes.md)). The bare `cexec` symlink short-circuits before cobra
and so completes nothing at all; `kc cexec` is the completing route to the same grammar.

Past the command and flag **names** cobra completes from the tree itself, five targets register
candidates of their own (`cmd/worker/completion.go`):

| Target | Candidates | Read from |
| --- | --- | --- |
| the name positional at `session attach`/`send`/`interrupt`/`status`/`end` | the sessions that verb can act on | the daemon's loopback session list ([api/localhost-subpath.md](api/localhost-subpath.md)) |
| `kc cexec`'s first positional | this pod's tool sidecars | the activation map ([cexec-tool-activation.md](cexec-tool-activation.md)) |
| `--project` at `setup`/`build`/`test`/`lint` | the manifest's component names | `.kubecoder/project.yaml` ([project.md](project.md)) |
| the component positionals at `setup`/`build`/`test`/`lint` | the manifest's component names not yet given as positionals | `.kubecoder/project.yaml` ([project.md](project.md)) |
| `--output` at its six carriers | `human`, `json` | the constants the validator accepts ([cli-output-flag.md](cli-output-flag.md)) |

**Nothing off-pod is dialled, under any deadline.** A TAB press sits on the operator's keystroke path,
so `internal/controllerclient` appears on no completion path, however cheap a given endpoint looks.
The one target that touches the network at all reads the **same pod's** loopback surface — a
compile-time address, unauthenticated, needing neither a config load nor the self-action token — and
it declines the shared client's 10 s total for its own **300 ms** bound: the daemon is same-pod, so a
slow answer is itself a failure rather than something to wait out, and the alternative is a hung
shell. The other four read a local file or nothing at all.

**A failed lookup is silent.** An unreachable daemon, a timeout, a non-200, a missing activation file,
an unparseable manifest — each yields no candidates, nothing on any stream, and the `Default`
directive, so the shell keeps its own filename completion. There is nowhere on a completion stream to
report an error *to*; a diagnostic would be pasted into the operator's command line. A **successful**
read returns `NoFileComp` even when the filtered list comes back empty, a filename being no answer
there either. Nothing is cached between presses.

Three shapes are each target's own:

- **Session candidates filter on `Mode`, never `State`.** `attach` offers interactive sessions only —
  its liveness check is tmux-only, so a headless name could never attach — `send` and `interrupt`
  headless only, mirroring their own rejection of an interactive target, and `status` and `end` both
  kinds. A **non-running** interactive session is still offered at `attach`, whose poll exists
  precisely for a session that is coming back ([sessions/attach.md](sessions/attach.md)); it is the
  tree's **only** labelled candidate, carrying `stopped - attach waits up to 10s for it to come back`
  in cobra's `name\tdescription` form so the poll cost is visible before the name is chosen.
- **`kc cexec`'s list is a hint, not the reachability contract.** It offers the activation map's
  socket-carrying entries — a name `cexec` will not run is a name it offers nowhere — and that map
  is where reachability is decided ([cexec.md](cexec.md)) — but completion never becomes
  validation: `cexec` declares no `ValidArgs`, and a name it did not offer reaches the grammar exactly
  as it did before. The function also counts its own positionals, `DisableFlagParsing` leaving the
  argv unstripped, and offers containers for the first one only.
- **`--project` completes the comma-list form as well as the single value.** Cobra hands a flag's
  function the whole untokenised word and the generated script then prefix-matches the returned
  candidates against that same word — so each candidate repeats the commas already typed, and a name
  already in the word is not offered again.
