# The web editor

Every environment runs VS Code's own server for the browser from the moment its pod starts. It is
there for a program that shows VS Code in a web page, not for you to open directly: no button in
Telegram, no `kc` command and nothing in the desktop extension opens it, and nothing in
`.kubecoder/config.yaml` or in your deployment's configuration turns it on or off. A stopped
environment has none.

## Who can reach it

- **Only from inside the cluster.** It answers on the environment's pod address, on port `44558`,
  and nowhere else: the environment's hostname, its file share and KubeCoder's own address do not
  lead to it.
- **Only with the environment's editor token.** Every request, and the opening of every WebSocket,
  carries the token in an `X-Editor-Token` header. Without it, or with the wrong one, the answer is
  `401` with an `application/problem+json` body of type `editor-token-refused` — something VS Code
  itself never answers. While the editor is restarting, the answer is `502` of type
  `editor-unreachable`, or no connection at all.
- **The token comes from KubeCoder's API**: `GET /environments/{envId}/editor/token`, called with a
  client credential of the controller's own. The environment's own credential — the one `kc` and the
  extension inside the environment use — is refused it.

The same API's read of the environment, `GET /environments/{envId}`, says where the editor is, under
`capabilities.editor`: its `state` (`starting`, `running`, `failed`, or `none` where there is no
editor to report on, a stopped environment's case), its `address` on the pod, the `basePath` it
serves under — `/code/<env-id>`, which a rename does not change — and the folder it `opens`.

## What it opens

A page that names no folder opens the environment's launch folder under `/work` — or, where exactly
one `.code-workspace` file sits at that folder's top level, that workspace. It is the same rule the
[tunnel](tunnel.md) and [Remote-SSH](ssh.md) links follow. Its terminals run inside the environment
as the environment's own user, with the environment's variables.

## The first open downloads VS Code

KubeCoder ships no copy of VS Code's server and pins no version of it. The first open in an
environment downloads VS Code's latest server into it, and until that finishes every page answers
with VS Code's own downloading notice. An environment nobody opens downloads nothing.

What is downloaded stays in the environment across stops and restarts. Each start keeps at most
three releases — the two most recently downloaded and the one VS Code last used — and deletes the
rest ([what survives](persistence.md#per-environment-the-persistent-overlays)).

**KubeCoder's VS Code extension is installed into it** the same way it is into a Remote-SSH server:
once per pod start, by the environment itself. In a new or reset environment the first download
comes first and the extension follows within about 30 seconds; a page loaded before that may not
have it until it is reloaded. With the extension in place, an open editor page counts as the
environment being in use, as a VS Code window does.

## What a Reset does

The token, the downloaded server and the installed extension all live in the environment's own
storage. A Stop, a Start and a restart keep them. A [Reset](lifecycle.md#reset) clears them: the next
start makes a **new token**, so the old one opens nothing, and the next open downloads the server
again.

## When it is down

If the editor stops, the environment restarts it on its own, after a second the first time and
backing off to every 30 seconds while it keeps failing. If it is not answering once the environment
has been up for two minutes, the environment's card carries a
[warning](lifecycle.md#errors-and-warnings): **the environment's web editor is down** — VS Code's
server for the browser is not answering in this environment, and everything else about the
environment is unaffected. Check the environment's logs, then restart the environment. The warning
goes by itself as soon as the editor answers again. The editor never holds an environment back: its
status reads `running` whether the editor answers or not.
