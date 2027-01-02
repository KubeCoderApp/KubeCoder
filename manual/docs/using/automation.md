# Automation — MCP and headless sessions

Machines get their own doors into KubeCoder — three of them:

- **The MCP adapter** — a network service that exposes KubeCoder's environment, project, session,
  timer and file operations as MCP tools. This is how an autonomous agent drives KubeCoder from outside
  any one environment: creating environments, running builds and tests in them, holding Claude
  conversations with them, scheduling prompts for them. Its client is usually outside KubeCoder altogether, but it does not have to be — an
  environment granted [`fleetAdmin`](../reference/config-yaml.md#capabilitiesfleetadmin) is handed
  the adapter too, and its agent drives the fleet through the same tools.
- **Headless sessions from `kc`** — inside an environment, a script (or an agent) creates a Claude
  session with no terminal, sends it a prompt, and reads the answer from stdout.
- **The in-pod MCP tools** — the two small tools an agent *inside* an environment already has: one
  for reaching you, one for asking to be resumed after a restart.

The first two compose: an MCP client can itself create and drive headless sessions through the
adapter — the same headless sessions `kc` drives from within the pod.

**Two of those are MCP servers, and they are not the same thing.** The **adapter** is the one you
point a client at: a service in the cluster, reached with a bearer token or an OAuth sign-in,
thirty-seven tools for driving *any* environment or project. The **in-pod server** is a loopback service
inside each environment, wired into that environment's own Claude automatically, carrying two
tools. You never configure the second, and neither one carries the other's tools — so keep them
apart when reading anything about "KubeCoder's MCP tools". What separates them is which tools they carry and
what credential reaches them, not where the caller sits: a `fleetAdmin` environment's Claude has
both at once.

The automation surface covers environments, their files, projects, sessions and timers — not everything on
[the Telegram page](telegram.md) has a counterpart here. There is no capacity view (a create that
does not fit is simply refused, with the reason in the error), nothing for
[the clients that hold a credential](telegram.md#clients-that-hold-a-credential), and no control for
either way of attaching a human's editor: no tunnel control ([the tunnel page](../behavior/tunnel.md)) and none
for [SSH](../behavior/ssh.md). Both are deployment-wide — on for every environment or for none — and
an environment read reports the state of each, so a client can tell whether either is reachable.

## The MCP adapter

### Pointing a client at it

The adapter speaks MCP **Streamable HTTP** at the path `/mcp`. The server is stateless and answers
each tool call as an event stream (`text/event-stream`): the headers go out at once, a keepalive
comment follows every 15 seconds while the tool runs, and the result arrives as one event that ends
the stream. A request must accept both `application/json` and `text/event-stream`, as every MCP
client's does. There is no session affinity to arrange, and no server-side notifications to consume
— results come from calling tools, never from a push.

**Where it is reachable:**

- **From inside the cluster** — `http://kubecoder-mcp:8080/mcp` from KubeCoder's own namespace, or
  `http://kubecoder-mcp.<namespace>.svc.cluster.local:8080/mcp` from another, `<namespace>` being
  KubeCoder's.
- **From your network** — at `http://<address>/mcp`, where your deployment gives the adapter an IP
  address. KubeCoder's own chart does so by default: it is the address of the Service
  `kubecoder-mcp-external`, which `kubectl get services` lists.
- **From outside** — at `https://<hostname>/mcp`, if your deployment publishes a public hostname for
  the adapter.

Without either it is in-cluster only, and it is never reachable at `kubecoder.example.com`.

Five more paths answer at that same address, and none of them takes a credential: `/` is a one-line
page reading *KubeCoder MCP connector*, so opening the adapter's hostname in a browser shows what you
have reached; `/favicon.png` and `/favicon.ico` both serve KubeCoder's logo; and `/healthz` and
`/readyz` each answer `{"status": "ok"}` as soon as the adapter is serving, which is what a monitor
or an uptime check can watch. The adapter carries that logo in the MCP handshake too, so a client
that shows an icon for each server it connects to has one for KubeCoder.

**How you authorize at `/mcp`.** A deployment can offer either of these, or both:

- **A bearer token.** Every request to `/mcp` carries `Authorization: Bearer <token>`, and a missing
  or wrong token is a `401`. The token lives in the `kubecoder-mcp-auth-token` Secret alongside the
  adapter. This is the path for a client that cannot sign in interactively — a script, or an agent
  running unattended in the cluster.
- **An OAuth sign-in**, where your deployment has been given an authorization server to trust. A
  client that speaks OAuth — a hosted MCP connector, say — asks the adapter where to sign in, and
  then sends you through that sign-in. Your account has to be one the adapter admits: until it is
  listed, a perfectly good sign-in still comes back `401`, and nothing is listed to begin with.
  Arranging all of that — the authorization server, the chart values and the connector's own
  settings — is [its own page](mcp-oauth.md).

As a client configuration, the token path is, in the common `mcpServers` JSON shape (Claude Code's
`.mcp.json` among others):

```json
{
  "mcpServers": {
    "kubecoder": {
      "type": "http",
      "url": "http://kubecoder-mcp:8080/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

A connector that signs you in has no header to fill in: give it the adapter's public URL and
complete the sign-in it prompts for.

Treat both doors with respect: behind them, the adapter holds a controller credential of its own that
is every bit as unrestricted as the Telegram bot's. A client of the adapter can create and delete
**any** environment and, through sessions, push code. Whoever gets past the north side gets all of
that — the token holder and every admitted account alike — so publishing a hostname for the adapter
puts every one of those operations one credential away from the internet.

### The tools

Thirty-seven tools, in five families. Every tool that acts on an environment names it with an explicit
`env` argument — the environment id — so nothing depends on a "current environment" or any other
ambient state. Three kinds of tool take none: `list_environments`, which targets no single
environment; `create_environment`, whose environment does not exist yet and which names a repo
instead; and the [timer tools](#timers) and [`run_prompt`](#prompt-runs), which name a repo or a
timer, because a timer or a prompt run belongs to a project rather than to one of its environments. When the controller refuses an operation (the node
is at its environment limit, the environment is in the wrong state for the verb), the tool call
fails with the refusal as its error text — the calling model sees it as the tool's own rejection and
can react to it.

**Environments** — the same vocabulary as the Telegram card:

| Tool | Does |
| --- | --- |
| `list_environments` | list the environments, optionally filtered by status, repo and/or managing client — a headline per environment in `items`, beside `unprojectable`; see below |
| `get_environment` | one environment's full current state — everything the other tools leave out |
| `create_environment` | create an environment for an `owner/name` repo, optionally as the automation's own (`managed`) and under a display name (`name`), both below — provisioning is async, so pass a `wait` (below) or poll `get_environment` |
| `delete_environment` | delete an environment; one that is already gone counts as success |
| `stop_environment` / `start_environment` | graceful stop / start back up |
| `kill_environment` | force-stop an environment whose graceful stop is stuck |
| `reset_environment` | wipe and rebuild from the configuration ([what that destroys](../behavior/lifecycle.md#reset)) |
| `rename_environment` | set, change, or clear the display name (the empty string clears it) |
| `restart_environment` | apply a running environment's current `.kubecoder/config.yaml` by recreating its pod ([restarting an environment](../behavior/restart.md)) |
| `cleanup_repo` | delete every leftover repository copy an environment reports — there is no per-copy selector |

`list_environments` answers with two fields rather than a bare list: `items`, the environments it
read, and `unprojectable`, the ids of environments whose record is present but could not be read on
this call. An id in `unprojectable` is missing from `items` and is **not** gone — the next call
reads it again. The filters narrow `items` only: an environment that could not be read carries
nothing a filter could match, so it stays in `unprojectable` whatever you filter for.

An item is a headline, enough to pick the environment you want without a call per environment:
`env_id`, `name`, `managed_by`, `repo`, `status`, `status_reason`, `setup` — its `overall` state and
the names of the steps that failed (`failed_steps`), null until the environment has reported a
setup — and `issues`, each open issue's `severity` and `title` — and `last_env_activity`, below.
Everything else is `get_environment`'s.

**`managed_by` is the client that manages the environment**, null for one no client manages.
`create_environment` with `managed` set records the caller as the new environment's manager, and
every caller of this adapter is the one client `mcp`, so that is the name it records and the name
the `managed_by` filter takes to list them — matched exactly, without regard to case. There is no
filter for the unmanaged ones.

- **It is set once.** Nothing changes or clears it afterwards: a stop, start, restart, rename or
  reset keeps it, and revoking the client leaves its name on what it managed.
- **It marks the environment as that automation's own.** No [timer](#timers) or
  [prompt run](#prompt-runs) ever picks a managed environment, and the
  [desktop extension](vscode-desktop.md#which-environments-the-list-shows) leaves one out of its
  default list while nothing is wrong with it.
- **It guards nothing.** Any client may still stop, reset or delete a managed environment. One
  another client manages is that client's to tend: leave it alone.

**`name` gives the new environment its display name from the start**, with the rules
`rename_environment` applies: trimmed, at most 64 characters, no control characters, and no name
another environment already shows — its name, or its id where it has none — compared without
regard to case. A name that breaks a rule fails the call, a taken one as `name-conflict`, and
nothing is created. Omitted, null or blank, the environment has no name and its id stands in.

**`last_env_activity` is when the environment was last used**, the field to filter on when you look
for environments nobody is using. `get_environment` carries it too, as `lastEnvActivity`.

- **While the environment is in use, it is the time of your call.** In use means a VS Code window is
  connected to it, an SSH or SFTP session is open on it, or a Claude turn is running in any of its
  sessions — a headless one, such as a timer run's, as much as yours.
- **Otherwise it is the last time the environment was in use**: the last moment a window was
  connected, the end of the last SSH session, or the newest message in any of its sessions.
- **A restart is not use.** Stopping, starting or restarting the environment moves nothing, and
  neither does a session coming back after a restart — unless it comes back to finish a turn that
  was running when the environment went down, or to carry on after a restart it asked to be resumed
  from.
- **A turn waiting on you is not use.** A session parked on a question or a permission prompt counts
  only through its last message.
- **A window that goes away without closing stops counting within about three and a half
  minutes**, whether the laptop went into standby or the network dropped: a window gets three
  minutes to answer, because one left in the background answers only about once a minute and is
  still in use. A Remote-SSH window is an SSH session as
  well, though, and an SSH connection that dropped uncleanly can stay open for several minutes —
  around a quarter of an hour — before the environment notices it is gone. Until then the
  environment reads as in use, and the moment the connection drops is then its last use.
- **What the environment cannot see does not count**: a `kubectl exec` shell, or files reached over
  the file share.
- **`null` means no use has been recorded yet.**

**An operation answers with what it did, not with the environment.** Read the environment with
`get_environment` when you need it; the operations answer tersely:

- `delete_environment`, `stop_environment` and `kill_environment` return `{}`.
- `rename_environment` returns `{old_name, new_name}` — `null` for no name, which is what clearing
  leaves.
- `cleanup_repo` returns `removed_copies`, each `{kind, repo, location}`, and `[]` when there was
  nothing to remove. A copy whose location the controller will not delete is left in place and fails
  the call, but the others are removed anyway, and the error names the copies removed and those
  left in place.
- `create_environment`, `start_environment`, `reset_environment` and `restart_environment` return
  `{env_id, name, wait_ended, status, status_reason, failed_setup_steps, error_issues}`.
  `wait_ended` is how the wait below ended. `failed_setup_steps` lists each failed setup step's
  `name` and `output`, and `error_issues` the titles of the environment's error issues — both filled
  whenever the environment has such a failure, whatever `wait_ended` says.

`restart_environment` has no mode to choose and nothing to leave behind: the environment and the
wait below are all it takes. It is the bot's **Restart** button, and it validates the configuration
before it stops anything — a file the controller refuses comes back as the tool's error, with the
composition problem in it, while the environment carries on running.

**Waiting for an environment instead of polling for it.** Five of these tools —
`create_environment`, `start_environment`, `restart_environment`, `reset_environment` and
`get_environment` — take a `wait` and a `wait_ms`. With a `wait`, the call answers when the
environment has reached the state you named rather than the moment the operation is recorded, so a
script waits at the door instead of calling back every few seconds. `wait` is one of:

- **`none`** — the default: answer immediately, with the environment as it reads at that instant.
- **`ready`** — the environment is `running`: its pod is up, and a session can be started in it.
- **`settled`** — `ready`, plus the environment has reported back on its
  [setup commands](../reference/config-yaml.md#setup) and they have finished, whether they all
  succeeded or one failed. Wait for this before running a build or a test: setup is what installs
  what they need.

A waiting call **blocks**, for as long as its budget, and ends one of three ways:

- the state you named is reached;
- the environment reads `error`, `stopped` or `deleting`, which answers **at once** — none of them
  comes up without another operation, so there is nothing to wait for;
- the budget runs out first.

Only the first means the environment is there. On the four operations the reply says which you got,
in `wait_ended`: `reached-ready` or `reached-settled` for the first, `failed` for the second
(`status` says which of the three), `expired` for the third — and `no-wait` when you asked for none.
A failed setup step does not make it `failed`: setup is advisory, so a step that failed turns up in
`failed_setup_steps` on a `reached-settled` answer. An `expired` wait is a normal answer and not an
error: to keep waiting, call `get_environment` with a wait — not the operation again, which would
run it a second time.

`get_environment`'s reply marks none of this, so read the environment it carries rather than the
call having returned. `ready` is the `status` field reading `running`. `settled` is that plus a
`setup` block in the reply and `setupRunning` reading `false`: `status` reads `running` whether setup
finished or the budget ran out under it, and `setupRunning` reads `false` before the environment has
reported any setup at all, so the check is both. A spent budget is a normal answer here too: call
again.

`wait_ms` is that budget, in milliseconds. It defaults to **15 minutes** and is capped at **60**; ask
for more and it is cut to the cap rather than refused, so a wrong number costs you an early answer
instead of a rejected call.

On the four operations — create, start, restart and reset — the wait watches the environment *that
call* brought up. It matters most on `restart_environment`: without a wait, the `status` it reports
is the one from before the restart, which still reads `running` while the outgoing pod is being
taken down.

**Setup output comes only when you ask for it.** `list_environments` carries none — only the names of
the steps that failed — and `get_environment` carries it only when you pass
`include_setup_output: true`. Without that, every step keeps its name and its status — a failed step
is visible without its output — and its `outputTail` comes back **empty**, so an empty tail means
output that was held back, not a command that printed nothing. The four operations carry the output
of a step that failed, in `failed_setup_steps`, and of no other.

**The image check comes only when you ask for it, too.** Pass `include_image_drift: true` to
`get_environment` and the reply's `imageDrift` says which of the running pod's images are older than
their tag. `stale` lists the images whose tag now points at another image than the one the pod was
started with; `unchecked` lists those the registry did not answer for, which is no verdict either
way. Each entry is `{kind, name, image}`: `kind` is `container` or `image-volume`, `name` is that
container's or volume's name in the pod, and `image` is the repository and tag. After a
`restart_environment` with a wait, both lists empty means the new pod runs the image each tag points
at now, which is how a driver checks that a restart picked up a new image. An environment with no
pod answers both empty, and an image the controller could not pin to a digest when it started the
pod is in neither list. Each such call asks the registry about every image, which can take about
five seconds, and leaves every image in `unchecked` when the registry does not answer. Without the
flag, `imageDrift` is `null` and the registry is not asked.

**Projects** — `.kubecoder/project.yaml`'s entry points, run remotely:

| Tool | Does |
| --- | --- |
| `list_projects` | the components commands can run in — `{project, description, cwd}` rows; a `repo` field joins a row only when the same project name appears in more than one of the env's repos. It answers for a stopped environment too; [which repositories it reads](../reference/project-yaml.md#who-reads-it) |
| `build_project` / `test_project` / `lint_project` / `setup_project` | run the matching `kc project` verb, in one component or (with no `project`) all of them |

The four run verbs **block until the command finishes** — minutes, for a slow build — and then
return the result. A command that ran and **failed** is a normal result with `ok: false`, not a
tool error; only infrastructure problems (environment not running, an unknown component) surface
as errors. A `build`, `test` or `lint` in which **nothing ran** — no repository had a statement for
that verb in the scope you asked for — is a normal result too: `nothingRan: true`, exit code 3 and
`ok: false`, which is neither a pass nor a failure. Where some repositories ran, the result is
theirs. The result's `output` is the same terse `[  OK  ]` / `[FAILED]` transcript
[`kc project`](../reference/cli/kc-project.md) prints, and it is always plain text: the colour and
the screen-width alignment a terminal gets are never in it, whatever the environment is running, and
neither are the output tails under passing commands or the footer naming the run's log file.

**Sessions** — the lifecycle both kinds share, plus the headless drive:

| Tool | Does |
| --- | --- |
| `start_session` | start an **interactive** session — the kind Telegram and `kc session` show — optionally already working on a first instruction |
| `start_headless_session` | start a **headless** session — the drivable kind — fresh, or carrying on a conversation you name |
| `list_sessions` | both kinds: `{session_id, conversation_id, title, cwd, status, mode}` per session |
| `get_session` | one session's whole state — those fields and more, below — with an optional wake-on-idle wait (`wait_ms`, **capped at 10 s**) |
| `end_session` | end either kind; ending one that is already gone succeeds |
| `send_session_message` | send a prompt to an idle headless session |
| `get_session_response` | fetch the turn's answer and the session's `conversation_id` (a long-poll — see below) |
| `get_session_log` | the condensed activity log, whole or the first/last N lines |
| `interrupt_session` | stop the in-flight turn; the session stays alive |

Conventions for writing a session client:

- **The `session_id` is the session's name** — `claude`, `claude-2` — the same stable handle every
  `kc session` verb takes. It is *not* Claude's own conversation id; that rides beside it as
  `conversation_id`.
- **`conversation_id` is Claude's own id for the conversation behind a headless session**, and it is
  what carries work across a pod restart: the session does not survive one, the conversation does.
  Read it from `list_sessions`, `get_session` or any `get_session_response` reply — it is null for
  an interactive session, and for a headless one that has neither resumed a conversation nor begun
  its first turn — and hand it to `start_headless_session` as `resume` to pick that conversation
  back up, history intact. Re-read it when you need it rather than storing it once: a `/clear` in
  the session starts a new conversation, with a new id.
- **Say which conversation you meant, and a stale handle is caught.** Every tool that takes a
  `session_id` also takes `expect_conversation_id`. Pass the `conversation_id` you last read, and the
  call is refused — having done nothing — if that handle now names a different conversation, or one
  that has none yet. It is worth passing whenever you hold a handle across time: a restart frees the
  names, so `claude-2` goes to whichever session is created next and an old handle would otherwise
  reach a stranger without complaint. It costs `end_session` one thing: guarded, ending a session
  that is already gone is an error rather than a success, because there is nothing left to check the
  handle against.
- **`title` is what to show a human, and both session tools carry it.** `list_sessions` returns
  `{session_id, conversation_id, title, cwd, status, mode}` per session, and `get_session` those
  fields plus `last_activity_at`, `attached` (an interactive session: whether a terminal is
  attached) and `turn`, `agent` and `model` (a headless session), each null on the other kind.
  `title` is the worker's reading of that session's Claude transcript, and the session's own name
  where there is nothing to read ([titles](../behavior/sessions.md#titles)) — so it is always there,
  from either tool. Branch on the `session_id`; *display* the title.
- **`status` is the field the two do not fill the same way.** From `list_sessions` it is the coarse
  liveness — `running` or `stopped` — on every session listed. From `get_session` it is a headless
  session's own fine status, `busy` while a turn is in flight, and `running` for an interactive one
  whether or not it is still live. A busy headless session therefore reads `running` from the list
  and `busy` from `get_session`, so a client that needs to know whether a turn is running has to
  ask `get_session`.
- **Pick a launch directory with `project` or `cwd`, not both.** `project` takes a `list_projects`
  name and resolves it to that component's folder; a name shared by several components (`root`, in
  a multi-repo environment) is refused with a request for an explicit `cwd`. Passing neither
  launches in the environment's root, and passing both is refused outright.
- **`initial_prompt` gives an interactive session its first instruction.** The environment hands it
  to Claude at launch as the session's opening turn, so the session comes up already working instead
  of sitting idle until someone types into it from Telegram or from a terminal in the pod — which is
  the only other way it gets one, since the drive tools below refuse an interactive session. It is
  one-shot: consumed at launch and never sent again, so a session that later restarts resumes the
  conversation it began but is not given the instruction a second time. `start_headless_session`
  takes no such argument — a headless client creates the session and then sends it a message.
- **`start_headless_session` chooses what the session drives with.** Beyond `env`, `project` or
  `cwd`, and `resume`, it takes `agent`, `model` and `reasoning_effort` — each left to Claude's own
  configuration in the environment when you leave it out — and `env_vars`, environment variables for the
  Claude process it spawns: an ordered list of `NAME=VALUE` strings, called `env_vars` because `env`
  is the environment id on every tool here. It refuses the same two kinds of pair
  [`kc session create-headless`](../reference/cli/kc-session-create-headless.md) refuses, before
  anything is created and with the pair and the reason in the error: a malformed one, and any NAME
  starting with `KUBECODER_`. It answers `{session_id, agent, model}`: the handle, and the agent and
  model the session was launched with — null for one you left out. `start_session` takes none of
  the four and answers the handle alone.
- **`start_headless_session` can also narrow what the session reaches.** `sandbox`,
  `sandbox_writable_dirs` and `sandbox_read_only_cwd` box where the session can write, and
  `disable_fleet_admin` starts it without the fleet tools — the same four switches as
  `create-headless`'s `--sandbox`, `--sandbox-writable-dir`, `--sandbox-ro-cwd` and
  `--disable-fleet-admin`, [described below](#boxing-what-a-session-can-write). All four are off
  unless you set them, and none of them can give a session more than its environment has. A start
  the environment refuses is a tool error naming the reason —
  `controller rejected the request [capability-unavailable, status 409]` where sandboxing is not
  enabled, `[validation-error, status 422]` for a directory that cannot be used — and nothing is
  created. `start_session` takes none of them: an interactive session is never boxed. What stays
  pod-only either way are the flags `kc` hands Claude itself
  (`--disable-slash-commands`, `--strict-mcp-config`, `--mcp-config`) and
  `--enable-cross-session-messaging`: a session that needs one of those is created in the pod.
- **The drive tools are headless-only.** `send_session_message`, `get_session_response`,
  `get_session_log` and `interrupt_session` refuse an interactive session outright.
- **A busy session refuses a send, unless the send asks to join its turn.** `send_session_message`
  returns immediately. To a session that is not working it starts a turn and flips the session busy.
  To a busy one it **errors** with `session-busy`, and nothing is queued — unless you pass
  `mid_turn: true`. The message then joins the turn that is running, as your own words to Claude,
  and that turn's `get_session_response` reply answers it too. When Claude takes the message into
  the work it is doing, that reply comes about 30 seconds after the session's last output; a message
  that arrives as Claude is finishing gets a turn of its own, and its answer lands in the same
  reply. The activity log records each message the turn takes in as a `[received]` line. A
  `mid_turn` send still errors while the turn is ending or being interrupted: collect that
  turn, then send again. If the turn fails or is interrupted after a `mid_turn` send was accepted,
  the message may not have reached Claude; the reply's `state` says how the turn ended.
- **The answer comes by polling — but one poll is usually enough.** `get_session_response` holds
  the connection open until the turn completes, on the same budget the environment waits take: a
  `wait_ms` defaulting to **15 minutes**, capped at **60**, an over-long ask cut to the cap. So the
  ordinary pattern is send → one `get_session_response` call → the whole answer. It returns
  `{turn, state, text, conversation_id}` with `state` one of `done`, `error` or `interrupted` — or
  `running`, meaning the budget expired before the turn finished: call it again. Every reply,
  `running` included, carries the session's `conversation_id` as it stands at that moment, so a
  client that only sends and polls already holds what it needs to resume after a restart.
- **`text` is every message of the turn.** Claude writes as it works — a line before it runs a
  command, a summary when it is done — and `text` holds each of those messages whole, in the order
  written, the answer among them, separated by a line holding only `---` with a blank line either
  side. A turn that answers more than once — one that puts work in the background and picks it up
  again — has every answer in there, so a close-out it wrote early sits beside its parting line
  rather than being replaced by it; several sections never mean the turn is over, only `state` does.
  A `running` reply carries the messages written so far, so a poll that ran out of budget shows how
  far the turn got, and the next poll returns them all again with whatever came since. Messages from
  earlier turns are never in it, and neither are a sub-agent's. When the turn ended with something
  no message said — why it failed — that comes last, as a section of its own. `text` is null while
  there is nothing to show. One exchange is left out: the environment's own question about
  [background work left running](#a-turn-that-leaves-background-work-running).

### A turn that leaves background work running

A turn is not done while work Claude started in the background is still running — a command it put
there, a command that outlived its timeout and was moved there, a sub-agent it did not wait for. The
turn stays `running` until that work ends, whether you poll `get_session_response` or wait on
[`kc session send`](#headless-sessions-from-a-script).

When Claude has given its answer and the session then produces no output at all for a full minute
with such a task still running, the environment writes one message into the session, naming each
task by its id and description:

> [KubeCoder worker] Your turn ended while background tasks are still running: `<id>`
> (`<description>`). This headless session cannot report your answer until they exit. If you no
> longer need a task, stop it with the TaskStop tool. If you are deliberately waiting on it, reply
> WAITING and end your turn.

- **Each task is asked about once.** A task Claude keeps is taken as intended: the turn runs until
  it finishes, and nothing on the environment's side stops the task or ends the turn. Claude Code
  bounds a kept command itself: from version 2.1.285 it stops a background command 30 minutes after
  the command went into the background, or at the timeout Claude gave it (at most 2 hours), and
  tells Claude, whose reply is part of the answer. A sub-agent Claude keeps has no limit but yours —
  `interrupt_session`, or killing the `send`.
- **A sub-agent still working is in practice never asked about**, because it keeps reporting
  progress, so the session is not silent for a minute.
- **The exchange stays out of the answer.** Claude's reply to that message is left out of `text`,
  and out of what `send` prints, wherever the environment can tell it apart from the rest of the
  turn; a reply of exactly `WAITING` always is. What Claude says when a task it kept finishes is in
  there as usual.
- **A task stopped in answer costs about 30 seconds.** The turn reports done some 30 seconds after
  Claude's reply, rather than at once.
- **The activity log records it**, as a `[nudge]` line naming the tasks.

### A call that blocks for minutes

An environment wait and a turn poll both hold the connection open, and either can sit there for the
whole budget you gave it.

**Give your own client a timeout longer than the budget you ask for.** Reached
[from inside the cluster](#pointing-a-client-at-it), nothing between the client and the adapter cuts
a wait short of the hour the adapter allows, so what ends a long call is the budget — unless the
client gives up first. Reached at a **published hostname** instead, the call also crosses whatever
reverse proxy your deployment puts in front of it. A read timeout that counts idle time between
reads does not end the call, because the adapter's keepalive comments reset it. A proxy that caps a
connection's total lifetime ends the call at that cap, whatever budget you asked for. Check yours
before sizing a wait in minutes from outside, or ask for a budget that fits inside it and call again.

A client built on Claude Code needs its per-server `timeout` (milliseconds) raised past the budget
you intend to ask for. That value is its hard limit on one tool call. It also lifts the watchdog
that abandons a call with no response or progress for 5 minutes by default — and a keepalive
comment is neither. In a [`fleetAdmin`](../reference/config-yaml.md#capabilitiesfleetadmin)
environment that timeout is set for you, well above the hour.

**A call held while the adapter restarts ends with an error.** When KubeCoder is redeployed, or its
MCP adapter otherwise shuts down, a call still running five seconds later returns the tool error
*The MCP adapter shut down before this call returned.* Call it again — but if it was an operation
that changes an environment, it may already have taken effect, so read the environment with
`get_environment` before repeating it.

**Do not count on getting control back while it waits.** Claude Code hands a session's own
still-running tool call back after two minutes and delivers the result later as a notification — but
that is conditional, and the shapes automation usually takes are the exceptions:

- **A call made by a sub-agent is never handed back.** The sub-agent blocks until the call returns.
- **A session's own call in an interactive session is handed back**, unless background tasks are off
  — turned off by `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS`, by the setting behind it, or by running in
  an IDE.
- **A headless session hands nothing back** unless `CLAUDE_AUTO_BACKGROUND_TASKS` is set in its
  environment. KubeCoder sets it nowhere; pass it yourself through `start_headless_session`'s
  `env_vars` if you want it.

So size a wait as though it holds the caller for the whole time. In most automation, it does.

### Restarting an environment you are driving

A restart takes the pod down and every session in it with it; the conversations survive, the sessions
do not ([what survives a pod restart](../behavior/sessions.md#what-survives-a-pod-restart)). Carrying
a headless session across one is four calls: read the session's `conversation_id` while the
environment is still up — the last `get_session_response` reply already carries it — call
`restart_environment` with `wait: settled`, create a new headless session with `resume` set to that
id, and send it `continue`.

A tool error along the way names its cause, as
`controller rejected the request [<reason>, status <code>]`, and a drive tool's error adds the next
step on a line of its own. Three reasons matter here, and it is the reason rather than the status
code that tells them apart:

- **`worker-unreachable`** from a drive tool: the pod is away. Poll again.
- **`conflict`**: the environment is not running. Wait for it as above, then resume. If that wait
  answers `error` or `stopped`, the environment did not come back — report it rather than retrying.
- **`session-busy`**: that session is mid-turn and the environment is fine. It carries the same
  `409` status as the case above, which is why the reason is what you branch on.

### Timers

The fourth family manages [timers](../behavior/timers.md) — prompts KubeCoder runs on a schedule in
one of a project's environments — for **every** project. A timer belongs to its project, named by
its `owner/Name` repo, so no timer tool takes an `env`: each run picks an environment when it comes
due.

| Tool | Does |
| --- | --- |
| `list_timers` | every project's timers, or one `repo`'s — a headline per timer, below |
| `get_timer` | one timer whole: its schedule and the `timezone` its `cron` is read in, the prompt, the model and reasoning effort, the next run, the run in flight, the last success and last failure, and a one-off's retries |
| `get_timer_log` | the condensed activity log of the run behind the timer's last success or last failure: `record` is `success` or `failure`, and without it the timer's last run — answers `{record, started_at, ended_at, text}` |
| `create_timer` | create a timer for a `repo`: a `title`, a `prompt`, exactly one of `at` and `cron`, and optionally a `model` and a `reasoning_effort` — answers `{timer_id, next_run_at}` |
| `delete_timer` | delete a timer; unlike `delete_environment`, an id that names no timer is a `not-found` error |
| `run_timer` | start one extra run now, leaving the schedule where it was, except that a run that succeeds ends a one-off's retries — answers `{}`, and a `conflict` error while the timer has a run in flight |

A `list_timers` row is
`{timer_id, title, repo, schedule, next_run_at, last_run_at, last_outcome, failed_runs, retry_at, in_error}`.
`schedule` reads `cron <expression>`, or `at <time>` for a one-off; `next_run_at` is null on a timer
with no scheduled run left: a one-off that has run and has no retry waiting, or a `cron` whose every
time [the clock skips](../behavior/timers.md#when-the-clock-changes). `last_run_at` and
`last_outcome` — `succeeded`, `skipped` or `failed` — come from whichever of the last success and
the last failure is more recent, and are null on a timer that has never run. `failed_runs`,
`retry_at` and `in_error` are a one-off's
[retries](../behavior/timers.md#a-one-off-that-fails-is-retried): while a retry is waiting,
`retry_at` is when it is due — `next_run_at` is that time too — and `failed_runs` is which retry it
is, `1` for the first. `in_error` is true once the retries are used up, and the one-off then runs
only by `run_timer`; a `run_timer` run that succeeds clears all three. Until a scheduled run fails,
and again once a run succeeds, they are null, null and false, as on every repeating timer. Why a run
was skipped or failed, where it ran and what Claude answered are `get_timer`'s.

`at` needs its UTC offset: one without is refused before anything is sent. Every other rule on a
timer's fields is KubeCoder's own ([what a timer is](../behavior/timers.md#what-a-timer-is)), and a
field it refuses fails the call with the reason. Nothing reports a run's outcome to the client: read
it back with `get_timer`, and what the run did with `get_timer_log`. Inside an environment, [`kc timer`](../reference/cli/kc-timer.md) manages
that environment's own project's timers.

`get_timer_log` reads the log after the run's session is gone. `record`, `started_at` and `ended_at`
say which run it is, and `text` is its whole condensed log, the same lines `get_session_log` shows,
one per line. `text` is null when the run left no log: a skip, a start that failed, a run lost to a
KubeCoder restart, or a log that could not be read. A timer that has never run, or has no record of
the kind you name, is a `not-found` error. The last success and the last failure each carry
`conversationId`, the conversation the run's session was bound to. To carry that conversation on,
start a headless session in the record's `envId` with `resume` set to it.

### Prompt runs

`run_prompt` runs one prompt once, now, exactly as a timer's run: in the first free environment of a
`repo`'s project, or a stopped one started for it and stopped again after, as a fresh headless
session under the same run timeout
([which environment a run takes](../behavior/timers.md#which-environment-a-run-takes)). No timer is
created, and a project with no environment, or only [managed](#the-tools) ones, is accepted: its run
is skipped. Like a timer's
**Run now**, it never takes an
[overflow slot](../behavior/timers.md#at-a-full-node-overflow-slots-and-the-wait) and never waits
for one: at a full node its run is skipped for lack of capacity. It takes `repo`,
`prompt`, and optionally `model`, `reasoning_effort` and `webhook_url`, and answers `{run_id}` at
once while the run carries on.

**The outcome arrives only by webhook.** No tool reads a prompt run back, so a run without
`webhook_url` reports to nobody. Once the run has ended, its session gone and an environment it
started stopped, KubeCoder `POST`s this JSON to `webhook_url`:

```jsonc
{
  "runId": "8c1f4e2a9b7d3c60",  // the run_id run_prompt answered
  "repo": "acme/Widgets",
  "success": null,              // exactly one of success / failure is set
  "failure": { "scheduledFor": "…", "startedAt": "…", "endedAt": "…",
               "outcome": "skipped", "reason": "in-use", "envId": null, "sessionName": null,
               "result": null, "judged": [ … ], "conversationId": null },
  "log": null                   // the run's condensed log lines; null when it left none
}
```

`success` and `failure` are the records a timer's last success and last failure hold, field for
field, with `scheduledFor` and `startedAt` both the moment the run was asked for. Which of the two is
set tells a success from a skip or a failure; the reasons are
[the timer page's](../behavior/timers.md#what-a-timer-records).

- **Delivery is best effort.** A `2xx` answer ends it. Any other answer, a redirect included, a
  connection error or an attempt that outruns its 10-second timeout is retried: 1 second later, the wait doubling
  after each failure up to 5 minutes, for an hour from the first attempt, about twenty attempts.
  After that the delivery is dropped.
- **A KubeCoder restart drops every pending delivery**, and a run in flight at the restart delivers
  nothing. Its session is ended and an environment it started gets the guarded stop, as for a
  timer's run.
- **The request carries no signature, secret or authorization header.**
- `webhook_url` must be an absolute `http` or `https` URL; anything else fails the call, as does an
  empty prompt or a repo not in `owner/Name` form.

### Files

The fifth family reads and writes the files in an environment's `/work`, running or stopped — or in
`error`, or with no pod at all: the files are read straight from the environment's storage, and
nothing is started for it. The tools follow the gitblit MCP server's file tools — the same names,
arguments, defaults and limits — so a client that knows those knows these, except that the argument
names are snake_case like every other tool's here, and that `read_file` also reads a tail and cuts a
long range at its limits rather than refusing it. Each names its environment in `env`, and none
takes a revision: what you read is the working tree as it is now.

| Tool | Does |
| --- | --- |
| `list_files` | the files and directories in one directory: `path` (default `/work`), `offset`, `limit` (default 100, at most 1000) |
| `read_file` | a text file's content, its lines numbered, and its hash — the whole file, only lines `start_line` to `end_line`, or the last `tail_lines` lines |
| `find_files` | the files whose path matches a glob, `path_pattern`: `offset`, `limit` (default 50, at most 200) |
| `write_file` | write a whole text file, `content` — overwrite it, or create it with any missing folders — optionally guarded by `expected_sha256` |
| `delete_file` | delete one file |

A `limit` above the maximum is cut to it rather than refused.

**A path is the absolute path a process in the environment would use**, such as
`/work/MyRepo/README.md`, and only paths under `/work` exist for these tools. A relative path, a
`..` that climbs out of `/work`, or anything elsewhere — the home folder, `/etc` — is a
`path-outside-work` error. A path inside a [shared repository's](../reference/config-yaml.md#repos)
folder reaches the project's shared copy, exactly as the environment does. Symbolic links are
followed as the environment would follow them, and one that leads outside `/work` is refused the
same way. If the environment's `.kubecoder/config.yaml` is present but invalid, every file tool on
it fails with `conflict` naming the file: which shared repositories it mounts cannot be told.

**What each one answers:**

- `list_files` returns `{files: [{path, isDirectory}], totalCount, limitHit}` — directories first,
  then files, each group in name order regardless of case. Every `path` is absolute, so it passes
  straight to the other file tools, and a directory's ends with `/`. A link lists as a directory
  when it leads to one. `totalCount` counts every entry and `limitHit` says more remain past this
  page: page on with `offset`. A path that is not a directory is a `not-a-directory` error.
- `read_file` returns `{content, sha256, totalCount, limitHit, lineCut}`. `content` is one line per
  line of the file, each `N: text` and ending in a newline, numbered from 1 as in the file; with a
  range, only those lines, and a range past the end is empty. `sha256` is always the hash of the
  whole file, and `totalCount` its number of lines. **A read with no range** returns the whole
  file, however many lines, up to 128 KB; a larger file is a `file-too-large` error that gives its
  size and line count — ask for a range or a tail instead. **A range** (`start_line` to
  `end_line`) **or a tail** (`tail_lines`, the file's last N lines) reads a file of any size up to
  16 MiB and answers at most 2,000 lines and 128 KB of `content`, the `N: ` prefixes counted,
  whichever comes first. Past either limit the answer is cut there and `limitHit` is true: a range
  keeps its start, so page on from the line after the last one returned, and a tail keeps the
  file's end. A single line over 128 KB on its own comes back cut, as the answer's only line, with
  `lineCut` true — its start for a range, its end for a tail. `tail_lines` together with a range is
  an error. A file over 16 MiB is `file-too-large` on every kind of read; below that, one that is
  not UTF-8 text — or holds a NUL byte — is `not-text` on every kind of read, and the error names
  KubeCoder's REST route that serves the raw bytes, up to 16 MiB, to a client holding a KubeCoder
  credential. A directory is `not-a-file`.
- `find_files` returns `{pattern, files, totalCount, limitHit, skipped, truncated}`, `files` in path
  order. The pattern is matched against the absolute paths of files, not directories: `*` is any
  characters but `/`, `**` any characters, `/` included, `?` one character other than `/`, `{a,b}`
  either alternative: `**/README.md`, `/work/MyRepo/**/*.py`. It has to be able to match something
  under `/work`, so a relative `*.md` is a `path-outside-work` error: write `**/*.md`. Any other glob syntax (`[abc]`, a
  `\` escape, nested braces) is a `validation-error` naming it rather than zero results. It searches
  paths, never contents. `skipped` counts folders the search did not enter — it never follows a link
  to a folder — and `truncated` says it stopped after looking at 100,000 entries, so `totalCount`
  counts only what it reached: narrow the pattern.
- `write_file` returns `{sha256}`, the hash of what it wrote. `content` is written as UTF-8 exactly
  as given, up to 16 MiB once encoded (`file-too-large` beyond). The replace is atomic: the
  environment sees the old content or the new, never half of either. A link is written through to
  the file it leads to. An overwrite keeps the file's permissions; a new file and every folder the
  write creates belong to the environment's own user, so the agent can edit them at once. A
  directory at the path is `not-a-file`, a file where a folder is needed `not-a-directory`.
- `delete_file` returns `{}`. It removes one file, and a link is removed itself, never the file it
  leads to. A directory is `not-a-file`: nothing is ever removed recursively, and no tool deletes a
  folder. Nothing at the path is `not-found`.

**Guard a write with the hash you read.** Pass the `sha256` a `read_file` returned as
`expected_sha256`, and `write_file` writes only if the file still holds exactly those bytes; if it
has changed since, or is gone, the call fails with `conflict` and nothing is written. Read it again
and retry. Without `expected_sha256` the write is unconditional. `write_file` replaces the whole
file, so edit from a read with no range: a range or a tail holds only part of it.

**Writes and deletes wait for the environment to settle.** While the environment is being created,
started, restarted or reset, and once it is being deleted, `write_file` and `delete_file` fail with
`conflict` — call again once it has settled. A write that would create the folder of a repository
the environment declares, before that repository has been cloned, is refused with `conflict` too:
the environment's next start clones into that folder and fails if anything is already there. Reads
are never held back.

## Headless sessions from a script

Inside an environment, the same headless sessions are a `kc` one-liner away. The full grammar of
every command lives in the [CLI reference](../reference/cli/kc-session.md); this is the shape of a
script:

```sh
name=$(kc session create-headless --cwd MyRepo)

echo "Summarise the failing test" | kc session send "$name"    # answer → stdout

kc session send "$name" --prompt-file prompt.txt --response-file answer.md

kc session end "$name"
```

[`create-headless`](../reference/cli/kc-session-create-headless.md) prints the new session's
**name** — capture it; every later verb takes it. Its flags pick the launch folder (`--cwd`),
resume an earlier conversation (`--resume <session id>`), select an agent, a model or a
reasoning-effort level (`--agent`, `--model`, `--reasoning-effort`), and pass environment variables
through to the spawned Claude (`-e NAME=VALUE`, repeatable). Two kinds of pair are refused, before
anything is created and with the pair and the reason on stderr: a malformed one, and any NAME
starting with `KUBECODER_` — the environment's own namespace, which is where the session's identity
and its credentials live. The test is on the name, so `MY_KUBECODER_VAR=x` is yours to pass and
`KUBECODER_ANYTHING=x` is not.

Three more flags hand Claude switches of its own, carried onto its command line unchanged:
`--disable-slash-commands`, `--strict-mcp-config` and `--mcp-config` (repeatable, each value a
config file path or a chunk of inline JSON, used in the order you give them). The two switches are
off unless you pass them, and `kc` interprets none of the three — what they do is Claude's. Nothing
checks a `--mcp-config` value here, because a path and inline JSON are both legal:
`create-headless` starts no process, so a value Claude will not accept surfaces on the **first
`send`**, not at create.

**A headless session ignores messages from other sessions.** Claude Code lets sessions message each
other; a headless session is driven by your `send` and nothing else, so an incoming message from
another session would start a turn nobody asked for and nobody reads. Every headless session is
therefore created with inbound messages **refused** and the tool that lists other sessions taken
away, so it can neither be handed a turn by another session nor go looking for one. That holds for every turn
of the session, not just its first.

`--enable-cross-session-messaging` turns it back on, for scripts that deliberately want sessions
talking to each other. Pass it at create — there is no way to change it afterwards. The block it
lifts is one-directional: a session that has *not* opted in can still send a message to a session
whose name it already knows; what it cannot do is receive one, or discover which sessions exist.
Sending to a session's own sub-agents keeps working either way.

**`--strict-mcp-config` costs you the in-pod server.** It tells Claude to use only the MCP servers
named by `--mcp-config` and ignore every other MCP configuration — and [the in-pod tools
below](#the-tools-an-agent-inside-an-environment-already-has) reach a session through exactly such a
configuration, registered in the environment for you. A session created with `--strict-mcp-config`
and no `--mcp-config` covering that server therefore cannot notify you at all.

**In a [`fleetAdmin`](../reference/config-yaml.md#capabilitiesfleetadmin) environment it keeps the
fleet tools.** Every session there is launched with the adapter registered for it through
`--mcp-config`, whether or not you passed one, so `--strict-mcp-config` leaves it in place.

**`--disable-fleet-admin` takes the fleet tools away and nothing else.** A session created with it
gets neither the adapter's registration nor the credential that reaches it, so it cannot act on
other environments even by calling the adapter by hand — while it keeps the in-pod tools, and the
environment's other sessions keep the fleet. In an environment without `fleetAdmin` it changes
nothing.

[`send`](../reference/cli/kc-session-send.md) is **synchronous**: it posts the prompt, waits
through the whole turn, and prints the answer to stdout (or to `--response-file`); a turn that
[leaves background work running](#a-turn-that-leaves-background-work-running) holds it until that
work ends. The prompt
comes from `--prompt-file` or from stdin — piped or redirected; running it empty-handed on a
terminal is an immediate error, not a hang. Progress stays out of your pipeline: the condensed
activity log goes to stderr, and only under `-v`. A turn that ends in an error (or interrupted)
reports on stderr, exits nonzero, and leaves the `--response-file` unwritten. And killing a `send`
(Ctrl-C, a job timeout) fires an interrupt at the session on the way out, so an abandoned script
never leaves a turn running behind it.

[`status`](../reference/cli/kc-session-status.md) works on both kinds of session — name, mode,
**State**, directory, last activity and **Title** on either; for a headless one it also shows the
status, the turn counter, the **Session ID** — Claude's own conversation id, which a session created
with `--resume` carries from the start and any other picks up once its first turn starts producing
output — then the agent and model. That id is what
`create-headless --resume` takes, and the thing to write down if the conversation should outlive
the pod (see [what survives a restart](../behavior/sessions.md#what-survives-a-pod-restart)).
`--output=json` emits the raw snapshot for parsing. Its **State** line is not the `running`/`stopped`
`kc session list` shows: it is `Connected` / `Not connected` for an interactive session and `Working`
while a headless one's turn is in flight — [the whole
rule](../behavior/sessions.md#seeing-what-is-there).

[`list`](../reference/cli/kc-session-list.md) enumerates the environment's sessions — both kinds,
every row carrying its mode and its title — and changes nothing. `--output=json` emits a JSON array
(`[]` when there are none, never `null`), which is what a script should branch on rather than the
columns; `title` is a field on it, so a script can read it without parsing the `Title` column —
which on a terminal is shortened to fit the screen, while the JSON field is always the whole title.

Everywhere `--output` appears — on `session list`, `session status`, `env describe`, `catalog`,
`project list` and `timer list` — it takes exactly two values: **`json`**, or **`human`**, which is
also what you get with the flag left off. Anything else (`--output=yaml`, a typo) is a **usage error**: one line on
stderr naming the two values, exit `2`, and nothing done. A script never gets human columns because
it asked for a format that does not exist.

[`interrupt`](../reference/cli/kc-session-interrupt.md) stops the in-flight turn (headless only);
[`end`](../reference/cli/kc-session-end.md) tears the session down and is idempotent — ending a
name that is already gone succeeds.

### Boxing what a session can write

`--sandbox` runs every turn of the session — Claude, every command it runs, and every
[`kc cexec`](../behavior/cexec.md#from-a-sandboxed-session) it issues into a tool container — with
the whole filesystem **read-only except its write scope**: the session's folder (`--cwd`), your home
directory, `/tmp`, and each directory you add with `--sandbox-writable-dir`. Use it for unattended
work you want kept to its own folder.

```sh
name=$(kc session create-headless --cwd MyRepo --sandbox-ro-cwd \
         --sandbox-writable-dir /work/MyRepo/out)
```

- **`--sandbox-writable-dir <path>`** (repeatable) adds a directory. It must be an absolute path to a
  directory that already exists — nothing is created for you.
- **`--sandbox-ro-cwd`** takes the session's folder out of the scope, so the session can read its
  repository but not change it. A directory you add inside that folder stays writable: the deepest
  folder of the scope that holds a path decides.
- Either of the two turns `--sandbox` on by itself.

The kernel enforces the scope, so it holds for a shell command exactly as for Claude's file tools: a
write outside it fails with `Read-only file system`. Claude's `Write`, `Edit` and `NotebookEdit`
calls are checked before they run as well, and one aimed outside the scope comes back to Claude as an
error naming the folders it may write, so it learns the boundary instead of hitting it. `/proc`,
`/sys` and `/dev` are left as they are, and the session keeps the environment's network. Your home
directory staying writable is what keeps Claude's own settings and memory working.

`create-headless` refuses a sandboxed session — exit `1`, nothing created, the reason on stderr —
when sandboxing is not enabled for the environment, when a `--sandbox-writable-dir` is not an
absolute path to an existing directory, when the `--cwd` folder does not exist, and when
`--sandbox-ro-cwd` would make read-only a folder that is also your home directory, `/tmp` or one you
listed. Sandboxing is enabled by whoever runs your KubeCoder deployment, and an environment started
before it was enabled is refused until it is restarted. A listed directory that is gone by a later
turn fails that turn with the reason; the turn never runs unboxed.

The box keeps a session from writing where it should not by mistake; it is no wall against a session
that sets out to leave it. Several things it can reach run unboxed: a session it starts, unless that
session asks for a box itself; a [timer](../behavior/timers.md) it creates; the fleet tools in a
`fleetAdmin` environment (add `--disable-fleet-admin`); and the environment's other processes, which
share its network and can be driven over it. A file it leaves in your home directory — a shell
profile, a Claude settings file — is read by unboxed sessions too.

### Exit codes are the contract

A script's branches hang off these, so they are pinned:

| Exit | Meaning |
| --- | --- |
| `0` | success |
| `1` | a runtime failure — daemon unreachable, a transport error, a prompt-read failure, a persistent response-stream failure, a `create-headless` the environment refused (a [sandboxed](#boxing-what-a-session-can-write) one it cannot hold), or a `send` whose turn resolved as error/interrupted |
| `2` | a usage error — a wrong argument count, a bad flag, or a bad flag *value*: a `-e NAME=VALUE` that is malformed or names a reserved `KUBECODER_` variable, an `--output` that is neither `human` nor `json` |
| `3` | (`send` only) the session is **busy** with an in-flight turn — retry later |
| `4` | the named session cannot serve this operation: unknown (for `send` / `interrupt` / `status`), or interactive where headless is required (`send` / `interrupt`) |
| `130` | (`send` only) killed by SIGINT/SIGTERM — the interrupt was fired before exiting |

`end` is the deliberate exception to `4`: it is idempotent, so an unknown name exits `0`.

Two lifetime rules to design around, both covered in depth on
[the sessions page](../behavior/sessions.md): an **idle headless session is reaped after an hour**
(its name freed, its log deleted — activity resets the clock, and a session that is mid-turn is
never reaped), and **headless sessions do not survive a pod restart** — the conversation does,
under its session id, which `--resume` picks back up.

## The tools an agent inside an environment already has

Every Claude session in an environment — interactive or headless — is wired to a small MCP server
running in that same pod. You do not configure it, point anything at it, or turn it on: it is part
of the environment. It offers two tools.

| Tool | What it does |
| --- | --- |
| `notification` | sends you a push message. Takes one `message` string; Telegram's HTML-style markup is allowed in it |
| `queue_resume_nudge` | asks to be resumed and told to carry on when the environment next starts. Takes no arguments |

Neither appears on the MCP adapter above. Whether the adapter's tools appear *here* depends
on one key: in an ordinary environment they do not, and in one granted
[`fleetAdmin`](../reference/config-yaml.md#capabilitiesfleetadmin) they do — registered into every
session the environment launches, interactive and headless alike, so the agent has both sets and can
act on the whole fleet. A headless session created with `--disable-fleet-admin` is the exception:
it has no fleet tools. Nothing about the two tools below
changes; the fleet tools sit beside them.

### `notification` — reaching you

The message is delivered to the bot's alerts chats as the agent wrote it, under the environment's
name — see [messages the bot sends on its own](telegram.md#messages-the-bot-sends-on-its-own). It is the right tool for "this long job
finished" and "I am blocked and need you", and the wrong one for routine progress.

Two failure modes are reported back to the agent rather than swallowed: an empty message is refused
and nothing is sent, and a notification nobody took — nothing was listening, or what was listening
had fallen too far behind to accept it — is refused with an explicit *retry* rather than silently
dropped.

### `queue_resume_nudge` — carrying on across a restart

An agent about to do something it expects will bring its own environment down — rolling out the
deployment it is running on, say — calls this first. When the environment next starts, that session
is resumed and handed a message as its first turn telling it to continue the task it was on, so the
work picks up on the other side of the restart instead of stopping there. What Claude reads about
the tool, and therefore what it decides to call it for, is:

> Queue a resume nudge for this session. Call it before an action you expect to restart the
> environment; when the environment next starts, this session is resumed and told to continue.

It takes **no arguments**: the session it queues for is the one that called it, worked out from the
call itself. Two things follow:

- **An agent can queue only for itself.** There is no way to name another session.
- **A caller the environment cannot place is refused** and nothing is queued — either it cannot tell
  which session made the call, or the name it gets is not a session it tracks. The first case is a
  **headless session**, and a `claude` you started by hand in a pod shell: neither is a session the
  environment brings back after a restart, so there is nothing to resume. The refusal reaches the
  agent as the tool's own error, so it knows the nudge is not in place before it goes ahead.

The request is written to the environment's durable session record before the tool answers, so it is
on disk ahead of the restart it was queued for. From there:

- **It fires at the next restart, whichever one that is** — there is no expiry and no way to cancel
  it, so an unrelated restart spends it just the same. Delivering it clears it, and it fires once.
- **Queueing twice changes nothing.** The request carries no count; a session already queued stays
  queued.
- **A Reset takes it**, along with the session record it lives in.

The message the resumed session receives, and how it relates to the one an *interrupted* session
gets, are on [the sessions
page](../behavior/sessions.md#a-session-can-ask-to-be-nudged-before-a-restart-it-expects).
