# Exit codes and rejection shapes

A single seam routes every `kc` exit: `var exit = os.Exit`, overridable in tests. Each action command
calls it from inside its own `RunE` and then returns `nil`, so only cobra's usage and resolution
errors reach `dispatch`'s exit-2 path and only a help render reaches its exit-0 path. A daemon failure
or a command-specific code can never collapse into the generic usage code.

## No rejection is ever silent

**No command in the tree silences cobra** — there is no `SilenceErrors` or `SilenceUsage` anywhere. So
every rejection cobra raises prints its own diagnostic to stderr and exits **2**: it never silently
starts something, and never exits with zero bytes of output. An in-pod agent that gets a bare exit code
has no way to correct itself, so the diagnostic is the contract.

Cobra has two rejection shapes and both are in use:

- a **resolved command** (`kc session status` with no name, `kc project list --project x`, a stray
  `kc session bogus` or `kc env bogus`) prints the `Error: …` line **plus the full usage block** —
  self-correcting, because the flags and arguments it does accept are right there;
- a **root-level unknown command** (`kc bogus`) prints the `Error: …` line plus a
  `Run 'kc --help' for usage.` pointer and no usage block. Cobra rejects it during resolution, before
  execution — a different branch, deliberately not aligned to the other shape.

Both halves land on **stderr**, including the usage block: cobra writes it through the root's out
writer, and production binds no writer on the root, so it falls back to `os.Stderr`. That is also why
production must never `SetOut` the root — the same field carries every **help** render, which must
keep going to stdout.

A handful of exit-2 rejections are raised by the command itself rather than cobra: an unrecognised
`--output` **value** at any of its six carriers
([cli-output-flag.md](cli-output-flag.md)), `create-headless`'s two `-e/--env` refusals — a malformed token and
a NAME under the reserved `KUBECODER_` prefix, each with its own reason on the one message line
([sessions/headless-cli.md](sessions/headless-cli.md)) — `kc project`'s unknown
component, and `session attach`'s wrong positional count. A bad flag *value* is
a rejection exactly as a bad flag *name* is; only who raises it differs. Those print their own
one-line message and
**no** usage block, because their `RunE` exits through the seam and returns nil. `session attach`
manages it by carrying **no cobra `Args` validator at all**, so the check is its own.

## The shared codes

| Code | Meaning |
| --- | --- |
| 0 | success, including bare `kc`, any help render, and a clean daemon return |
| 1 | a generic runtime failure — including the daemon's `run()` failure, raised directly in the dispatch arm |
| 2 | a usage error, from cobra or self-raised as above |

## Per-command codes

Commands that talk to the controller share a shape: **3** a refusal, **4** an authorization refusal,
**5** unreachable, **1** anything else including a missing precondition (an unset self-action token,
controller URL or env id).

They share their **words** too (`internal/cliproblem`), so a controller refusal reads the same
whichever verb met it: the problem's **`title`, then its `detail` on its own line(s)** — a refused
restart carries the whole composition error, which is what the dev fixes the file from — then
whatever its **extension members** carry that the prose does not. Two refusals need that third part.
The at-cap `admission-blocked` passes no `detail` at all, so its whole substance is `node`,
`runningEnvironments` and `maxEnvironments`, rendered as `Node <node> is at capacity
(<running>/<cap>).`, the wording the bot's card already uses — `(9/8, 1 on a timer overflow slot)`,
or `N on timer overflow slots`, while its `overflowEnvironments` is above 0, then `, +N exempt`
while its `exemptEnvironments` is: `(5/5, +2 exempt)`, `(9/8, 1 on a timer overflow slot, +2
exempt)`. The other `admission-blocked` — a node carrying no cap entry — does pass a detail and only
`node`, and renders through that detail. A request model's `validation-error` carries the generic
title *request validation failed* and no detail, so its `errors` list is rendered one `<field>:
<msg>` line per failing field, the field named from its `loc` past the request part (`body`,
`query`, …) it sits in.

The summary line has three arms, in the order that explains a failure: the controller's own
**`title`**; else the **error that made the answer unreadable** (*the controller's answer could not
be read: `<err>`*); else the bare **status** (*the controller answered `<N>`*). The status arm is
gated on a non-2xx **at the seam**, so no caller can offer a success code as a failure's
explanation — a `200` whose body will not decode is explained by the decode error. The status stays
the last resort in any case, reached only by an answer that carried no problem document at all.

**Whether an answer carried one is decided by its media type**, `application/problem+json`,
parameters included so a `charset` still counts. An `application/json` body that merely has a
`detail` key — FastAPI's own `{"detail": "Not Found"}` for a path the controller's router refuses
before any handler runs ([errors.md](../../controller/docs/architecture/errors.md)) — is not curated
prose and never lands in the slot reserved for it; that answer reads as *the controller answered
404*.

`kc status` places the same pieces differently, its report being a table rather than a lead line:
the title goes in the `controller:` row and the detail is indented beneath it, as the `issues:`
block indents its own.

**A `503` with no problem document is unreachable, not a refusal (D212).** The status alone does not
say which of two things happened, so that media-type signal is what tells them apart. A `503`
**carrying** a problem document is a refusal the controller composed — `secret-catalog-unavailable`
and `environment-unreadable` are the two it raises
([errors.md](../../controller/docs/architecture/errors.md#the-catalog)) — and keeps whatever class
the verb that met it already gives a refusal. A `503` carrying **none** came from in front of the
controller: an ingress answering while it rolls, with nothing behind it to consider the request.
That is a transport failure wearing a status code, so all ten controller-talking verbs classify it
as **unreachable** and give the same cause under their own leads — *a bare 503 with no problem
document — nothing considered the request* — and the seven that have a `5` arm exit **5** for it.

- **`env restart`** and **`env stop`** — one mapping, shared (`internal/lifecyclecli`): 3 a refusal,
  folding every refusal the two routes can answer (`409` not-running and `admission-blocked`, `422`
  a configuration the controller refused or one gone from the checkout, a documented `503`
  unreadable catalog) / 4 a `403` / 5 unreachable — a transport failure or a document-less `503` /
  1 a missing precondition or any other status. Both carry no flag and `cobra.NoArgs`, so a stray
  token is a cobra usage 2 before the seam.
- **`env check`** — the same map, through `lifecyclecli.Failure`, led by `check`: 0 the file composes
  / 3 a refusal (a `422` composition refusal, a documented `503` unreadable catalog) / 4 a `403` / 5
  unreachable / 1 a missing precondition, a file it cannot read, a file it cannot place in a
  repository — no git checkout, or an `origin` naming no `owner/Name` — or any other status. The two
  file cases are **1**, not 3, and send nothing: 3 stays the controller's refusal, so a script reads
  3 as "does not compose". `cobra.ExactArgs(1)` makes a missing or extra path a cobra usage 2.
- **`timer create`**, **`timer list`** and **`timer delete`** — the same map, through
  `lifecyclecli.Failure` ([timer-cli.md](timer-cli.md)): 3 a refusal (a `422` from the controller's
  timer rules, the `409` of an unreadable timer store, a documented `503`) / 4 a `403` / 5
  unreachable / 1 a missing precondition, an unreadable prompt, or any other status — a `404` for a
  timer id that names none of this project's timers included. Cobra's 2 covers `create`'s missing
  `--title` or `--prompt-file`, anything but exactly one of `--at` and `--cron`, and `delete`'s
  wrong positional count; `list`'s bad `--output` value is its own 2.
- **`env rename`** — 3 a refusal, folding **both** `422` invalid-name and `409` conflict/deleting / 4 a
  `403` / 5 unreachable — a transport failure or a document-less `503` / 2 the wrong positional
  count / 1 any other status, a *documented* `503` included — neither of the two the controller
  raises rides a rename: one comes off a restart's composition, the other off the single-env read.
  Which of the two the refusal was is in the problem it prints, not in the exit code — the controller
  has already told them apart, so the command quotes it rather than guessing between them. Exit 0
  covers both "renamed and observed" and "renamed, propagation unobserved" — the wait timing out is
  not a failure.
- **`env describe`**, **`catalog`**, **`status`** — 0 / 1 / 2 only. They classify a document-less
  `503` as unreachable like the rest and say so in their text, but none has a `5` arm, so it stays
  exit 1. `status` exits 0 iff **both** health checks pass; both always run and print, so
  "worker down", "controller unreachable" and
  "controller reachable but not authenticated" are distinguishable in the *text* while the code stays
  the scriptable 0-iff-healthy signal. The env facts a successful self-read adds to that report —
  the name and phase, the `mode:` line, the `issues:` block — are **facts it carries, not a third
  check**: an environment in [recovery mode](../../controller/docs/lifecycle/recovery-mode.md) whose
  two connections are healthy still exits 0.

Local commands:

- **`kc project`** execution verbs — 0 the selected components succeeded (a `setup` that ran nothing
  included) / 1 a non-zero statement (`setup`/`build` stop at the first, `test`/`lint` run every one
  and still exit 1) or an absent/malformed `.kubecoder/project.yaml` / 2 a bad flag or an unknown
  component, positional or `--project`, both raised before any statement runs / **3** `build`, `test`
  or `lint` ran no statement, every selected component skipping — not done, and not a failure.
  `kc project info` is the exception that reports an **absent** manifest as exit 0.
- **`kc session list`** — 0 the list rendered, an empty list included / 1 the call failed / 2 a stray
  positional, a bad flag, or an unrecognised `--output` value.
- **`session attach`** — 0 / 2 wrong positional count / 3 the session is not live / 1 attach failure.
- **The headless drive verbs** (`create-headless`/`send`/`interrupt`/`status`/`end`) share one map —
  0 / 1 / 2 / **3** (`send` only) the session is busy with an in-flight turn, "retry later" / **4** the
  named session cannot serve this op / **130** (`send` only) killed by SIGINT/SIGTERM after firing an
  interrupt, so a killed send never strands the turn. Two asymmetries are deliberate: `status` returns
  4 for an unknown name even though it is cross-kind, while `end` is idempotent and returns **0** for
  one.
- **`cexec`** — the remote command's code passes through **verbatim**, and a signal-killed remote
  command reports 128+N the way a shell does; **1** when the daemon could not *start* the command (a
  working directory that does not exist in the target, a container image carrying no `bash`) — a
  remote failure, not a `cexec` one; 125 an exec-socket transport failure (with one of two
  distinguishing stderr lines, a tool never reached or a connection lost under a running command —
  [cexec.md](cexec.md#how-it-reaches-the-sibling)); 255 a cexec setup or usage error, including a tool this environment does not have, an
  activation channel it cannot read, an unresolvable declared activation wrapper, a
  `KUBECODER_SANDBOX_SCOPE` that does not parse, and a request the daemon refuses — a write-scope box
  the target cannot build among them, the command then never having run
  ([exec-socket.md](exec-socket.md#a-request-can-carry-a-write-scope));
  128+N when a terminating signal is caught locally. A leading `-h` prints usage to stdout and exits
  0. The generic cobra usage code
  **2 is unreachable through `cexec`**: it sets `DisableFlagParsing` and carries no `Args` validator,
  so cobra parses nothing after the verb and the grammar is the sole parser and sole reporter of a bad
  invocation — in both the `kc cexec …` and the bare-symlink form.
- **`kc sandbox-hook`** — the `PreToolUse` hook contract's, not the tree's: **0** the file-tool call
  may run, **2** it is refused with the reason on stderr, **1** a hook error the call runs past
  ([sandbox.md](sandbox.md#the-write-scope-hook)). Cobra's usage rejection is also 2, so it reads as a
  refusal; the registration passes no argument.
- **`kaniko`** — the same taxonomy, over the same transport
  ([image-builder-client.md](image-builder-client.md)): the executor's own code passes through
  verbatim and 128+N when a signal killed it; **1** when the builder could not start the executor;
  125 a transport
  failure; 255 the client's own setup and usage errors — a refused output-file flag, a dockerfile it
  could not resolve inside the context, an environment with no image builder, a builder that is not
  accepting connections, the queue timeout, and a context that could not be sent. A build that ended
  before the context finished crossing reports **the build's** status, not a client error. `-h`
  prints the client's own usage to stdout and exits 0; cobra's 2 is unreachable here too, since the
  symlink arm is checked before the tree is built.
