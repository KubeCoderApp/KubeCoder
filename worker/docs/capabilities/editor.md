# The web editor capability (D310)

The worker runs VS Code's own web server, `code serve-web`, in every environment from its pod's
start, and publishes it on the pod's address through a gate of its own that admits only the
environment's editor token. `capability.Editor` (`internal/capability/editor.go`) supervises the
editor and reports its state; the gate is `internal/capability/editorgate.go`. The wire — `/status`'s
`editor` entry, the gate's check and refusals, the token and its route — is
[worker-api.md](../../../docs/api/worker-api.md#capability-editor); the controller's read of it and
its token route are [controller-api.md](../../../docs/api/controller-api.md#web-editor-per-environment).

## Always on, never a gate

There is no switch at any level — no deployment block, no manifest key, no start or stop route — so
a client of the controller finds the editor answering in every environment of every deployment
without asking for it. Like sshd it is **not a setup step and never gates `/readyz`**: an env whose
editor is down is still Ready, and the controller reports the fault as a warning
([issues-channel.md](../../../controller/docs/state/issues-channel.md)). Its supervisor runs on its
own goroutine, started after the pod-start prune, so no release is pruned from under it
([vscode-server-stores.md](../vscode-server-stores.md)).

## Where it listens, and why a socket

`serve-web` listens on `cfg.EditorSocket`, `/run/kubecoder/editor.sock`, with VS Code's own
connection token off, and on no TCP port. A tokenless editor is a terminal as the environment's user
for whoever can reach it, so where it listens decides who that is. On a loopback port that would be
every co-pod container — the catalog's third-party service sidecars, the image builder and Samba
among them. `/run/kubecoder` is mounted on the dev container and, read-only, on the tool and toolchain
sidecars alone, which already hold the environment's home and tokens
([pod-internal-trust.md](../../../docs/platform/pod-internal-trust.md#the-web-editor)); a read-only
mount still lets a process connect to a socket in it.

Once a request has started a server, `serve-web` runs it on a second socket of its own,
`/tmp/code-<uuid>`, also without a token. The shared `/tmp` reaches the same containers as
`/run/kubecoder`, so the second socket widens nothing. Every other way to the editor goes through the
gate.

## The gate

`newEditorGate` is an `httputil.ReverseProxy` in front of the socket, served on `0.0.0.0` at
`config.DefaultEditorGatePort`, `44558`, beside the worker's own ports; the env's Service does not
publish it.

- **The check.** A request passes only with exactly one `X-Editor-Token` equal to the token, compared
  in constant time; anything else, a WebSocket's upgrade included, is refused with `401`
  `editor-token-refused` problem+json. VS Code answers nothing in problem+json, so a caller tells the
  refusal from any answer of the editor's.
- **What passes is what was sent.** The proxy strips `Forwarded` and `X-Forwarded-*` before
  `Rewrite` runs and drops query parameters it cannot parse, so the gate puts back the raw query and
  whatever forwarding headers the caller sent, and adds none of its own: VS Code builds its absolute
  addresses from `X-Forwarded-Host`, or else `Host`. The token header is taken off. The transport dials the socket with compression disabled,
  so the gate adds no `Accept-Encoding` and decompresses no answer.
- **WebSockets are held.** `net/http` clears a hijacked connection's deadlines, so the gate's only
  timeout is `ReadHeaderTimeout` (30 s) and a WebSocket lasts as long as either end keeps it.
- **A socket that does not answer** while the gate is bound is `502` `editor-unreachable`.
- **Nothing of the token is logged** — a refusal logs the remote address and the path, never the
  header's value.

The gate is **not** one of the daemon's three listeners
([startup-and-lifecycle.md](../startup-and-lifecycle.md#the-three-listeners)): an error there is
fatal to the daemon, and the gate belongs to one run of the editor instead. Each run binds it before
starting the editor and closes its server and listener once the editor has exited, so the port is
free for the next run's bind and the gate stands exactly while the editor can be `running`. A taken
port starts no editor: the run reads `failed` and retries on the backoff. Between an exit and the
next start nothing listens on the port.

## The token

`ensureEditorToken` reads `~/.vscode-cli-data/kubecoder-editor-token` (`cfg.EditorTokenPath()`), or
makes it when absent: 32 random bytes, hex-encoded, written `0600` under a temporary name and renamed
into place, so a crash never leaves a part-written token. An empty file is an error, not a token.
The file sits in the per-env CLI data overlay
([home-and-overlays.md](../../../controller/docs/kubernetes/home-and-overlays.md)), so there is one
token per environment: stops, starts, restarts and new releases keep it, and the next start after a
Reset, which empties the overlay, makes a new one. With no CLI data dir set the path is empty and
the run fails rather than keep the token in the shared home.

The token is on no command line and in no environment the editor gets. Every container that mounts
the overlay can read the file — the dev container and the tool and toolchain sidecars, the same set
that reaches the socket. The supervisor holds the token its last run read, and `Editor.Token()`
serves it on surface ③'s `GET /capabilities/editor/token`, `409 capability-unavailable` until a run
has read or made one. The controller reads it there on every call of its own operator-only route and
keeps no copy ([worker-client.md](../../../controller/docs/surfaces/worker-client.md)).

## Supervision

`Run` repeats one run for the pod's life — token, gate, stale socket removed, `serve-web` started
(`starting`), its socket answering (`running`), its exit, the reap, `failed` — and sleeps between
runs on sshd's backoff: 1 s, doubling to 30 s, reset by a run whose socket answered.

- **The stale socket.** `serve-web` will not listen over a socket file an earlier run left, even with
  nothing holding it, and `/run/kubecoder` outlives both the editor's exits and a restart of the dev
  container, so each run removes the file first.
- **The answer.** `running` means the socket accepted a connection, which the supervisor closes with
  nothing sent. Any HTTP request to a fresh `serve-web` starts the server's download, so a probe that
  spoke HTTP would download a release in every environment, where one nobody opens downloads none.
- **The process group.** The server a first request starts stays in `serve-web`'s process group and
  outlives it, reparented when `serve-web` exits. So the editor starts in a group of its own, and
  once it has exited `Reap` sends the group SIGTERM, then SIGKILL after `editorReapGrace` (5 s). A
  reaped server leaves its `/tmp/code-<uuid>` file behind; the worker does not remove it, because the
  tunnel's CLI makes `/tmp/code-*` sockets too.
- **One status writer.** Every transition goes through `set`, which fires the `status-changed` poke
  ([../api/notifications.md](../api/notifications.md)). The editor's output is drained into the
  worker log a line at a time.

## What it starts

`editorArgs` composes `serve-web --socket-path <socket> --without-connection-token
--accept-server-license-terms --server-base-path /code/<env id> --disable-telemetry`, then what a
frame that names no folder opens:

- **The base path** names the env by its id, never its display name, so a rename moves nothing. The
  controller derives the same path for its read (`naming.editor_base_path`).
- **The default folder** is the launch folder, or `--default-workspace` with the one
  `.code-workspace` file at its top level — the tunnel deep link's rule (`deepLinkPath`) as a path on
  disk, applied at each start (`editorLaunch`).
- **No `--server-data-dir`**, so the server keeps its data, its extensions included, in
  `~/.vscode-server` beside Remote-SSH's — the folder the extension installer writes
  ([vscode-extension.md](../vscode-extension.md)). **No `--cli-data-dir`**: the CLI data dir rides
  the environment.
- **The environment** is `cliEnv`, the tunnel's: the worker's own plus the per-pod CLI data dir, so
  the editor's terminals, tasks and extensions get the toolchain `PATH`, `GH_TOKEN` and `KUBECODER_*`.

KubeCoder pins no server release and the image ships none: `serve-web` downloads one into
`~/.vscode-cli-data/serve-web/<commit>/` on the first request it gets, so an environment nobody
opens downloads nothing. The pod-start prune bounds that folder
([vscode-server-stores.md](../vscode-server-stores.md)).
