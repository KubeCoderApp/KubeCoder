# Surface ③ — Worker REST API (south, inbound)

**Producer:** the worker agent (one per env pod). **Consumer:** the controller.

The worker is a **smart agent** (D001) with a deliberately **small scope** (D033): set up + launch +
resume Claude, run the code-tunnel on request, supervise the env's `sshd` and its web editor, and end
the HTTPS of its ports where the deployment has no HTTPS proxy. It does **not** clone the repos (the
controller does, D045), **not** manage or report the service sidecars (D029), and **not** archive
Claude history — `~/.claude` lives in the durable shared ZFS home (D061).

Declarative wiring arrives without HTTP, via the
[input contract](#worker-input-contract-mounted) below; this API is only for things
that must happen while the pod runs and return a result.

## Reachability & auth (D004)
- The worker listens on a **dedicated control port** (`44555`, D063) — not in the env LB Service and
  not in the operator-exposed application ports. The controller reaches it on the **pod IP**,
  in-cluster; base URL `http://<pod-ip>:44555`.
- Every request carries `Authorization: Bearer <per-env control token>`, validated against the token
  in the per-env Secret; mismatch/absent → `401`. The token is unique per env and **does not rotate
  per bring-up** — the mint/re-read rule is stated once, under the
  [per-env Secret](#per-env-secret--the-two-tokens--the-checksum-key). Delete removes the
  Secret; stop does not.

No versioning, JSON, problem+json — see [`README.md`](README.md).

---

## Health & status

Both probes are **unauthenticated** — they are kubelet probes and carry no bearer token; every
other route on this surface requires the per-env control token.

### `GET /healthz` — liveness
`200 { "status": "ok" }` once the worker process is up.

### `GET /readyz` — readiness  *(load-bearing — the env-ready signal)*
`200` **iff** the worker's own gating setup has completed; `503` until then. The step list is fixed
and ordered: `github-auth`, `render-claude-md`, `launch-claude` — always attempted — then, **only**
when the input contract carries a `codeTunnel` block, `retain-vscode-server` and `start-tunnel`, the
latter reported `skipped` when `codeTunnel.autoStart` is false. No clone step and no service steps —
the sidecars are native containers with their own probes and reach pod Readiness directly.
```jsonc
// 503 until ready, 200 when ready
{ "ready": false, "phase": "setting-up",     // phase ∈ setting-up | ready | error
  "steps": [
    { "name": "github-auth",          "status": "done" },
    { "name": "render-claude-md",     "status": "done" },
    { "name": "launch-claude",        "status": "in-progress" },
    { "name": "retain-vscode-server", "status": "pending" },   // both tunnel steps are present only
    { "name": "start-tunnel",         "status": "skipped" }    // when the codeTunnel block is present
  ] }
// status ∈ pending | in-progress | done | skipped | failed. A failed step carries an
// "error" string, stops the run, and keeps ready=false permanently (phase → error);
// the steps after it stay pending. `steps` is omitted entirely when the list is empty.
```
The per-env **setup** steps (apt `packages` + the `setup` commands, below) are **not** reported here:
they ride the separate **advisory** `setup` shape on `/status`, the single status surface — there is
no persisted status file (D099). A setup-step failure is **non-fatal**, so it never holds the env
back and leaves this `ReadyzReport` shape and its `status` vocabulary unchanged.

### `GET /status` — detail
```jsonc
{
  "envId": "acme-widgets-a3efb1",
  "phase": "ready",
  "codeTunnel": { "state": "active",         // `inactive` with no `url` on an env whose input carries no `codeTunnel` block
                  "url": "vscode://vscode-remote/tunnel+kubecoder-a3efb1/work/Widgets/Widgets.code-workspace?windowId=_blank" },
  "sshd":       { "state": "running",        // disabled | awaiting-identity | starting | running | failed
                  "opens": "/work/Widgets/Widgets.code-workspace",   // present iff `state` is `running`
                  "certificateNotAfter": "2026-06-23T18:25:10Z" },   // the delivered host certificate's expiry; null when none is in play
  "editor":     { "state": "running",        // starting | running | failed — see the editor capability below
                  "opens": "/work/Widgets/Widgets.code-workspace",                     // present iff `state` is `running`
                  "port": 44558 },                                                     // the gate's port; present iff `state` is `running`
  "https":      { "state": "serving",        // disabled | awaiting-certificate | serving — see the https capability below
                  "certificate": {           // the certificate it holds; present iff `state` is `serving`
                    "host": "acme-widgets-a3efb1.envs.example.com",
                    "notAfter": "2026-06-23T18:25:10Z",
                    "root": "3f9a1c2b5d7e9f0a1b2c3d4e5f60718293a4b5c6" } },
  "sessions": [                               // the env's WHOLE session set, both kinds; key ABSENT when empty
    { "name": "claude", "title": "Reviewing the deploy chart", "state": "running",
      "mode": "interactive", "cwd": "/work/Widgets",
      "lastActivityAt": "2026-06-16T18:40:11Z", "working": true }
  ],
  "setup": {                                  // advisory per-step setup status; absent until the worker writes it
    "overall": "succeeded",                   // running | succeeded | failed — never skipped at the overall level
    "steps": [
      { "name": "apt-update",  "command": "apt-get update",
        "status": "succeeded", "outputTail": "Reading package lists..." },       // status ∈ running | succeeded | failed | skipped
      { "name": "apt-install", "command": "apt-get install -y openjdk-8-jdk",
        "status": "succeeded", "outputTail": "Setting up openjdk-8-jdk ..." },
      { "name": "setup-1", "command": "uv sync",
        "status": "succeeded", "outputTail": "Resolved 42 packages" }
    ]
  },
  "setupFinal": true,                         // is this `setup` the advisory sequence's LAST status?
  "activity": { "inUse": false,               // the environment's use; always present
                "lastUsedAt": "2026-06-16T18:40:11Z" }   // absent when the worker holds no instant
}
```
`sessions` is the env's **whole** Claude session set — the same [session view](#sessions-surface-③)
`GET /sessions` serves, unified across both kinds and in that route's **by-name** order, its
`working` computed when the document is served — so one `/status` pull answers the set and no
second call is owed. The key is **absent** when the set is
empty, under the same `omitempty` rule as `GET /sessions`; read the absent key as `[]`.

No `services` block (D029). The `setup` block is **advisory/observability only**, a separate
vocabulary from the `/readyz` readiness steps whose `failed` is non-blocking. Step **names are
derived, not authored**: `apt-update`, then `apt-install` (`skipped` when `packages` is empty), then
one `project-setup-<repoDir>` per `repoDirs` checkout that carries a `.kubecoder/project.yaml` (in
configured order — a checkout without one contributes no step), then one `setup-<n>` per entry in
the `setup` list, 1-based in configured order; each step's `command` is the command line it ran —
for a `project-setup-<repoDir>` step, the runnable line naming that checkout, `cd /work/<repoDir> &&
kc project setup`. `overall` is `failed` if any step failed, `succeeded` once every step is
succeeded-or-skipped, `running` otherwise. `outputTail` carries a producer-written tail of the
command's output (the worker owns any byte cap; none is baked into the contract). `steps` is omitted
when empty, and the whole `setup` object is **absent** until the worker has written a status (a
stopped env / before first run).

`setupFinal` is **required** and states whether the `setup` block in *this* response is the advisory
sequence's last one — no further setup status is coming. A reader cannot derive that from `overall`,
which reads `succeeded` in every gap between one step's outcome and the next step being appended, so
the worker states it separately, written under the same lock as the status it describes. It is a
worker→controller detail: it does **not** ride the `SetupStatus` shape the controller republishes
verbatim on `Environment.setup` ([controller-api.md](controller-api.md)); it is the sole input to
that resource's `setupRunning` flag, which the controller derives from it.

`activity` is **required**: the environment's use as the pod sees it.

- `inUse` — whether the environment is in use now: a VS Code window connected (a
  [viewer report](#viewer-presence-claim-channel-d202) within the last 30 s), an authenticated SSH or
  SFTP session open on the worker's own sshd (VS Code's Remote-SSH connection among them), or a
  Claude turn in flight in any session, interactive or headless. A turn parked on the operator
  (Claude status `waiting`) is not in flight, and neither is a background shell a finished turn left
  running, which is where it parts from the sessions' `working`. Nor is the turn of an interactive
  session whose registry row carries a [`nudgeExclusion`](#pod-spec-env-vars). It is the worker's
  last sample, taken every 5 s.
- `lastUsedAt` — the newest instant of use the worker's sources hold, whether or not `inUse` holds:
  the last viewer report, the last instant an SSH session was seen open (its end, to within a
  sample), and the newest session message. For an interactive session that is its newest transcript
  message, never the registry's stored `lastActivityAt`, which a restore seeds, and for one carrying
  a `nudgeExclusion` the exclusion's `lastUsedAt` instead (nothing when it records none); for a
  headless one, its own clock. **Absent** when no source holds one. Window and SSH history is the
  worker's process memory and a session that ends takes its messages with it, so a fresh pod reports
  neither and the value can move back: a reader that needs it forward-only keeps its own maximum.

The worker pokes `status-changed` when `inUse` flips, and when sshd authenticates a session while
the environment is out of use, so a session shorter than a sample still reaches the reader. It never
pokes per heartbeat.

Serving this response changes **nothing** in the pod but one thing: a read that finds a
nudge-excluded session's own turn ends that exclusion, which rewrites the session's registry row and
pokes `status-changed` once. The worker is told nothing back and holds no state about who has read
what.

---

## Capability: code-tunnel
Wraps the VS Code CLI `code tunnel`. There is **one shared tunnel identity** for all envs
(D042) — a shared, persisted CLI data dir seeded by a single device login, so `login_required` is
reachable at most once, ever, across all envs. Each env runs its tunnel under the controller-minted
name `kubecoder-<hash>` (distinct from the `env-id`). The `url` is a
`vscode://vscode-remote/tunnel+<name>/<path>?windowId=_blank` deep link that opens the project in a **new**
window of the operator's **local** VS Code over the tunnel — not a web/browser editor link (D088).
The `windowId=_blank` parameter is what makes it a new window with no
`window.openFoldersInNewWindow` set locally.

All three routes answer `409 capability-unavailable` **iff** the env's input contract carries no
`codeTunnel` block; the check runs before the operation.

### `POST /capabilities/code-tunnel/start`
`200` → the resulting **tunnel status**, `state` ∈ `inactive | starting | login_required | active`.
An already-running tunnel is a no-op answering the current status; a failed spawn answers `inactive`.
```jsonc
{ "state": "active",  "url": "vscode://vscode-remote/tunnel+kubecoder-a3efb1/work/Widgets/Widgets.code-workspace?windowId=_blank" }
{ "state": "starting" }
{ "state": "login_required",                       // only if the SHARED identity isn't authed yet — once, ever
  "verificationUri": "https://github.com/login/device", "userCode": "ABCD-1234",
  "expiresAt": "2026-06-16T18:40:00Z" }
```

### `GET /capabilities/code-tunnel`
`200` → the same **tunnel status** shape, read-only.

### `POST /capabilities/code-tunnel/stop`
`204`. Idempotent; returns to `inactive`. The operator's tmux/Claude session is unaffected.

---

## Capability: sshd
An unprivileged `sshd` the worker supervises inside the dev container, listening on the in-pod port
the input contract names (44522 — the env's LoadBalancer maps 22 onto it, so nothing in the pod
binds a privileged port). The worker renders `sshd_config` and `authorized_keys` itself from that
block — the controller ships no sshd files — and `~/.ssh` is never consulted. The host identity is
the **controller's** and arrives on the push route below; nothing CA-related lives in the pod.

There is **no start/stop pair**: the capability is deployment-wide, the worker runs it for as long
as the pod lives and restarts the child on exit. sshd is **not** a `/readyz` step and never gates
readiness — an env whose sshd is down, or whose certificate never arrived, still reaches Ready.

Both routes answer `409 capability-unavailable` **iff** the env's input contract carries no `sshd`
block; the check runs before the operation. `/status`'s `sshd` block is always present and reads
`state: disabled` in exactly that case.

### `GET /capabilities/sshd`
`200` → the **sshd status**, read-only — the shape `/status` carries:
```jsonc
{ "state": "running",                          // disabled | awaiting-identity | starting | running | failed
  "opens": "/work/Widgets/Widgets.code-workspace",
  "certificateNotAfter": "2026-06-23T18:25:10Z" }
```
`opens` is what a Remote-SSH window opens — the env's launch folder on disk, or the one
`.code-workspace` file at its top level, by the same rule as the tunnel deep link's — present
**iff** `state` is `running`. It is the half of the deep link that takes a look inside the pod: the
controller builds the link from it, on the host the env is reached at, and surfaces its own
`ssh/open` redirect (D089). `certificateNotAfter` is the delivered host certificate's expiry, `null` while none is in
play: `awaiting-identity` is the state before the controller's first push, and a bare host key with
no certificate is a `running` sshd, not a failure.

### `PUT /capabilities/sshd/host-identity`
The controller pushes the host key the env shows, and its certificate when it holds one — the
**whole** identity every time. There is no partial update and no read-back. Where the deployment
configures a CA the key is the env's own, and only a reset replaces it; where it configures none,
every env is pushed the same key, and nothing replaces that one.
```jsonc
{ "privateKey": "-----BEGIN OPENSSH PRIVATE KEY-----\n…",              // the ed25519 host key, the env's own or the one every env shares; required, non-empty
  "certificate": "ssh-ed25519-cert-v01@openssh.com AAAA… host\n" }     // the signed host certificate; null when the controller holds none — no CA configured, or any failure on the signing path (controller/docs/state/ssh-host-identity.md)
```
`204` on success: the worker writes both files 0600 and starts sshd if it is not running, or has the
running one re-read them **without dropping live sessions**, so a certificate arriving after the
key costs no connection. A push is idempotent — the same identity twice changes nothing. The write
is all-or-nothing: a body the worker cannot use leaves the previous identity in place and answers
`500 internal`.

---

## Capability: editor
The environment's web editor: VS Code's own web server, `code serve-web`, which the worker runs from
the pod's start in **every** environment and supervises for the pod's life. Like sshd it has **no
start/stop pair** and no switch, and it is **not** a `/readyz` step — an env whose editor is down still
reaches Ready. When the editor exits, for any reason, the worker starts it again after 1 second, the
wait doubling up to 30 seconds while it keeps failing and reset by a run whose socket answered.

It listens on a Unix socket in the pod's worker-scratch folder, `/run/kubecoder/editor.sock`, with VS
Code's own connection token off, and nothing of it listens on a TCP port; before each start the
worker removes a socket file an earlier run left, which `serve-web` will not start over. The worker
publishes it on the pod's address through [its gate](#the-editors-gate), which admits only the
environment's editor token. It serves
under the base path `/code/<envId>`. A frame that names no folder opens the env's launch folder,
`/work/<cwd>` — or, where exactly one `.code-workspace` file sits at that folder's top level, that
workspace: the rule the tunnel and Remote-SSH deep links share, applied at each start. The editor
starts with the server licence accepted and telemetry off, under the worker's own environment as the
tunnel's CLI does, and its server keeps its data in the env's `~/.vscode-server`. It downloads its
server on the first request it gets, and nothing of the worker's sends it one.

`/status`'s `editor` block is always present:
```jsonc
{ "state": "running",                                                  // starting | running | failed
  "opens": "/work/Widgets/Widgets.code-workspace",                     // the folder or workspace file on disk; present iff `state` is `running`
  "port": 44558 }                                                      // the gate's port on the pod's address; present iff `state` is `running`
```
Each start reads the environment's editor token, or makes it, then binds the gate, then starts the
editor, and the gate closes once the editor has exited. `starting` holds from the editor's start
until its socket accepts a connection — a connection closed with nothing sent, which starts no
download — and `running` from then until it exits, so the gate is bound for as long as `running`
holds. `failed` follows every exit and every start that did not happen — a token that cannot be read
or written, or a gate port taken in the pod, starts no editor — and alternates with `starting` while
the worker retries. Every transition pokes `status-changed`.

### The editor's gate
The gate listens on `44558`, beside the worker's own ports, on the **pod IP** — `http://<pod-ip>:44558`
— and on none of the env's outside ways in: the env's LoadBalancer Service does not publish it. It is
not surface ③: it serves no route of the worker's, and the control token means nothing to it.

- **The check.** Every request, and every WebSocket's upgrade, carries the environment's editor token
  in `X-Editor-Token`. Exactly one such header equal to the token is admitted; anything else — no
  header, a wrong or empty value, two values, the token anywhere else — is refused before the editor
  sees it, the upgrade included, with `401` `application/problem+json` of type `editor-token-refused`.
  VS Code answers nothing in problem+json, so a caller tells the gate's refusal from any answer of the
  editor's by its content type and `type`.
- **What passes.** An admitted request reaches the editor without `X-Editor-Token` and otherwise as
  sent: the method, the path and the query byte for byte (VS Code's `reconnectionToken` and the empty
  `tkn=` its page appends among them), `Host`, the cookies, the body, and whatever `Forwarded` and
  `X-Forwarded-*` headers the caller sent — the gate adds none of its own, since VS Code builds its
  absolute addresses from `X-Forwarded-Host`, or else `Host`. The editor's answers come back as it
  sent them, headers included — its `Content-Security-Policy: frame-ancestors 'self'`,
  `X-Frame-Options: SAMEORIGIN` and `Set-Cookie`s among them. Either way the hop-by-hop headers
  (`Connection`, `Keep-Alive`, `Transfer-Encoding` and the like) are the gate's own, set per
  connection as any proxy sets them.
- **WebSockets.** The upgrade passes and its `101` comes back with the editor's headers; the gate
  holds the WebSocket for as long as either end keeps it. Nothing of the gate times out but the read
  of a request's headers.
- **An editor that does not answer.** The gate is bound for one run of the editor, so a socket
  that refuses the gate's connection while it is bound — the editor still starting, or just exited
  — is `502` `application/problem+json` of type `editor-unreachable`. Between an exit and the next
  start, and while a token cannot be written or the port is taken, nothing listens on the port and
  a connection to it is refused.
- **No sign-in, no logging of the token.** The gate signs nobody in; the caller does that before a
  request reaches it. Nothing of the token, nor of any value a caller sent in its header, is logged.

### The editor token
One per environment: 32 random bytes, hex-encoded, which the worker makes the first time the editor
starts in the environment and keeps `0600` in the env's own CLI data folder,
`~/.vscode-cli-data/kubecoder-editor-token` — never the shared home. A stop, a start, a restart and a
new release keep it; a Reset empties the folder, and the next start makes a new one. It is on no
command line and in no environment the editor gets.

### `GET /capabilities/editor/token`
`200` → the token, in the body alone:
```jsonc
{ "token": "9f2c4e7a1b3d5f60718293a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4" }
```
It answers what the editor's supervisor last read or made. An editor that holds none — a start still
ahead, or a token that cannot be written — answers `409 capability-unavailable`. Nothing of the token
is logged.

---

## Capability: https
The worker ends the HTTPS of the env's ports that ask for it (`sslOffload`), where the deployment has no
HTTPS proxy to do it, and passes plain HTTP on to the program. The input contract's `httpsPorts` names
each such port and the number in the pod, within KubeCoder's own range, that the env's LoadBalancer
Service leads it to. The program keeps its own number: inside the pod, on the pod IP and through the
port's front Service it answers in plain. With an HTTPS proxy the list is empty and the capability is
disabled.

Like sshd it has **no start/stop pair**, and it is **not** a `/readyz` step. It doesn't hang on the
`sshd` block. A number that something else in the pod has costs that port alone: the worker's log names
it, and the worker tries again after 1 second, the wait doubling up to 30 seconds.

`/status`'s `https` block is always present:

- `disabled` — `httpsPorts` is empty.
- `awaiting-certificate` — the worker has no certificate that it can serve. It starts here, also after a
  restart of its container, and comes back here when the one it holds ends.
- `serving` — it holds one, and `certificate` says which: the one `host` that it is for, a DNS name or an
  IP address; `notAfter`, its end; and `root`, the Subject Key Identifier of the root it is from, in
  lower-case hex.

A certificate that comes and one that ends both poke `status-changed`.

### `PUT /capabilities/https/certificate`
The controller pushes the env's certificate and its key — the **whole** of it every time, with no partial
update and no read-back. One certificate does for all of the env's ports.
```jsonc
{ "privateKey": "…",               // PEM, the certificate's own key
  "certificateChain": "…" }        // PEM: the env's own certificate, then the one that signed it, which the worker sends along since a browser knows the root alone
```
`204` on success. New connections get the certificate from then on, and the open ones stay. The key is in
the worker's memory and in no file. The push is all-or-nothing: a body the worker cannot serve leaves the
certificate from before in place and answers `500 internal`. That is one whose key is not the
certificate's, whose chain ends at the env's own certificate or is not signed link by link, which is for
no host or for several, which doesn't name the root's key (the last certificate's Authority Key
Identifier), or which has ended. `409 capability-unavailable` **iff** `httpsPorts` is empty.

### The env's HTTPS ports
These answer whoever reaches the env from the network, with no token; they are not surface ③. HTTPS and
plain HTTP come in on the same number, and the worker tells them apart by the first byte a caller sends.

- **HTTPS with a certificate** goes to the program, on whichever of `127.0.0.1` and `::1` it listens. It
  gets the request as the browser sent it, `Host` and cookies included, with `X-Forwarded-Proto: https`
  and the caller's address in `X-Forwarded-For`, both in the place of what the caller sent under those
  names. Its answer comes back as it sent it and when it sent it. WebSockets go through, and nothing times
  out but a caller's first byte, its TLS handshake and the read of a request's headers, each after 30
  seconds. The worker speaks HTTP/1.1, and opens a connection to the program for each request.
- **A program that doesn't answer** is `502` `application/problem+json` of type `program-unreachable`,
  whose title names the port.
- **Plain HTTP with a certificate** is a `307` to the same host, path and query over `https`, always with
  the port's own number, and with `Cache-Control: no-store`. Nothing of it reaches the program.
- **Without a certificate**, and one that has ended counts as none, nothing of the program goes out. A plain
  request is `503` `application/problem+json` of type `certificate-missing`, whose title says that there is
  no certificate and that the environment's card says why. A TLS handshake fails. The HTTPS connections
  that are open when a certificate ends, WebSockets among them, are closed.

None of the worker's own answers carries `Strict-Transport-Security`, which would outlast the setting and
take in the host's other ports. A program that sends it has it passed on.

---

## Sessions (surface ③)

KubeCoder tracks **many** Claude sessions per env, all restored on the next boot. Two deliberately
**disjoint closed** value sets back this:

- the persisted registry entry's `status` ∈ `{ running, was-running }` — the restore disambiguator,
  telling a pod shutdown apart from a graceful per-session exit. `was-running` is written by the
  SIGTERM flip and, for a row a crash left `running`, by the boot restore before it relaunches
  anything. It is **registry-only**.
- the live view's `state` ∈ `{ running, stopped }` — derived by the worker from registry ⨝ live
  tmux. `was-running` **never** surfaces on a live list.

A single **session view** shape — `name`, `title`, `state`, `mode`, `cwd`, `lastActivityAt`,
`working`, `sessionId` — is reused by the surface-③ list **and** the localhost list. One model only;
no consumer re-declares it.

- `cwd` — the session's recorded working directory as the **absolute path under `/work`** (e.g.
  `/work/Widgets`), a truthful per-session fact (D081); this absolute output form is distinct
  from the manifest input `cwd` (always `/work`-relative; D134) below.
- `title` — the session's **display label**, derived by the worker from the Claude transcript.
  **Required and never empty** on every view, so a consumer derives no label of its own. It rides
  the [status snapshot](#status-snapshot-shape-both-kinds) too.
- `mode` ∈ `{ interactive, headless }` — the **required**, never-defaulted kind discriminator the
  reader branches on; the list is unified across interactive (tmux-backed) and headless (a driven,
  queue-less engine; see [Headless sessions](#headless-sessions-surface-③)) sessions.
- `lastActivityAt` — **when the session's last message landed**; the same meaning on every surface
  carrying it (this list, the localhost list, the status snapshot). An **interactive** session
  derives it as the newest `timestamp` on a record in the bounded tail window of its conversation
  transcript (keyed by session id + absolute cwd, D041), falling back to the registry row's stored
  `lastActivityAt` when none resolves — an id the SessionStart hook has not reported yet (D157),
  an absent/unreadable file, or a window with no timestamped record. A
  **headless** session derives it from the engine's idle clock, which every request to the session
  resets, reads included
  ([headless-engine.md](../../worker/docs/sessions/headless-engine.md#the-1-hour-idle-reaper)). It
  is **not** the start time and **not the transcript file's mtime** (D164 — Claude Code appends
  untimestamped bookkeeping records, notably on every resume). An older instant is returned
  **as-is, never clamped** to a resume; a most-recently-active-first list orders on this derived
  value.
- `working` — **required**: whether the session is working right now, computed when the list (or the
  `/status` document) is served, never cached. An **interactive** session is working when Claude
  Code's own status for its conversation is `busy` (mid-turn) or `shell` (a finished turn with a
  background shell still running) and its tmux is alive; every other status (`idle`, `waiting`, a
  value a later `claude` introduces), no status to match, and a dead tmux read as not working, and
  an attached tmux client plays no part. A **headless** session is working while a turn is in
  flight — engine status `busy` or `interrupting`.
- `sessionId` — the **Claude conversation the session is bound to**: the `resume` id when the create
  was given one, else empty until the first turn mints one. **Headless-only** — the interactive
  projection leaves it unset. It carries exactly the meaning the
  [status snapshot](#status-snapshot-shape-both-kinds)'s `sessionId` does, so the list and the
  snapshot can never disagree about it, and it rides **beside** `name`, which stays the handle every
  caller passes back.

### List sessions
`GET /sessions` → `200` a list of session views, unified across both kinds; each carries its `mode`:
```jsonc
{ "sessions": [
    { "name": "claude",   "title": "Reviewing the deploy chart",  "state": "running",
      "mode": "interactive", "cwd": "/work/Widgets",
      "lastActivityAt": "2026-06-16T18:40:11Z", "working": true },
    { "name": "claude-2", "title": "Porting the title algorithm", "state": "stopped",
      "mode": "headless",    "cwd": "/work/Widgets",
      "lastActivityAt": "2026-06-16T18:10:02Z", "working": false, "sessionId": "8c1f…" }
  ] }
```
**The empty list is a bare `{}`.** The worker's Go projection carries `omitempty` on the list field,
so an env with no sessions answers `{}` here and on the worker's loopback list — the `sessions` key
is **absent**, never `null` and never `[]`. Read the absent key as the empty list. The controller
re-serializes the proxied read through its own models, which never drop an unset field
(D083), so the same empty answer reaches surface ① as `{"sessions": []}` (see
[`controller-api.md`](controller-api.md)).

### Start a session
`POST /sessions` with an **optional** body carrying the operator's chosen launch `cwd`
(D104) — a **`/work`-relative or absolute** path the worker resolves through its single rule (D091)
and records as the session's cwd (D081); absent ⇒ the env's configured cwd. The body carries no name
— every create allocates the lowest free `claude`, `claude-2`, … over the live cross-kind union.

`initialPrompt` is the session's **first user turn**: the worker hands it to the launched `claude` at
spawn, so a created session comes up already working on it. It is **one-shot at launch** — nothing
records it on the session, so a resume, a boot restore or any other later relaunch of that session
carries none — and it is **not** a channel to a running session. Absent (or empty) ⇒ the session comes
up with no first turn. It changes no `cwd` semantics: the launch directory resolves exactly as it does
without one.

`cwd` and `initialPrompt` **only**: `suppressEmit` is the worker-LOCAL localhost create field, never
on this surface-③ contract.
```jsonc
// request body (optional) — absent ⇒ launch in the env's configured cwd with no first turn
{ "cwd": "Widgets/docs", "initialPrompt": "Run the slice's test phase." }
```
`200` → a **session op result**. The create is **optimistic** (D157): the worker persists the row,
emits the open-session signal and answers as soon as tmux has spawned Claude — *before* the
`SessionStart` hook reports its id — so `sessionId` is **typically empty** here and converges once
the hook report folds in (`GET /sessions` then carries it). The field is always present (no
`omitempty`); the usable handle is `name`. A session that spawns and then dies still answers `200`
and drops off the list once reaped. `500` **iff** the failure strikes *before the row exists* — a
failing tmux spawn or a failing registry write — and then no row is persisted and no signal emitted.
```jsonc
{ "name": "claude-2", "state": "running", "sessionId": "" }
```

Stopping a session is the kind-agnostic `DELETE /sessions/{name}`, under
[Unified status / end / list](#unified-status--end--list).

## Headless sessions (surface ③)

Alongside the interactive tmux sessions, the worker drives **headless** sessions: a queue-less
status machine that runs one turn at a time. The **status/end/list** ops are **unified** across
both kinds (`GET /sessions/{name}`, `DELETE /sessions/{name}`, `GET /sessions`); the headless-only
drive ops carry a literal `headless` path segment (`/sessions/headless/…`), which keeps precedence
over the `{name}` parameter. Same per-env **bearer auth** and
RFC 9457 problem+json as the rest of ③, and every `{name}` drive op answers `404 not-found` for a
name that is not a live headless session.

The headless **status machine** is `HeadlessStatus` ∈
`{ starting, idle, busy, interrupting, ended, error }`: `starting` → `idle` once ready; a send
flips `idle` → `busy` **synchronously**; a plain send while `busy` is a `409 session-busy` (never
enqueued), and one that opts in with `midTurn` joins the turn in flight
([Send a turn](#send-a-turn)); `interrupting` resolves an in-flight turn back to `idle`;
`ended`/`error` are terminal.
`session-busy` is its own problem type, so it stays distinguishable through the controller proxy.

### Status snapshot shape (both kinds)
The one **flat** cross-kind status shape returned by create-headless and by the unified
`GET /sessions/{name}`. `name` / `title` / `mode` / `cwd` / `lastActivityAt` are present for **both**
kinds; `attached` is interactive-only (a tmux client is attached); `status` / `turn` / `sessionId` /
`agent` / `model` are headless-only (`sessionId` is the conversation the session is bound to — the
`resume` id when one was given, else empty until the first turn mints one). Kind-specific fields
are optional, and how "no value for the other kind" appears on the wire depends on which surface you
read: **this one omits the key entirely** (the worker's Go projection), while the **controller's
proxy on surface ① carries it present-but-`null`**, because the controller re-serializes the
snapshot through models that never drop an unset optional (D083). A consumer must treat both an
absent key and a `null` one as "not this kind's field". `lastActivityAt` and `title` carry the same
meaning here as on the session view above, so the snapshot and the list can never disagree about
either.
```jsonc
// headless
{ "name": "claude", "title": "Porting the title algorithm", "mode": "headless",
  "cwd": "/work/Widgets", "lastActivityAt": "2026-06-16T18:40:11Z",
  "status": "busy", "turn": 3, "sessionId": "8c1f…", "agent": "claude", "model": "sonnet" }
// interactive
{ "name": "claude", "title": "Reviewing the deploy chart", "mode": "interactive",
  "cwd": "/work/Widgets",
  "lastActivityAt": "2026-06-16T18:40:11Z", "attached": true }
```

### Create a headless session
`POST /sessions/headless` with an **optional** request body (every field optional):
```jsonc
{ "cwd": "Widgets/docs", "resume": "8c1f…", "agent": "claude",
  "model": "sonnet", "reasoningEffort": "high",
  "env": ["TZ=UTC", "GREETING=hello,world"],
  "disableSlashCommands": true, "strictMcpConfig": true,
  "mcpConfig": [".mcp.json", "{\"mcpServers\":{\"probe\":{\"command\":\"probe\"}}}"],
  "enableCrossSessionMessaging": true, "disableFleetAdmin": true,
  "sandbox": true, "sandboxWritableDirs": ["/work/Widgets/out"], "sandboxReadOnlyCwd": true }
```
`cwd` is a `/work`-relative or absolute launch path (D091); `resume` is a prior `sessionId` to
resume; `agent` / `model` / `reasoningEffort` select the driven agent's parameters. `env` is an
**ordered** list of already-validated `NAME=VALUE` strings passed through to the spawned `claude`
process environment — order and duplicate names are preserved (it maps 1:1 to `os.Environ()`);
absent/empty adds no pass-through vars. A NAME beginning with `KUBECODER_`, the environment's own
namespace, is refused here too: `400 validation-error`, and no session is created. `disableSlashCommands` / `strictMcpConfig` / `mcpConfig`
carry the same-named `claude` flags into the spawned argv. The two booleans default to `false`,
which means "do not pass the flag"; `mcpConfig` is an **ordered** list emitted as one `--mcp-config <value>` argv pair per
entry, each value a path or inline JSON, never comma-split and validated nowhere below `claude`
itself (order and duplicates preserved), and absent/empty adds no `--mcp-config` flags of its
own. On a `fleetAdmin` environment (`env.json` below) the worker **prepends** its own registration,
`/etc/claude-code/fleet-mcp.json`, to that list on every turn — so a create that sent no
`mcpConfig` still spawns one pair, and `strictMcpConfig` keeps it, since it arrives as
`--mcp-config`. `disableFleetAdmin: true` (default `false`) alone suppresses it and gives the fleet
tools up outright: every turn of that session spawns without the registration **and** without
`KUBECODER_MCP_URL` / `KUBECODER_MCP_TOKEN` in `claude`'s environment, while the environment's
other sessions keep both. It needs no sandbox profile, and on an environment without the grant it
changes nothing: no create field adds a fleet reach `env.json` does not grant.

`sandbox`, `sandboxWritableDirs` and `sandboxReadOnlyCwd` (defaults `false`, `[]`, `false`) box the
session; either of the last two implies `sandbox`. Every turn of a boxed session runs `claude` in a
user and mount namespace the worker builds, as the session's own uid with no capabilities, sharing
the pod's network and PID namespaces. `$HOME`, `/tmp`, the cwd and each `sandboxWritableDirs` entry
are its writable roots, and every other mount is read-only; `sandboxReadOnlyCwd` makes the cwd a
read-only root instead. A path's nearest enclosing root decides, so a listed directory inside a
read-only cwd is writable; `/proc`, `/sys` and `/dev` are left as they are. The roots are resolved
through their symlinks at create, and the box is rebuilt from them at every turn's spawn: a turn
whose box cannot be built — a listed directory gone since create among the causes — resolves as an
error naming the cause and never runs unboxed. The turn's environment carries the scope as
`KUBECODER_SANDBOX_SCOPE`, JSON `{"writable":[…],"readOnly":[…]}`. A boxed create is refused, and
nothing is created, with `409 capability-unavailable` on a pod whose `env.json` carries no
`sandboxAppArmorProfile`, and with `400 validation-error` for a `sandboxWritableDirs` entry that is
not an absolute path to an existing directory, a cwd that does not exist, or a read-only cwd that is
itself a writable root — `$HOME`, `/tmp` or a listed entry. Each refusal's title names the cause
and the path. A create with none of the three spawns `claude` unboxed.

`enableCrossSessionMessaging` is the same shape with the polarity **inverted**: `false` — the
default, and what an absent field means — is the value that makes the worker emit something. Every
turn of such a session, not only the first, carries
`--settings '{"crossSessionInbound":"refuse","permissions":{"deny":["ListAgents"]}}'`, so the
spawned `claude` refuses inbound messages from other sessions and cannot discover them; a headless
turn always starts with the session's own send, so an inbound message to an idle session would start
an unsolicited turn nobody reads. `true` passes no settings and leaves Claude Code's own peer
messaging as it ships. A boxed session is the exception to both: every turn carries one
`--settings` value holding the write-scope `PreToolUse` hook beside that refusal, or the hook alone
when the field is `true`
([headless-engine.md](../../worker/docs/sessions/headless-engine.md#a-boxed-session)). `SendMessage` is **not** denied either way — the same tool serves a
session's own resumed sub-agents — so outbound messaging stays soft: an agent that learns a peer's
name another way can still send to it.

`200` → a **status snapshot** (the assigned `name`, `status` `starting` → `idle`, `sessionId` the
`resume` id when the body carried one, else empty until the first turn mints one).

### Send a turn
`POST /sessions/headless/{name}/messages`:
```jsonc
{ "message": "run the test suite", "midTurn": true }
```
`midTurn` is optional, `false` when absent. A send to an `idle` or `error` session starts a turn
whatever `midTurn` says: the message is delivered to the engine as one stream-json user envelope,
and `status` flips to `busy` **synchronously** before returning. `202 Accepted`, **no body**.

A send to a `busy` session depends on `midTurn`:

- **Plain** (`midTurn` absent or `false`): `409 session-busy` (**no enqueue**).
- **Opted in** (`midTurn: true`): `202`, and the message joins the turn in flight. It is written
  into the running `claude`'s stdin marked as its user's own, `"origin": {"kind": "human"}` beside
  the envelope's `type` and `message`. `claude` takes it into the running turn or, when it arrives
  after the turn's last tool call, answers it with a turn of its own. Either way the turn's one
  `result`, the one the response stream delivers, carries the answer; a turn of `claude`'s own has
  its text joined to the first's. When `claude` takes a message into the running turn, that
  `result` arrives about 30 s after `claude`'s last one. Once the turn has decided it is over — on
  its terminal `result`, after that wait, or on its process's exit — and while `status` is still
  `busy`, an opted-in send is `409 session-busy`. A turn that ends on a failed spawn of its
  `claude`, on an errored `result` or on its process's exit, a crash or an interrupt, reports that
  end in its `result` (`isError`, or `interrupted` after an interrupt), and a message accepted and
  not yet written is not delivered.

Either send to an `interrupting` session is `409 session-busy`.

### Response stream (SSE)
`GET /sessions/headless/{name}/response?waitMs=N&offset=M&format=F` → an SSE stream
(`Content-Type: text/event-stream`). `format` picks which of the session's two files the stream
replays: absent, empty or `condensed`, the **condensed log**, as `log` and `message` frames;
`raw`, the **raw file** — `claude`'s own stream-json stdout — as `raw` frames. Any other value is
a `400 validation-error`, before the stream opens. Either format ends on the same `result` or
`incomplete` frame. The `event:` field names the frame type; each `data:` payload is its own flat
model, save a `raw` frame's:
- `event: log` → a **log event** `{ "line": "…", "offset": 12345 }` — one condensed log line and
  the on-disk condensed-log file **byte offset after that line**. Emitted **unconditionally** in the
  condensed format; a reconnecting client passes its last-seen `offset` back as `?offset=M` to
  resume exactly.
- `event: message` → a **message event** `{ "text": "…", "final": true, "turn": 3, "offset": 12400 }`
  — one main-thread assistant message of turn `turn`, its text whole (a `log` frame carries an
  80-rune `[text]` cut of it), framed once — save a text block the message carries after its own
  tool call, which has settled it: that block comes in a frame of its own. A sub-agent's messages
  are not framed. `final` is `true` when the message's text is a `result`'s text, part of
  the turn's reply, and `false` otherwise. Finality is known only from a later event, so a message's
  frame is held until the event that settles it: the message's own tool call (`final: false`) or the
  `result` carrying its text (`final: true`); a turn that ends otherwise (an interrupt, an exit)
  settles the messages still held `final: false`. Frames therefore come in the order their messages
  settle, and one turn can carry several `final: true` frames — only the `result` frame says the turn
  is over, and every message frame of a turn precedes it. The worker's own exchange with the session
  stays out by the `result` rule below: a message whose result is left out, every message of the turn
  known to answer the nudge, and one whose whole text is `WAITING` once a nudge has been written.
  `offset` is the log's byte offset after the frame's line, as for a `log` frame, so a reconnect at
  it resumes exactly.
- `event: raw` → in the raw format, one line of the raw file, `id:` and `data:` — and on one line
  `tag:`, below — but no JSON model:
  `event: raw\nid: 12345\ndata: <line>\n\n`. `data:` is the line exactly as `claude` printed it to
  stdout — a stream-json event, the partial-message `stream_event` lines among them (a headless
  turn runs with `--include-partial-messages`), or a blank or non-JSON line it printed there. `id:`
  is the raw file's **byte offset after that line**; a reconnecting client passes its last-seen `id:`
  back as `?offset=M` to resume exactly (no `Last-Event-ID` header is read). The raw file holds every
  line the session's turns printed, in order, less the main thread's lines of the turn known to
  answer the worker's nudge, from that turn's first line up to its `result` line. Of those it keeps
  `claude`'s task-status `system` notices and a sub-agent's own lines (`parent_tool_use_id` set).
  The turn's `result` line is kept too — it carries the run's cumulative `modelUsage` and
  `total_cost_usd` — and its frame, alone among `raw` frames, carries a `tag:` field between its
  `id:` and its `data:`: `event: raw\nid: 12345\ntag: nudge\ndata: <line>\n\n`. The tag marks the
  line as the worker's own exchange with the session, for a client to hide; it is on the frame
  live and on every replay, and is no part of the line or of the raw file, so `id:` offsets count
  `claude`'s bytes alone. Neither a sent message nor the nudge is a line of the raw file: `claude`
  does not run with `--replay-user-messages`. No frame carries a turn number.
- `event: result` → a terminal **result event** `{ "turn": 3, "result": "…", "isError": false,
  "interrupted": false }` — the monotonic turn number (output-side freshness) and the turn outcome;
  `result` is the turn's whole text, every result the turn produced joined in order, blank-line
  separated, less the worker's own system interactions with the session: a result the worker knows
  answers its nudge about background tasks left running is left out, as is any result whose whole
  text is `WAITING` once a nudge has been written. Ends an unbounded stream, in the raw format too:
  there it follows the `raw` frame of `claude`'s own `result` line, when one was printed, and alone
  carries an outcome of the worker's — an interrupt, a spawn failure, a session ending before a
  terminal result.
- `event: incomplete` → the bounded-poll non-terminal end marker carrying the current
  `HeadlessStatus` (a scalar, no object model), telling the caller to re-open.
- `: keepalive` comment heartbeats hold the connection open through quiet stretches (heartbeat
  interval < the handler/proxy read timeout).

`waitMs` **optional** and **uncapped** here (a dedicated streaming client): omitted ⇒ unbounded to
the terminal `result` (the CLI path); present ⇒ bounded, ending with a non-terminal `incomplete` (the
MCP path). `offset` indexes the file the format replays — the condensed log's bytes for `condensed`,
the raw file's for `raw`, so an offset from one format means nothing in the other — and defaults to
`0`, which replays the file from its start, every earlier turn of the session included. The format
and the name resolve before any header is written, so a bad `format` is a clean `400` and an
unknown name a clean `404`; only a `200` opens the stream.

A stream opened after the turn ended (a reconnect, or a first open that comes late) replays its file
from `offset` — the log's `log` and `message` frames, or the raw file's `raw` frames — then delivers
that turn's `result` at once and ends, bounded or not. The result stays buffered until the next
`POST …/messages`.

### Read the condensed log
`GET /sessions/headless/{name}/log?head=N&tail=N` → `200` a **session log response**
`{ "lines": ["…", "…"] }` — **condensed lines only, no raw-JSON option**: a message's whole text is
the response stream's `message` frame alone, and `head`/`tail` count condensed lines. The head/tail
read for the MCP `get_log` tool; reconnect uses the log-event `offset`, so there is **no `totalLines`**
cursor.

### Interrupt the in-flight turn
`POST /sessions/headless/{name}/interrupt` → `204`, no body. Resolves the in-flight turn as
interrupted; `status` `interrupting` → `idle`.

### Unified status / end / list
The three kind-agnostic ops, one statement for both kinds:
- `GET /sessions/{name}?waitMs=N` → `200` a **status snapshot**; `404 not-found` for a name of
  neither kind. Optional wake-on-idle `waitMs`, clamped to a 10 s ceiling.
- `DELETE /sessions/{name}` → `204`, no body. **Unified** end, kind-aware (headless ⇒ teardown +
  drop + delete log; interactive ⇒ tmux stop). Idempotent — an unknown name is a `204` no-op.
- `GET /sessions` → the unified list above (each `SessionView` carries `mode`).

## Localhost sub-path (unauthenticated, in-pod)
The controller never sees the localhost bind (`127.0.0.1:44556`). The bind is the boundary (D071):
these routes are **not** in `surface3_routes.json` (③-only) and the surface-③ pod-IP mux does not
mount them, so a request there is `404`. Their clients are the in-pod `kc session` CLI, the in-pod
VS Code extension and the Claude Code hook scripts the worker installs: the open-session channel and
the viewer-presence channel below are the extension's alone, the headless drive ops — the `response`
SSE among them — are the CLI's, and the started-session report and the turn-boundary poke are the
hooks'. Each route below names its own caller.

- `GET /local/sessions` — the session-view list, the **same** shape as ③'s with no extra fields,
  **unified across both kinds** like it (same merge, same required `mode`), but ordered
  **most-recently-active first** (③ sorts by name) so the in-pod picker renders in list order from
  one call. A reader that needs one kind filters on `mode` itself (a headless session has no tmux to
  attach).
- `GET /local/sessions/cwds` — the env's [launch-cwd candidates](#launch-cwd-candidates) beside
  the required `configuredCwd`; `kc session`'s in-pod picker reads it.
- `GET`/`DELETE /local/sessions/{name}` — the same kind-agnostic status snapshot and end; for an
  interactive session `attached` comes from daemon-side tmux-attach detection.
- `/local/sessions/headless/…` — the headless drive ops (create, `messages` send, `response` SSE,
  `log`, `interrupt`), **same shapes** as surface ③.
```jsonc
// GET /local/sessions — the session view
{ "name": "claude", "title": "Reviewing the deploy chart", "state": "running",
  "mode": "interactive", "cwd": "/work/Widgets",
  "lastActivityAt": "2026-06-16T18:40:11Z", "working": false }
```

### Launch-cwd candidates
`GET /local/sessions/cwds` → `200` the candidate launch directories the in-pod picker offers, and
beside them the env's configured launch folder. A candidate is every folder holding a **tracked
`CLAUDE.md`** in a git repo the env can see, each a **`/work`-relative** display path (the D087
form); a repo with no commit offers none. Ordered configured repo dirs first (primary repo, then
each extra in configured order), then every *other* git repo one level under the work root by
directory name — compared **case-insensitively**, with runs of ASCII digits read as **numbers**
(`aRepo` before `Zed`, `env2` before `env10`) and ties broken on bytes so the order is total — and
within a repo in `git ls-files` order. The work root is re-listed per call, so a repo cloned into a
running pod becomes a candidate without a restart.
```jsonc
{ "cwds": ["Widgets", "Widgets/docs"], "configuredCwd": "Widgets" }
```
`configuredCwd` is the folder a create with no `cwd` launches in — the worker's resolved launch cwd
(D091) — in the same D087 display form, so a consumer compares it against `cwds` as a plain string.
It is **required**: present in every state, whether or not it is among the candidates.

An empty discovery drops `cwds` alone: the Go projection carries `omitempty` on the list, so the
body is `{"configuredCwd": "…"}` — the `cwds` key **absent**, never `null` and never `[]`.

### Viewer-presence claim channel (D202)
**`POST /local/viewers`** — one VS Code window's snapshot of the tmux client PIDs of the session
panels it currently has open, sent on a 5 s heartbeat and on panel open/close. **Worker-internal**,
non-contract JSON body `{ "pids": [<int>, …] }` and nothing else: no window identity and no session
names, because the worker resolves the client and its session from tmux. Each PID is stamped as
claimed now; windows report independently and claims **union**, so a snapshot only ever speaks for
its own window's panels and an empty one clears nothing. Decoded **forgivingly** (a
malformed/empty body claims nothing — never a `4xx`, so a garbled report can never make the worker
refuse) and answered **`204`**, no body. The worker detaches a client that was claimed and then went
unclaimed past a grace window; the rule and its jurisdiction fence are the worker's
(`worker/docs/sessions/phantom-attach-reaper.md`). Every report, an empty or garbled one included, is
also its window's heartbeat: it holds `/status`'s [`activity`](#get-status--detail) in use for the
same 30 s grace.

### SessionStart report (D099)
**`POST /local/sessions/started`** — the Claude **SessionStart hook** reports a started session here
instead of dropping a marker file (markers `sessions/<name>.json` are gone). **Worker-internal** JSON
body `{ name, sessionId, cwd, lastActivityAt, source }` — the registry slot name plus the
authoritative id/cwd Claude assigned and the hook input's `source`. The daemon folds it into the
session registry under the manager lock, arrival-order-independent of its own launch/restore
bookkeeping — except a `startup` against a row already holding another id, which is a `claude` started
inside that session and is ignored. **`204`**, no body; decoded **forgivingly** (a malformed/empty body
folds nothing — the in-pod client is trusted, so a bad body is never a `4xx`), and the hook retries
briefly (bounded) to absorb a not-yet-bound blip. The body is **not** a `kubecoder-contracts` wire
type, so the Go drift gate is unaffected.

### Turn-boundary poke
**`POST /local/sessions/activity`** — the Claude **turn-boundary hooks** report that a turn of an
interactive session has started or resolved. Registered the way the SessionStart hook is, on the two
events that bracket one turn: `UserPromptSubmit` (the prompt has landed in the transcript) and `Stop`
(the answer is complete); the per-tool events are deliberately not registered, as they fire many
times inside one turn. The request carries **no body**: it says only that a boundary happened, and the
worker folds both values a turn moves — the derived `title` and `lastActivityAt` — onto **every**
interactive runtime-state registry row whose stored values actually moved, so the derivation outlives
the pod that paid for it. The live `GET /status` still derives both per call; the fold changes only
what the row stores. The worker answers **`204`**, no body, and the boundary costs the controller
exactly **one** `status-changed` poke: the registry write fires it on a successful persist, and the
route fires it itself only when the fold wrote nothing. Headless sessions do not use this route: the
engine signals from the turn boundaries it already holds in-process.

### Open-session push channel (D103)
On the same localhost bind, an **open-session** push channel for the in-pod VS Code session-restore
extension. These shapes are **worker-local, non-contract** (no `kubecoder-contracts` wire type); the
controller never sees them. The channel is a **separate hub instance + type** from the surface-③
`/notifications` SSE channel — an open-session signal is never delivered to a `/notifications`
subscriber and vice-versa.

- **`GET /local/sessions/events`** — the open-session **SSE stream**. `Content-Type:
  text/event-stream`, long-lived, `: keepalive` comment lines every 20s. Each event is one bare frame
  `data: {"name":"…","cwd":"…","windowId":"…","launchId":"…"}\n\n` — the session name, its resolved
  absolute cwd, the **originating VS Code window id** when the request that produced the signal
  carried one (`windowId` omitted otherwise, meaning "open in every window";
  D143), and the **launch id** of the extension-launched panel whose own process emitted it, omitted
  otherwise (D201). A subscriber **declares** its window with an optional `?windowId=` query
  parameter, never validated and never rejected — an absent or unparseable value degrades to
  "declared none", which accepts every signal. The launch id takes **no** part in routing or
  deliverability: it is relayed verbatim so the window that minted it recognises the session as one
  of its own panels'. Every frame still reaches every subscriber; the consumer applies the routing
  predicate itself.
  ```
  data: {"name":"claude-2","cwd":"/work/Widgets","windowId":"w1"}
  ```
- **`POST /local/sessions/{name}/open`** — ask the extension to open an **existing** session by
  name, **signal-only** (creates no session). Optional body `{ "windowId": "…", "launchId": "…" }`,
  decoded forgivingly (absent/empty/malformed ⇒ neither id). A known name emits one open-session
  signal (name + the registry's recorded cwd + both ids) and returns `{ "deliverable": <bool> }`; an
  **unknown name → `404` `not-found`** (mirroring `GET /local/sessions/{name}`) and emits no signal,
  with or without a body — the body can never turn a name error into a body error.
- **`POST /local/sessions`** (the create route) — additionally emits one open-session signal on
  success and returns the session op result **plus** `deliverable`. Its request body carries the same
  two optional ids and an optional `suppressEmit` boolean: `true` creates **without** emitting (the
  CLI's `--attach` path when no launch id is present, so no double-open). It is the same optimistic create primitive as surface ③, so the same `sessionId`
  semantics apply (typically empty, D157); the emit fires right after the tmux spawn.

`deliverable` is the open-session hub's subscriber-count read **at emit time**; the read and the
fan-out are **not atomic** (an accepted caveat — a rare double-open the extension dedups, or a rare
no-open fixed by re-running `kc session`).

---

## Projects (surface ③)

The `kc project` build/test/lint/setup runner, exposed remotely so a north client (the MCP adapter,
the bot's twin) can run an env's curated automation without an interactive session. `kc project` is
**single-repo and cwd-bound** (exactly one `.kubecoder/project.yaml` at the process cwd — no
tree-walk), so the **worker owns the multi-repo fan-out**: it iterates the env's `repoDirs` (the
input contract below; primary repo first, then extras), cwd = `/work/<repoDir>` per invocation. The
fan-out set is **exactly** those configured dirs, so a repo cloned into a running pod is never a
fan-out target. Same per-env **bearer auth** as the rest of surface ③; the controller
proxies it on surface ① (`/environments/{envId}/projects/{verb}`).

One flat wire shape backs the route's response (defined in `kubecoder-contracts`, projected to the
worker Go codegen closure): a **project-command result** — `ok` (`= exitCode == 0`), `exitCode` (the
runner's exit code), `output` (the terse init.d-style status text, plus the failed command's combined
output on failure), and `nothingRan` (required: `true` when no statement ran in the requested scope of
a `build`, `test` or `lint`, with `exitCode` `3` — neither a pass nor a failure; a `setup` result
never sets it).

### Run a project command
`POST /projects/{verb}` with `{verb}` ∈ `setup | build | test | lint`. Optional request body carrying
the component selector, decoded **forgivingly** like `POST /sessions` — absent/empty/malformed ⇒
**all** components in all of the env's repos.
```jsonc
// request body (optional) — absent ⇒ every component in every repo
{ "project": "worker" }
```
Runs `kc project <verb> [--project <component>]` with cwd = each target repo root, capturing the
combined transcript. The fan-out follows the verb's own stopping rule: `setup` and `build` are
**fail-fast across repos** (the first non-zero run stops the fan-out and carries its exit code),
while `test` and `lint` run **every** repo and carry a non-zero exit if any of them failed. A repo
that runs nothing — no manifest, the selected component absent, or no statement for the verb — neither
sets the exit code nor stops the fan-out; the code comes from the repos that ran. When **no** repo ran
anything, a `build`, `test` or `lint` result is `exitCode` `3` with `nothingRan=true` (so `ok=false`);
a `setup` with nothing to do stays `ok=true`, `exitCode` `0`. `200` → a **project-command result**:
```jsonc
{ "ok": false, "exitCode": 1, "output": "worker: go test ./...    [FAILED]\n<failed command output>\n", "nothingRan": false }
```
- A command that **runs but fails** (e.g. a failing test) is a normal **`200` `ok=false`** result —
  **not** an HTTP error. So is a run where nothing ran (`exitCode` `3`, `nothingRan=true`).
- An **unknown `{verb}`** (∉ the four literals) or a `project` selector naming **no** component in any
  repo → **`404` `not-found`**. A **malformed** `.kubecoder/project.yaml` → **`500`**.

---

## Notifications (SSE, surface ③)

A **server→client SSE endpoint** on the control port: the **controller subscribes as a long-lived
SSE client** and the worker only **pushes**, so the controller stays the client and the worker a pure
server — **D002 holds**; this adds to the worker's surface, it does not supersede that decision.

### `GET /notifications` — subscribe to the notification stream
- Same per-env **bearer auth** as the rest of ③ — missing/invalid token → `401`
  (D004).
- `Content-Type: text/event-stream`; the worker emits one SSE `data:` frame per forward plus
  periodic keepalive comments to hold the connection open.
- The stream carries the MCP tool-call forward (`notification`), emitted when the in-pod Claude
  invokes **that** tool — the worker's other MCP tool acts in the pod and forwards nothing — plus the
  `status-changed` re-render poke the worker emits whenever any part of the worker-status document —
  `phase`, advisory setup, the **session set**, tunnel, `sshd`, the editor, the HTTPS certificate coming
  or ending, or the environment's `activity` going in or out of use — changes. A Claude **turn
  boundary** is one of those changes, because a session's derived `title` and `lastActivityAt` move
  with it: an interactive session pokes on its
  prompt-submit and answer-complete hooks ([Turn-boundary poke](#turn-boundary-poke)), a headless one
  from the turn boundaries its engine already holds in-process — a send, an interrupt and the turn's
  resolution. That poke carries no payload and is
  never itself the data source — it is a pure **cache-invalidation** signal
  (D126/D097/D099); the `kind` set is extensible later.
- **Best-effort, no replay/buffering:** a forward is delivered to the currently-connected
  subscriber(s) and **dropped if none is connected** — a forward produced while the controller is
  briefly unsubscribed is lost (a known, accepted limitation).

Each frame is the **`AgentNotificationForward`** shape (defined in `kubecoder-contracts`, the
single source of truth) — a flat envelope keyed by a closed `kind` discriminator:
```jsonc
// notification — Claude asked to push a message to the operator (the bot decides to broadcast)
data: { "envId": "acme-widgets-a3efb1", "kind": "notification",
        "message": "build is green — deploying" }

// status-changed — payload-less poke: any part of the env's worker-status document (phase,
// advisory setup, the session set, tunnel, sshd, the editor, https, or activity) changed, re-project it — a Claude turn
// boundary is one such change. Only envId + kind; message is absent.
data: { "envId": "acme-widgets-a3efb1", "kind": "status-changed" }
```
The worker **forwards, it does not act**: it sends no Telegram message. The controller branches on
`kind`:

- `notification` → forward `message` verbatim onto surface ①'s fleet-stream notification channel
  (the bot alone decides to broadcast).
- `status-changed` → re-pull `GET /status` into the cache, reconcile, and re-render the env-detail
  card (D126/D097). It is **not** re-broadcast to the operator like a `notification`.

## In-pod MCP server (Claude ↔ worker, `127.0.0.1` only)

Separate from surface ③ (and **not** the SSE endpoint above): a **localhost-only MCP server** the
in-pod Claude connects to over the **MCP Streamable HTTP** transport, bound to **`127.0.0.1:44557`**
(D074). It carries no bearer token — the **loopback bind is the security boundary**, like the
localhost session sub-path. It advertises two tools, served verbatim from the contracts package:

- **`notification`** — takes a short `message` (Telegram HTML-style markup may be used). A call
  performs **no local action and decides nothing**: the worker forwards it onto the
  `GET /notifications` stream above.
- **`queue_resume_nudge`** — takes **no argument**: it queues a resume nudge for the **calling**
  session, ahead of an action that session expects to restart the environment. This one **does act
  locally and decides**: the worker sets `nudgeQueued` on the caller's own registry row (persisted
  before the call returns) and forwards nothing. The caller is the session named by that request's
  `X-Kubecoder-Session-Name` header; where there is none — a headless session, or `claude` started
  by hand in a plain pod shell — or where the name is not a tracked session, the call is **refused**
  as a tool-level error and no row is written or created.

The worker registers this MCP server with Claude in its launch-claude configuration step (the
`~/.claude.json` merge): an `mcpServers` entry of `type: http` pointing at
`http://127.0.0.1:44557/mcp` and carrying one header,
`X-Kubecoder-Session-Name: ${KUBECODER_SESSION_NAME:-}` — Claude expands it from the variable the
worker exports into every tmux session's shell and sends it on every request, and a tool handler
that needs the **calling session's** identity reads it off that request's own header. The entry is
byte-identical for every pod. A freshly launched Claude discovers both tools with no operator action.

---

## Env name (surface ③) (D113)

The worker maintains the per-pod runtime file `/run/kubecoder/env-name` (the env's display name on a
single line; **absent** when no name is set, so a reader falls back to the pod hostname). It is
established at startup from the `KUBECODER_ENVIRONMENT_NAME` pod env var (the input contract below)
and updated live by this route.

### `POST /env-name` — live display-name update
Control-token-protected like the other surface-③ routes; the controller calls it best-effort after a
rename so a **running** pod's file updates without a restart. Body, decoded **forgivingly** (a
malformed/empty body reads as `""` — a clear):
```jsonc
{ "name": "my dev box" }   // the new name; "" = clear
```
- A non-empty `name` rewrites `/run/kubecoder/env-name`; an empty `name` **removes** it (clear).
- `204` on success. `401` on a bad/absent control token. `500` (`internal`) if the file write fails.

> The **in-pod `kc env rename <name>` CLI** is a *surface-①* self-action client, not a surface-③
> route: it calls the controller's `POST /environments/{envId}/rename` ([controller-api.md](controller-api.md))
> with the **self-action** token (`KUBECODER_ENV_TOKEN`), then polls `/run/kubecoder/env-name` until
> the change propagates (a timeout is the non-failing "renamed, propagation unobserved" outcome, since
> the controller push is best-effort). Its exit-code convention lives in the worker's `binary-modes`
> doc.

---

## Status-code summary
| Code | When |
|---|---|
| `200` | read; tunnel state; sshd status; the editor token; session list; session start op result; status snapshot; session log; project-command result (incl. `ok=false` for a failing command); the `/notifications` and headless `response` SSE streams |
| `202` | headless turn accepted (`…/messages`) — no body |
| `204` | tunnel stopped; session ended; turn interrupted; env-name updated/cleared; sshd host identity accepted; HTTPS certificate accepted |
| `400` | `validation-error` — a headless create whose `env` carries a `KUBECODER_`-prefixed NAME, or whose sandbox scope the worker refuses; a headless `response` stream whose `format` is neither `condensed` nor `raw` |
| `401` | bad/absent per-env control token (every route except the two probes) |
| `404` | `not-found` — a session name the route cannot resolve (status, headless drive ops); unknown project `{verb}` or component |
| `409` | capability not enabled (`capability-unavailable`), an editor that holds no token among them, a boxed headless create on a pod without the sandbox profile among them; a headless send the session refuses ([Send a turn](#send-a-turn); `session-busy`) |
| `503` | not ready (worker gating setup in progress) — on `/readyz` |
| `500` | `internal` (incl. a malformed `.kubecoder/project.yaml` on the project route) |

---

# Worker input contract (mounted)

The **non-HTTP** half of the boundary: how the controller tells a worker what env it
is, without a fetch (D003). Exact paths/format are the implementer's call; this fixes the *content*.

### Per-env ConfigMap — e.g. mounted at `/etc/kubecoder/env.json`
```jsonc
{
  "envId": "acme-widgets-a3efb1",
  "cwd": "Widgets",                         // ALWAYS present (the controller defaults the optional manifest key to the repo's dir name); always /work-relative (D134) — see the launch-dir rule below
  "host": "acme-widgets-a3efb1.envs.example.com",      // the one host the env is reached at, surface ①'s `endpoints.host` as THIS pod was composed with it — the authority every URL below is built on: the DNS name, or without a suffix the IPv4 address the env's load balancer had given it. ALWAYS present; null where the env had neither then, and the http and https ports below then carry no url
  "dnsName": "acme-widgets-a3efb1.envs.example.com",   // the env's DNS name (`<env-id>.<deployment dnsSuffix>`). ALWAYS present; null where the deployment configures no suffix
  "memoryLimit": "9Gi",                     // the dev container's memory limit, verbatim from the profile THIS pod was composed with
  "github": { "level": "rw" },              // none | rw
  "codeTunnel": { "autoStart": false,       // present ONLY where the deployment enabled the tunnel (`controllerConfig.codeTunnel`, off by default), and `autoStart` is that same block's — deployment-wide, so identical on every env, with no per-manifest and no per-profile override. Omit the whole object → capability disabled (→ 409 capability-unavailable on all three tunnel routes).
                  "tunnelName": "kubecoder-a3efb1" },   // <=20 chars (VS Code limit) — controller generates a short unique name (kubecoder-<6hex>)
  "sshd": { "port": 44522,                                    // the IN-POD listener; the env Service maps 22 onto it
            "authorizedKeys": ["ssh-ed25519 AAAA… jdoe@workstation"] },   // verbatim OpenSSH public-key lines from `controllerConfig.sshd`, the whole user-auth story (pubkey only, no PAM, no passwords). Deployment-wide, so identical on every env; a change takes effect on the next roll, like the rest of this file. Omit the whole object → capability disabled (→ 409 capability-unavailable on both sshd routes, `state: disabled` on /status).
  "httpsPorts": [                           // the ports whose HTTPS the worker ends: the manifest's `sslOffload` ports, where the deployment has no HTTPS proxy. `port` is the program's own number, and the one the env is reached at; `podPort` is the worker's, where the env's Service leads. The controller hands `podPort` out from 44560 to 44599, in the manifest's order, and refuses a manifest with more such ports than that. default [] — no port asks for HTTPS, or an HTTPS proxy ends it → capability disabled (→ 409 capability-unavailable on the certificate's route, `state: disabled` on /status)
    { "port": 5001, "podPort": 44560 }
  ],
  "preamble": { "instructions": "The web app serves on :5000." },   // env-level free text the worker surfaces through `kc env describe`, NOT the rendered CLAUDE.md — that template carries no instruction slot (D147). Static text — no templating. default "" (nothing surfaced)
  "instructionSections": [                  // per-service/per-tool instruction blocks (D147): one entry per in-use service/tool whose `instructions` is non-empty, in a controller-chosen deterministic order. `kc env describe` renders `name` as a heading, `instructions` as the body. default [] (omitted when empty)
    { "name": "postgres", "instructions": "Postgres listens on :5432; connect with psql." }
  ],
  "ports": [                                // the env's application ports as the POD was composed with them (the manifest's `ports`), each with the URL its type derives on `host` — an `sslOffload` http port's is always https: the edge host with NO `:port` where the deployment has an HTTPS proxy (D086), else `host` with the port's number — and an L4 port has none. The `Port` shape surface ① projects, from the same derivation. default []
    { "name": "web", "port": 5000, "type": "http", "url": "http://acme-widgets-a3efb1.envs.example.com:5000" },
    { "name": "camera", "port": 5001, "type": "http", "url": "https://acme-widgets-a3efb1.envs.example.com:5001" }
  ],
  "services": [                             // the service sidecars the pod carries, in manifest order: the catalog service's own name (the key `instructionSections` uses), the ports it publishes, typed from the catalog entry, and `memoryLimit`, the limit its container was composed with — the catalog container's, or the manifest selector's `resources` override (a Kubernetes quantity; REQUIRED on every entry). A service exposing nothing carries []. default []
    { "name": "minio", "exposedPorts": [ { "port": 9000, "type": "http", "url": "http://acme-widgets-a3efb1.envs.example.com:9000" } ], "memoryLimit": "512Mi" }
  ],
  "packages": ["openjdk-8-jdk"],            // apt packages installed BEFORE the setup hooks. default []
  "setup": ["uv sync"],                     // hooks the worker runs in cwd. default []
  "repoDirs": ["Widgets", "shared-lib"],  // ordered /work-relative dir NAMES of the already-cloned checkouts (primary first, then extras in config order) — the `kc project` fan-out set (D045: the controller clones, this only names the dirs). default []
  "kubeconfigs": [                          // the kubeconfig files the controller file-projected for this env (D085), in projection order — one entry per file the pod carries under ~/.kube, each carrying the deployment's own description of it. Read only to render the CLAUDE.md kubeconfig section (declarative, no fetch and no stat of ~/.kube — D003). default [] — a deployment that declares no kubeconfig projects none and the section is omitted
    { "file": "config", "description": "contexts dev and prd (current prd), read-only on every resource of both clusters except Secrets and the exec, attach, portforward and proxy subresources, plus read-write in prd's development namespace" }
  ],
  "imageBuilder": false,                    // present-flag: true iff this env's pod carries the image builder (the manifest's `imageBuilder` opt-in, resolved against the deployment's builder block). Read only to decide whether the rendered CLAUDE.md teaches the `kaniko` client. default false
  "fleetAdmin": false,                      // present-flag: true iff this env's pod carries fleet reach — the manifest's `capabilities.fleetAdmin` opt-in, resolved against the MCP adapter endpoint + bearer reference the controller's own deployment was handed. True is exactly the case where `KUBECODER_MCP_URL` and `KUBECODER_MCP_TOKEN` are set on the dev container (below), so the worker registers the adapter with Claude only where the credential to reach it exists. default false
  "samba": false,                           // present-flag: true iff this env's pod carries the Samba /work sidecar (D139). Deployment-wide — the controller composes the sidecar into every env pod or into none — so it is identical on every env of a deployment and says the sidecar is composed, not that it is up
  "sandboxAppArmorProfile": "kubecoder-sandbox",   // the AppArmor profile THIS pod stamped as a `Localhost` `appArmorProfile` on its dev container and every tool sidecar (inline tools and catalog toolchains — the `cexec` targets; no service, samba or image-builder sidecar and no run-to-completion init container carries it): the deployment's `controllerConfig.sandboxAppArmorProfile` as the pod was composed with it, verbatim. Deployment-wide, so identical on every env composed under one config. default null — the key was unset when this pod was composed, or the pod predates it, and its containers carry no profile; the worker then refuses a boxed headless create
  "controlPort": 44555
}
```
**Run order:** the worker installs the apt `packages` first, then runs `kc project setup` in each
`repoDirs` checkout carrying a `.kubecoder/project.yaml`, then the `setup` hooks in `cwd` — so a
hook may depend on a sibling checkout's project setup having run, and no env needs a
`kc project setup` hook of its own. All three feed the advisory `setup` status on `/status` (above);
each list may be empty.

**A compose-time snapshot, not a live view.** The controller writes this ConfigMap **only
immediately before creating the pod that mounts it**, so what a pod reads is what that pod was
composed from: an edit to the repo's `.kubecoder/config.yaml` reaches the projection on surface ①
at once (D045) and this file on the **next** bring-up, never behind a running pod's back. That is
what makes `host`, `dnsName`, `memoryLimit`, `ports`, `services`, the capability flags and the blurbs a
uniform picture of the running pod rather than of the file on disk. An address is a snapshot with the
rest. Where the deployment configures no suffix, the controller applies the env's Service first and
waits briefly for the load balancer's address, so that a first start has it in the file; an env that
is given none in that time starts without one. An address that comes or changes later reaches
surface ① at once, and this file at the next bring-up.

**Not here:** **no `repo`/`ref`/`repos`** — the controller clones the repos under `/work` before
composing the pod (D045), so the worker still **never clones** and `repoDirs` carries directory
names only. (A repo's default branch may carry a terse `ref:`-only redirection the controller
follows on a fresh clone before re-reading the full manifest.) **No `tools`** either: unlike
`packages`, the manifest's `tools` sidecars (D078) are controller-consumed (composed into the pod)
and are **not** projected to the worker. Checkout root is **`/work`** (repos at `/work/<path>`).

**Launch dir:** the manifest's `cwd` is optional, defaults to the repo's own directory name, and is
**always `/work`-relative** — the key takes the filesystem-landing
rule (D134): non-blank, non-absolute, no `.`/`..` segment (multi-segment allowed), so an absolute
value fails the manifest parse and never reaches `env.json`. The worker joins it onto `/work`
exactly once for the **absolute launch dir** (D091 — that rule's absolute-verbatim branch, never
`/work/work/…`, serves the ad hoc [session `cwd`](#start-a-session), which carries no manifest
gate), and Claude launches there, picks up its `CLAUDE.md` and scopes resume from it (D041). If the
resolved dir does not exist the **tmux** launch path launches in `/work` (else `$HOME`) with a loud
warning rather than bricking bring-up; the **headless** kind has no such fallback and fails the
spawn instead.

### Per-env Secret — the two tokens + the checksum key
- `controlToken` (→ `KUBECODER_CONTROL_TOKEN`) — the per-env bearer the worker validates on **this**
  API (surface ③).
- `selfActionToken` (→ `KUBECODER_ENV_TOKEN`, D102) — the per-env **surface-① self-action bearer**,
  shaped `"<env-id>.<secret>"` so the controller's guard can split the env-id off, and **distinct**
  from the control token. An in-pod client presents it **verbatim** to the controller's REST API
  (see [controller-api.md](controller-api.md)); the controller authorizes it only for the env's own
  whitelisted self-actions.
- `checksumKey` — the random key of the env's secret checksums, by which the controller tells
  whether a Secret value the pod read at its start has changed. It is the **controller's own**:
  no container receives it and no client presents it, because whoever holds it can test a guess of a
  value against the checksums, which stand on the pod.

None of the three rotates per bring-up: each is re-read from the Secret and minted fresh only when it
is **absent** — the Secret, or that key of it. A read that fails, or a stored token that does not
decode, mints nothing and fails the bring-up: a pod still up holds the tokens it started with, and a
fresh one would answer every later call with a `401`. The secret **catalog** values are **not** here
— they are projected as env vars by the controller (next section), referencing the shared catalog
Secret (D031).

**Kubeconfig files** (D085): the controller additionally **file**-projects catalog keys as files
under `~/.kube` (not env vars) — one per `controllerConfig.kubeconfigs` entry whose grant is in
effect for the env: an entry declaring no grant is projected for **every** env, an entry behind a
named grant only where the env's `capabilities.<name>` (or, unstated, that grant's deployment
default) says so. Which files exist, what they are called and what they hold is the **deployment's**
declaration — the controller names none of its own (D217), and a deployment declaring no entry
projects no file. No `KUBECONFIG` is set and the files are never merged: `~/.kube/config` is what
kubectl reads with no flag, and any other file is reached with an explicit `--kubeconfig`. The
env.json `kubeconfigs` entries above are what the worker lists in CLAUDE.md.

### Pod-spec env vars
- `KUBECODER_ENV_TOKEN` — the per-env **self-action token** projected via `secretKeyRef` from the
  per-env Secret's `selfActionToken` key (above), the bearer an in-pod client presents to surface ①
  (D102).
- `KUBECODER_CONTROLLER_URL` — a **plain** env var carrying the controller's **in-cluster** base URL
  (e.g. `http://kubecoder-controller.<ns>.svc.cluster.local:<port>`), the surface-① origin an in-pod
  client dials with `KUBECODER_ENV_TOKEN`. Sourced from the controller's required `internalBaseUrl`
  config field (D102).
- `KUBECODER_MCP_URL` / `KUBECODER_MCP_TOKEN` — the `fleetAdmin` pair: KubeCoder's own north MCP
  adapter endpoint as a **plain** value, and the adapter's static bearer via `secretKeyRef` from the
  Secret the controller's deployment named. **Both present or both absent**, on the **dev
  container** — they are set exactly when `env.json`'s `fleetAdmin` is true, and their absence is
  what an environment without fleet reach has. The endpoint alone, never the bearer, also reaches
  the `policy-render` init container, whose render writes it into the registration; no other
  container carries either. The bearer is the adapter's existing shared static token
  (D242), not a per-env credential, and it is never written into any file the pod carries: the
  worker's MCP registration references the variable, not its value.
- `KUBECODER_ENVIRONMENT_ID` (the env-id, set on every env pod so an in-env agent can introspect
  which environment it is — D085; single `KUBECODER_` prefix per D106),
  `KUBECODER_CONTROL_PORT`.
- `KUBECODER_ENVIRONMENT_NAME` — the env's **display name** (D112/D113), the startup seed for
  `/run/kubecoder/env-name`. **Omitted entirely when no name is set** (never an empty string) — its
  absence is what makes the worker leave the runtime file absent. Live changes arrive via the
  surface-③ `POST /env-name` route above, not by re-reading this var.
- `KUBECODER_MANUAL_URL` — the operator manual's public address, `/help/` under
  [KubeCoder's own address](controller-api.md#kubecoders-own-address) as it stands when the pod is
  composed (no key of its own), on the **dev container** of every env pod. The worker renders its
  `kc` help footer and the per-env `CLAUDE.md` preamble's manual pointer from it, and **omits either
  entirely when the variable is absent** — which is a tool sidecar, whose platform env block excludes
  it deliberately, or a pod composed while KubeCoder had no address.
- **`HOME` (`/home/<user>`) *is* the single shared ZFS home** mounted into every env pod
  (D061) — `~/.claude` (the one shared claude.ai credential + transcripts) and `~/.claude.json`
  (incl. the operator's MCP config) live there, durable across pods, with no per-env mount and no
  sync. Overlays layer on top of it (D096): `.local` arrives as an ImageVolume (D075), and a
  controller-derived set of dirs — the three `.vscode-*` server dirs and `.vscode-cli-data`, plus
  whatever the env's profile, the manifest and the selected toolchains declare — is **per-env
  persistent** host storage. `.kube` alone is a per-pod `emptyDir`, fresh on every pod start.
- **No status-file env var** (D099): there is **no `KUBECODER_STATUS_FILE`** — `GET /status`, served
  from live in-memory holders, is the **only** status surface (the controller pulls it into a
  cache). The worker daemon's durable state lives in a **private per-env directory** at the **fixed
  literal** `/var/lib/kubecoder-worker` (a mount both halves agree on, not an env var); the
  controller provisions/chowns/lifecycle-manages `<env-id>/state` there and **writes nothing** into
  it. It reads exactly one thing out of it, and only where no worker can answer: the session
  registry below, for an environment it holds no worker-status entry for (D099 as narrowed). While a
  worker answers, the directory is not read at all. Its sole occupant is the **runtime-state
  registry** `runtime-state.json`, carrying the multi-session `RuntimeState` shape (`{ "sessions": [
  <SessionEntry>, … ] }`, each entry `name` / `sessionId` / `cwd` / `lastActivityAt` / `status ∈
  {running, was-running}` / optional `wasWorking` / optional `wasWorkingShell` / optional
  `nudgeQueued` / optional `nudgeExclusion` / optional `title` / optional `transcriptMtime` /
  optional `transcriptSize`). `lastActivityAt` stores the **last folded derivation, else the seed**:
  every Claude turn boundary folds the derived last-message instant onto the row ([Turn-boundary
  poke](#turn-boundary-poke)), and a row no boundary has reached yet still carries what it was
  seeded with — the create's wall-clock, replaced by the `SessionStart` hook's stamp when that
  reports. It is the durable **copy** of the live view's field, never its source: the surfaces
  derive per call and fall back to this only where no transcript resolves. `wasWorking` is the
  worker-internal **restore-nudge evidence**: `true` when the session was still working at the
  moment the pod went down. **Absent means it was not working** — a row written before the field
  existed and a row whose evidence could not be established read alike, so the miss is always the
  harmless one. `wasWorkingShell` qualifies a `true` `wasWorking`: `true` when the session's turn
  had finished with a background shell still running, `false` when a turn was in flight. **Absent
  reads as a turn in flight**, so a verdict a worker from before the field recorded nudges and
  counts as it always did. `nudgeQueued` is the session's own **queued nudge**: `true` when the
  session asked, ahead of a restart it expected to cause, to be nudged at the next boot. **Absent
  means no nudge is queued**, so a row written before the field existed degrades to no nudge on the
  same terms. The boot restore consumes and clears all three; none ever surfaces north of the
  registry (no `SessionView`, no status snapshot). `nudgeExclusion` (`{ "lastUsedAt"?: <datetime>
  }`) is present while a restore nudge sent on background-shell evidence is kept out of the
  environment's [`activity`](#get-status--detail): the restore that sends that nudge sets it,
  recording the session's newest transcript message before it as `lastUsedAt` (absent when none
  resolves). It holds across later restores until the session has a turn of its own — a prompt after
  `lastUsedAt` other than the interrupted nudge's wording — which clears it; a queued nudge clears
  it too. **Absent means no exclusion is in effect.** It is worker-internal like the evidence
  fields. `title` is the row's **derived display label** — the durable copy of what
  `SessionView.title` carries on the live list. **Absent means no title has been established**, and
  the reader falls back to the entry's `name`, matching the worker's own never-empty rule; a
  registry file written before the field existed therefore reads as name-titled rows until the
  worker rewrites them. `transcriptMtime` / `transcriptSize` are the transcript file's modification
  time and byte size as of the derivation this row's `title` came out of — the pair the worker's
  in-memory title memo is keyed on, stored so a title can be told stale against a `stat` alone
  rather than by re-parsing a transcript that has no size bound. They date the **derivation**, not
  the title, so they carry meaning beside an absent `title` as well: a derivation that resolved no
  label is still a derivation. **Absent means the row cannot be qualified** and is re-derived; like
  the two evidence fields, neither ever surfaces north of the registry. The exact file path and its
  atomic IO are the worker's own; this contract owns only the shape it serializes.
- **Secret env vars named by the manifest**: the manifest's `secrets:` maps
  `ENV_VAR_NAME → catalog-name` (e.g. `OPENAI_API_KEY → openai-api-key`); the controller injects each
  as that env var via `secretKeyRef` against the catalog Secret
  (D031) — the app sees exactly the names it expects, with no glue layer.
- **Secret files named by the manifest**: each catalog key the manifest lists under `secretFiles:`
  is the file `/run/secrets/<key>` — one read-only Secret volume over the catalog Secret, in
  memory, mounted whole (no `subPath`, so a rotated key reaches the running pod) on the dev
  container and every tool/toolchain sidecar and on no other container; root-owned, mode `0440`,
  its group the env uid's through the pod's `fsGroup`. A listed key is no variable of the
  manifest's own (a manifest naming it as a `secrets:` value too is refused at parse); the
  deployment's `controllerConfig.secrets` and the `github` level's `GH_TOKEN` still project theirs.
  The worker is not told about these files, and the recovery pod carries none.
- **Deployment-wide secret env vars**: the deployment's `controllerConfig.secrets` maps
  `ENV_VAR_NAME → catalog-name` the same way, and the controller injects each entry onto **every**
  env's dev container by the same `secretKeyRef`, with nothing in the manifest. A name the manifest
  itself declares — in `secrets:` or in `env:` — is the manifest's: the dev container carries the
  manifest's entry for it and not the deployment's. No sidecar carries these variables, and the
  recovery pod carries none of them.
- **Deployment-wide plain env vars**: the deployment's `controllerConfig.env` maps
  `ENV_VAR_NAME → value`, and the controller sets each entry on **every** env's dev container as a
  plain value, with nothing in the manifest. A name the manifest itself declares — in `secrets:` or
  in `env:` — is the manifest's, as above, and no sidecar carries these variables; unlike the
  deployment's secrets, the recovery pod carries them too.
- **Tunnel env**: `VSCODE_CLI_DATA_DIR` (→ the **per-env persistent** `~/.vscode-cli-data`
  overlay, so the CLI's `code_tunnel.json` tunnel identity survives the pod —
  D188), `VSCODE_CLI_USE_FILE_KEYCHAIN=1`, `VSCODE_CLI_DISABLE_KEYCHAIN_ENCRYPT=1` (D042). The
  shared persisted login the worker seeds from / writes the first login back to is
  `~/.vscode-cli-shared` **in the shared home**, derived from HOME rather than its own env var
  (D061).
- `GH_TOKEN` / git credential-helper material for the `github` level.

### The worker app is mounted in, not baked (D121)
The worker ships as its own `scratch` image that is **never run**, and its image **root is the
binaries directory**: the controller declares it as a Kubernetes **ImageVolume** mounted
**read-only** at `/opt/kubecoder/bin` on the dev container, carrying `worker` (the static Go binary)
plus build-time relative symlinks to it — `kc`, `cexec`, `cexecd`, `kanikod`, `renderpolicy` and
`imagebuilder/kaniko`, as the layout table in
[binary-modes.md](../../worker/docs/binary-modes.md#packaging-and-delivery) lists them.
`basename(argv[0])` selects the mode (D125) — `worker` the daemon, `kc` the in-pod CLI, `cexec` the
exec shim — so `/opt/kubecoder/bin` leading `PATH` is what makes the CLIs reachable. The packaged VS
Code session-restore extension is a **second** ship image, mounted at `/opt/kubecoder/share`, where
the worker resolves it relative to its own executable (`../share/extension.vsix`, D095). Neither
takes a `subPath` — this cluster silently ignores it on an ImageVolume — so each image root lands
whole at the path its contents belong at and `/opt/kubecoder` itself is an ordinary dev-container
directory holding the two as siblings. There is **no** worker-staging init container and no
`emptyDir` copy: updating the agent republishes those images and does not rebuild the dev image.

### Lifecycle (pod spec, kubelet) — note what's NOT here
- **Entrypoint:** the dev container runs `/opt/kubecoder/bin/worker` by absolute path with no
  subcommand. It does the gating setup (github auth → render `CLAUDE.md` → restore/launch Claude in
  tmux from `cwd` → any tunnel steps), then serves this API and holds the pod open. It configures the
  Claude **`SessionStart` hook** that reports each started session to the worker's **localhost**
  control surface (`POST /local/sessions/started`, above — D099); the daemon folds the report into
  the per-env runtime-state registry and, on a restart, restores **every** registry row — `claude --resume
  <id>` when the row carries a `sessionId`, a fresh session when it does not or the resume fails,
  never `--continue` (D041, D049). An **empty** registry restores nothing — the step completes and
  the env reaches Ready with no sessions. The controller clones the repos; the worker does not
  (D045).
- **No preStop sync hook, no archival** (D061) — the shared ZFS home is durable, so there is nothing
  to archive. A graceful SIGTERM stop of Claude/tunnel is fine but not load-bearing.
- Service sidecars (`postgres`/`opensearch`/`minio`) are native init-containers with
  `restartPolicy: Always`, composed by the controller from YAML — not the worker's concern.
