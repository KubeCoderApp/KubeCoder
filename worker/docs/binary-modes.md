# Binary modes

The worker is a single binary with several invocation modes. `dispatch` (`cmd/worker/main.go`)
classifies `os.Args` into a mode; `main` acts on the result. Every non-serve mode is a short-lived
**foreground CLI** process that exits its own code — none is part of the worker server's lifecycle,
and none adds a worker→controller surface (they dial the localhost sub-path or the Kubernetes API
server, never the controller; D002).

## The modes

| Invocation | Mode | What it does |
| --- | --- | --- |
| (no/unknown subcommand) | serve | the worker server (see [startup-and-lifecycle.md](startup-and-lifecycle.md)) |
| `worker reconnect` | reconnect | the interactive session picker ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `worker start-session` | start-session | start a fresh session and attach ([sessions/connect-cli.md](sessions/connect-cli.md)) |
| `worker attach <name>` | attach | non-interactive attach to a named live session ([sessions/attach.md](sessions/attach.md)) |
| `worker cexec <container> <cmd…>` | cexec | exec into a sibling container ([cexec.md](cexec.md)) |

`dispatch` is pure (including the post-classification arg offset) so it is unit-tested directly. The
arg-bearing modes (`attach`, `cexec`) take their args after the subcommand token; the symlink form
below takes them after `argv[0]`.

## The cexec symlink form

`cexec` is also reached without the `worker` prefix: `dispatch` checks `filepath.Base(argv[0])`
**first**, so when the binary is invoked through a `cexec` symlink (on the dev container's PATH) the
container is the first arg after `argv[0]`. This is how the operator runs `cexec esp-idf idf.py
build` ergonomically; the `worker cexec …` subcommand form is the same code.

## Packaging

The worker ships as a **single static Go binary** (`CGO_ENABLED=0`, D068) — there is no `/opt/kc`
bundle or interpreter to distribute. The controller copies it into the env pod's shared volume at
`/opt/kubecoder-worker/worker`; the embedded VS Code extension materialises beside it at
`/opt/kubecoder-worker/extension.vsix` (see [vscode-extension.md](vscode-extension.md)). The dev
container *image* it runs inside is built separately (in the DockerImages repo); the worker only
relies on `git`, `tmux`, `jq`, and the VS Code `code` CLI being present.

## No VS Code tasks

The worker delivers **no** VS Code `tasks.json` into operator trees (D073). VS Code ignores
user/global tasks over a Remote connection, and injecting `.vscode/tasks.json` into an operator's
`/work/<repo>` checkout risks churn and accidental commits. The connect/attach entrypoints above are
the operator- and extension-invocable surface instead; session reopening is done by the installed
extension (see [vscode-extension.md](vscode-extension.md)), not a tasks file.
