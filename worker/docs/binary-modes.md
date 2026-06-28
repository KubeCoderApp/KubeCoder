# Binary modes

The worker is a single binary with a **cobra** command tree built by `newRootCmd` (`cmd/worker/cli.go`);
`main` (`cmd/worker/main.go`) executes it and maps the result to a process exit code. Bare `worker`
prints help — it does **not** serve. Every non-serve command is a short-lived **foreground CLI**
process that exits its own code: none is part of the worker server's lifecycle, and none adds a
worker→controller surface (they dial the localhost sub-path or the Kubernetes API server, never the
controller; D002).

## The command taxonomy

Commands follow a simple rule: an action verb that takes arguments or composes lives under a
**category**; a small, vetted set of verbs sits at the top level. The tree:

| Command | What it does |
| --- | --- |
| `worker serve` | the worker server (see [startup-and-lifecycle.md](startup-and-lifecycle.md)) |
| `worker session` (bare) | the smart default — create / open / picker, scoped to the cwd ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `worker session reconnect` | the interactive session picker ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `worker session create` | start a fresh session ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `worker session attach <name>` | non-interactive attach to a named live session ([sessions/attach.md](sessions/attach.md)) |
| `worker env` | per-env operations — a category parent; `env sync` is its first member (a later slice adds `env rename`) |
| `worker env sync [--mode <m>]` | reconcile this pod's own env via the controller's sync API (the in-pod self-action; D101) |
| `worker cexec <container> <cmd…>` | exec into a sibling container ([cexec.md](cexec.md)) |
| `worker help` / `worker <cmd> --help` | cobra's built-in help |

`serve` and `cexec` are the two vetted top-level verbs; `session` and `env` are categories. New
per-env or per-session verbs are added as one-row registrations under their category, not as fresh
top-level names.

## Help model

- Bare `worker`, `worker help`, `worker --help`, and `worker -h` print the help page (the full
  top-level command listing) to **stdout** and exit **0**. Bare `worker` never serves.
- `worker <command> --help` prints that command's usage to stdout and exits 0 — including
  `worker session --help` (which lists `create`/`reconnect`/`attach`) and the bare-category
  `worker env`.
- An unrecognised command (`worker bogus`, or a stray `worker session bogus`) prints an error to
  **stderr** and exits with the usage code **2** — it never silently starts the service.

## Exit-code convention

A single `exit` seam (`var exit = os.Exit`, overridable in tests) routes every exit:

- **0** — success, including bare `worker` and any help render.
- **2** — a usage error: an unknown command, a bad flag, or an `Args`-validator failure. These are
  the only paths that reach `main` through cobra's `Execute()` error.
- **1** — a generic runtime failure. A `serve` runtime failure stays at **1** (it is surfaced
  directly from the command's `RunE`, never collapsed into the usage path).
- The connect/exec commands surface their **own** integer codes directly from `RunE`:
  `session attach` → 3 (never live) / 2 (wrong positional count) / 1 (attach failure);
  `cexec` → 125 (transport) / 255 (setup or usage) / the remote exit code verbatim;
  `env sync` → 0 (success) / 3 (a `409` controller refusal — both env-not-running and a safe-sync
  restart-required) / 4 (a `403` authorization refusal) / 5 (controller unreachable / transport
  failure) / 2 (a bad flag or an invalid `--mode` value, raised in the cli layer before any call) /
  1 (any other controller status — `401`/`404`/`422`/`500` — or the missing-precondition case where
  `KUBECODER_ENV_TOKEN` / `KUBECODER_CONTROLLER_URL` is unset).

Because each action command exits its own code from inside `RunE`, only cobra's usage/resolution
errors reach `main`'s exit-2 path, and only a help render reaches its exit-0 path — a serve failure
or a command-specific code can never collapse into the generic usage code.

## The cexec symlink form

`cexec` is also reached without the `worker` prefix: `main` checks `filepath.Base(os.Args[0])`
(`isCexecSymlink`) **before** building or executing cobra, so when the binary is invoked through a
`cexec` symlink (on the dev container's PATH) the container is the first arg after `argv[0]`
(`os.Args[1:]`, passed verbatim to `cexec.Run`). This is how the operator runs `cexec esp-idf idf.py
build` ergonomically; the `worker cexec …` subcommand form is the same code. The `cexec` command
sets `DisableFlagParsing`, so pflag never reinterprets the post-container argv — `internal/cexec`'s
grammar remains the sole parser (see [cexec.md](cexec.md)).

## Packaging

The worker ships as a **single static Go binary** (`CGO_ENABLED=0`, D068) inside a self-contained
`scratch` image laid out `bin/worker` + `bin/cexec` (a baked relative symlink) +
`share/extension.vsix` — there is no `/opt/kc` bundle or interpreter to distribute. The image is
mounted into the env pod as a read-only ImageVolume at `/opt/kubecoder` (D121, never run as a
container, so no ENTRYPOINT); the controller launches `/opt/kubecoder/bin/worker` from the
kube-coder-dev main container with `/opt/kubecoder/bin` on PATH. The session-restore extension
ships as the image file `share/extension.vsix`, which the worker locates relative to its own
executable (the sibling `../share/extension.vsix`) and installs read-only — no runtime write (see
[vscode-extension.md](vscode-extension.md)). The dev container *image* it runs inside is built
separately (in the DockerImages repo); the worker only relies on `git`, `tmux`, `jq`, and the VS
Code `code` CLI being present.

## No VS Code tasks

The worker delivers **no** VS Code `tasks.json` into operator trees (D073). VS Code ignores
user/global tasks over a Remote connection, and injecting `.vscode/tasks.json` into an operator's
`/work/<repo>` checkout risks churn and accidental commits. The connect/attach commands above are
the operator- and extension-invocable surface instead; session reopening is done by the installed
extension (see [vscode-extension.md](vscode-extension.md)), not a tasks file.
