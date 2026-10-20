# The headless-drive CLI (`kc session` toolset y)

The `kc session` category carries five **headless-drive** verbs that do what the retired
`claude_session.py` did, done right: create a headless (programmatic) session, drive it synchronously, inspect it, end
it. They are flat under `kc session` (no `headless <verb>` nesting) and dial the worker's **localhost
sub-path** (`127.0.0.1:44556`) through `localclient` — they add **no** worker→controller surface
(D002). This is the CLI-shaped consumer of the one headless drive primitive (surface z); the MCP-shaped
consumer is separate, and two worker endpoints have **no** CLI command of their own: the response
SSE, which `send` reads inside its own flow and in the default format alone, and `log`. `internal/sessioncli` holds the decision logic; `internal/localclient` the client.

`create-headless`/`interrupt`/`status`/`end` are ordinary buffered calls; `send` is the flagship
synchronous path.

## The verbs

- **`kc session create-headless [--cwd P] [--resume ID] [--agent A] [--model M] [--reasoning-effort E] [-e|--env NAME=VALUE]… [--disable-slash-commands] [--strict-mcp-config] [--enable-cross-session-messaging] [--mcp-config V]… [--disable-fleet-admin] [--sandbox] [--sandbox-writable-dir D]… [--sandbox-ro-cwd]`**
  — POST `/local/sessions/headless` and print the assigned name. Every flag is threaded verbatim into
  the create request; the nullable ones are set **only when changed** (an unset flag stays nil → the
  worker's env default), and `--cwd` is sent unvalidated — the worker's `ResolveLaunchCwd` owns it.
  `--agent`/`--model` are load-bearing; `--reasoning-effort` (renamed from the round-1 `--effort`) is
  here for parity.
  `-e`/`--env` is a **repeatable** `StringArray` (never comma-split — a VALUE may contain `,` or `=`)
  passing env vars through to the spawned `claude`. Two rules refuse a token, both a **usage error →
  exit 2** raised in the CLI layer **before any request**: a **malformed** token (no `=`, or an empty
  NAME), and a NAME under the platform's own **`KUBECODER_`** prefix
  ([env-var-naming.md](../../../docs/conventions/env-var-naming.md)). The prefix rule is the whole
  prefix rather than a list of names, so `KUBECODER_SESSION_NAME` — which the worker injects at launch
  and the `SessionStart` hook keys its report by — is covered along with `KUBECODER_ENV_TOKEN`,
  `KUBECODER_CONTROL_TOKEN` and `KUBECODER_CONTROLLER_URL`. It tests the NAME, not the token, so
  `MY_KUBECODER_VAR=…` passes and a bare `KUBECODER_=x` does not. Either refusal prints the command's
  **own** `invalid --env "<token>": <reason>` line on stderr — the offending token, and the wording of
  the rule that refused it — with **no** usage block (unlike a wrong positional count or a bad flag,
  which cobra rejects and prints *with* the usage block; see
  [../cli-exit-codes.md](../cli-exit-codes.md#no-rejection-is-ever-silent)).
  **The prefix refusal is the worker's too; the malformed-token one is the CLI's alone.** The
  headless-create route refuses a NAME under `KUBECODER_` itself — `400 validation-error`, no
  session created ([worker-api.md](../../../docs/api/worker-api.md)) — so a client posting the route
  directly is bound by that rule. It does not check a token's shape: it accepts a malformed token,
  and the spawn drops it silently. The fleet MCP adapter's `start_headless_session` checks both
  rules before calling ([session-tools.md](../../../mcp-server/docs/session-tools.md)).
  The vars persist on the session and are merged onto the worker's own process
  env at **every turn's** spawn with the **pass-through winning** over an inherited same-name var, and
  **`CLAUDECODE` is always stripped** — even when passed via `-e` (the nesting-detection carve-out), so
  the nested `claude` still looks like a fresh top-level session.
  `--disable-slash-commands`, `--strict-mcp-config` and `--mcp-config` carry the three same-named
  `claude` flags into the spawned argv ([headless-engine.md](headless-engine.md) holds the emission
  rule); `--enable-cross-session-messaging`, `--disable-fleet-admin`, `--sandbox`,
  `--sandbox-writable-dir` and `--sandbox-ro-cwd` are create knobs with no same-named `claude` flag
  behind them. The six booleans have **no unset state** — absent is `false` — so they read straight
  off the flag set with no `Changed` check. For `--disable-slash-commands` and `--strict-mcp-config`,
  `false` means the flag is not passed; for `--enable-cross-session-messaging` the polarity is
  **inverted**, and `false` is what makes the worker pass `claude` the settings that refuse inbound
  peer messages and deny peer discovery, on every turn of the session. Absent therefore leaves the
  protection on. `--disable-fleet-admin` spawns every turn without the environment's fleet tools and
  their credential; `--sandbox` boxes every turn in a write scope, which `--sandbox-writable-dir`
  (repeatable, each an absolute path) widens and `--sandbox-ro-cwd` narrows, each of the two implying
  `--sandbox` ([headless-engine.md](headless-engine.md#a-boxed-session)). `--mcp-config` is a
  **repeatable** `StringArray` like `-e`/`--env` (never comma-split — a VALUE may be inline JSON
  carrying `,` or `=`; order and duplicates are preserved) and is the one create knob the CLI does
  not check at all: a filesystem path and inline JSON are both legal, so `kc` passes the string
  through and lets `claude` reject a bad one. It raises no refusal of its own, and neither do the
  sandbox flags, which the worker judges, so the two `-e/--env` rules above stay this command's only
  CLI-layer refusals. A create the worker refuses — a sandboxed one on a pod composed without the
  sandbox profile, a scope it cannot hold — exits 1 with `failed to create headless session:` and the
  worker's own title, which states the cause (`localclient.RefusalError`); any other
  failed create prints the generic retry-or-restart line.
- **`kc session send <name> [--prompt-file F] [--response-file F] [-v|--verbose]`** — the **synchronous**
  send (below).
- **`kc session interrupt <name>`** — POST `.../interrupt` (204). **Headless-only.**
- **`kc session status <name> [--output=json]`** — render the unified status snapshot, **both kinds**
  (below).
- **`kc session end <name>`** — DELETE `/local/sessions/{name}` (204). **Both kinds**, idempotent.

## `send` — the synchronous contract

`send` reproduces the retired `claude_session.py`'s operator I/O:

1. **Read the prompt** from `--prompt-file`, else stdin. A TTY stdin with no `--prompt-file` is the
   "no prompt provided" error (a redirect/pipe is read whole) — mirroring `_read_prompt`.
2. **Confirm the target is headless** via a `GET /local/sessions/{name}` status precheck, so `send`
   acts **only** on a headless session and never touches the message endpoint for an interactive/unknown
   name ("never acts"), printing a distinct honest line for each.
3. **Read where the log ends** — a log frame carries no turn, and the condensed log accumulates across
   turns, so a stream read from offset 0 would replay every earlier turn's lines as this one's. A
   bounded probe opens `.../response?offset=0&waitMs=0`, prints nothing, and keeps the last log or
   message frame's offset; `waitMs=0` suffices because the worker replays the log to its current size
   before the bound ends the stream, on the last turn's buffered `result` or, before any turn has
   finished, on `incomplete`. An empty log yields no frame, so its end is 0. A probe that fails (a
   `404`, an open error, a stream closed before either end frame) is a nonzero exit before anything
   is sent. Two senders racing between the probe and the POST would shift the boundary; single-sender
   use never does.
4. **POST the message** (`.../messages` → 202). A `409 session-busy` is a distinct nonzero exit — never a
   silent success.
5. **Consume the response SSE from the probed offset to the terminal result**: the answer prints to **stdout** (or
   `--response-file`); each condensed **log** line prints to **stderr only under `-v`** (`drainStream`'s
   `verbose`), and a **message** frame prints nothing at all. On a **dropped** stream it
   re-opens `.../response?offset=<last-seen>` and continues — the on-disk offset is the cursor, advanced
   past log and message frames alike, so no frame is lost or duplicated; a persistent failure exits
   nonzero rather than hanging.
6. **On kill** (SIGINT/SIGTERM) it POSTs an **interrupt** before exiting so a killed send never strands a
   busy turn (mirrors the `KeyboardInterrupt → _kill_process` path); a kill during the probe has sent
   nothing, so it exits without one.

An **error/interrupted** terminal result writes to stderr and exits nonzero, and the `--response-file`
is left unwritten (mirroring the Python script's non-zero-turn behaviour).

### The streaming-client invariant (M-R3)

The response SSE **must not** be read through `localclient`'s shared buffered client — an
`http.Client{Timeout: 10s}`. Go's `http.Client.Timeout` is a **total** wall-clock deadline covering
body reads and never resets, so that client would abort the SSE at 10 s on essentially every real turn,
and 10 s is **under** the worker's 20 s keepalive — structurally defeating the heartbeat guarantee. So
`StreamResponse` uses a **dedicated** `http.Client` with **no total `Timeout`** (`Timeout: 0`) plus a
context-refreshed **idle deadline** (`streamIdleTimeout`, 30 s > the 20 s heartbeat): every frame — a
data frame **or** a `: keepalive` comment — resets the deadline, so a quiet-but-alive stream survives
indefinitely and only a genuinely stalled connection (no bytes past the deadline) fails. The headless
drive verbs keep the shared 10 s client. This mirrors the controller's dedicated-streaming rule.

The invariant is regression-pinned two ways: a **positive** test drives the real consumer against a
server that trickles heartbeats and delivers the result **past 10 s wall-clock** (a buggy shared client
would abort at 10 s), and a fast **negative** test injects a tiny idle deadline so a stalled connection
fails promptly (`SetStreamIdleTimeout`).

## `status` — the render

`status` fetches the unified `StatusSnapshot` and renders human-readable by default:

- **Shared header** — `name`, `mode` (interactive/headless), a **state** line, the `cwd` (relative-under-
  `/work`), the relative `lastActivityAt`, and the session's `title` (the worker-derived display
  label, [session-title.md](session-title.md)) — rendered for both kinds, verbatim.
- **Interactive** — the state is `Connected` when a tmux client is attached (the snapshot's `attached`,
  from daemon-side tmux-attach detection), else `Not connected`.
- **Headless** — the state is `Working` when a turn is in flight (status `busy`), else the plain status;
  plus the load-bearing headless facts `status` / `turn` / `sessionId` / `agent` / `model`.
- **`--output=json`** emits the `StatusSnapshot` contract shape verbatim (no human decoration) for a
  parseable form.

Every rendered field exists on the flat `StatusSnapshot` (which carries `name`/`mode`/`cwd`/
`lastActivityAt`/`title` for both kinds); the render references no field the model lacks.

## Exit codes

See [cli-exit-codes.md](../cli-exit-codes.md#per-command-codes). In brief: **0** success · **1** a
generic runtime failure, a create the worker refused included · **2** usage · **3** (`send`) session-busy · **4** the name can't serve this op
(unknown, or interactive for a headless-only op) · **130** (`send`) killed, after firing an interrupt
once the message is sent.

## Testing

The decision logic is covered against a fake `localclient.DriveClient` (no real network): create prints
the name; `send` is synchronous, errors on 409-busy and on an interactive/unknown name, reads the prompt
from `--prompt-file` and stdin, reads from the probed end of earlier turns' log and never sends
when the probe fails, reconnects from the last offset on a simulated drop, and fires an interrupt on a
simulated kill; `status` renders both kinds and `--output=json`. The **real** streaming
consumer is exercised directly against `httptest` for the M-R3 pair. See [testing.md](../testing.md).
