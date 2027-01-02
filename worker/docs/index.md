# Worker documentation index

Design and conventions for the KubeCoder worker — one static Go binary that is the env pod's daemon,
the in-pod `kc` CLI, and both halves of the `cexec` transport and of the image builder. This page is a
pure fan-out: one line per doc. Read the entry for the area you are changing; cross-cutting and system-level design lives in
the root [`docs/`](../../docs/index.md).

## The binary and its modes

- [binary-modes.md](binary-modes.md) — argv[0]-basename mode select (`worker` → env daemon, `cexecd`
  → exec daemon, `kanikod` → build daemon, `kc` → CLI, `cexec`/`kaniko` → the two short-circuits,
  `sandboxinit` → the write-scope box's init, `renderpolicy` → the managed policy render),
  why every daemon match is an exact `==`, the daemon-only slog channel (D155), the generated `kc`
  reference and its two drift gates, the `scratch` ImageVolume layout with the one entry kaniko
  cannot let sit at the root, its two mount paths (D068/D121), and the no-VS-Code-tasks rule (D073).
- [cli-tree.md](cli-tree.md) — the whole `kc` tree (`session` / `env` / `project` / `timer` /
  `catalog` / `status` / `sandbox-hook` / `cexec`), the category-vs-vetted-top-level rule (D100/D185/D293), **which nine
  verbs dial the controller** while the daemon dials nothing, and shell completion: how it is enabled, the four
  targets that register candidates, and the in-pod-only, silent-on-failure rules they all obey (D195).
- [cli-exit-codes.md](cli-exit-codes.md) — the single `exit` seam, cobra's two rejection shapes and
  why none is silent, the per-command code map, and the words the ten controller-talking verbs
  share: the three-arm summary, the media type that decides whether an answer is a problem document
  at all, and why a document-less `503` is unreachable rather than a refusal (D212).
- [cli-output-flag.md](cli-output-flag.md) — `--output`'s six carriers, the `human`/`json`/absent
  accepted set, its exit-2 rejection, the completion candidates built from the same constants, and the
  build-time gate a new carrier must pass (D194).
- [cli-output.md](cli-output.md) — the hand-rolled aligned columns four verbs and `kc project`'s
  status line compute on the spot: rune counts rather than display width, and what bounds each verb's
  unmeasured free-text column.
- [cli-text-fold.md](cli-text-fold.md) — the shared `internal/clitext` fold: 80 columns **as
  rendered**, the caller's indent inside that budget, what folds and what prints whole, and the
  unbreakable token that may still overrun (D253).
- [config-input.md](config-input.md) — the declarative input: strict-on-unknown-keys `env.json`, the
  pod-env overlay, why required-ness is a per-command precondition, and the three path seams.
- [cwd-resolution.md](cwd-resolution.md) — the single absolute-verbatim-else-join rule, its five call
  sites, what the CLI sends, and the tmux-only missing-dir fallback.
- [contracts.md](contracts.md) — the generated `internal/contracts` projection (never hand-edit) and
  the three families of shape deliberately kept worker-local.
- [startup-and-lifecycle.md](startup-and-lifecycle.md) — the boot wiring chain, the ten background
  goroutines, the three listeners, the editor's gate and the HTTPS ports beside them, and the SIGTERM
  shutdown order
  (no preStop).
- [env-use.md](env-use.md) — the environment-use monitor behind `/status`'s `activity` (D287): the
  window, SSH and turn halves, the 5 s sample that pokes only on a flip, the login poke, why `/status`
  serves the sample, and why `lastUsedAt` is process memory.

## The tools it runs

- [cexec.md](cexec.md) — run a command in a sibling container: the two-phase grammar and the shell a
  bare invocation opens, the argv-exact remote command (D214), how the activation channel's socket
  path decides which containers are reachable at all and how its three failures are told apart, the
  bounded dial retry that rides out a sidecar not yet serving, the cwd mirror, terminal/signal handling (D079), and its equivalence when run from inside a sidecar.
- [exec-socket.md](exec-socket.md) — the transport under it (D192): the `cexecd` daemon as the tool
  container's command and `kanikod` as its second mode, one-connection-one-command, stdio as passed
  descriptors (`SCM_RIGHTS`) with the pty master coming back, the bounded wait for `started`, the
  request environment layered over the container's — its `PATH` led by the daemon's own bin
  directory, which is what makes `cexec` resolve inside a sidecar — the write scope a request from a
  sandboxed session carries and the box the daemon runs its command in, `0666` + mount reachability as
  the whole boundary, and the disconnect-kills-the-process-group rule.
- [image-builder-daemon.md](image-builder-daemon.md) — `kanikod` (D199): why every request runs the
  kaniko executor and nothing else, the two flags the daemon appends last, how it ends every process a
  build left running and no other container's (D313), the pre-build root reset (D210) and boot-snapshot
  sweep that together keep one build from corrupting the next, and what it refuses outright.
- [image-builder-client.md](image-builder-client.md) — `kaniko`: the flags it owns and the ones it
  refuses, kaniko's dockerfile resolution applied while the tree still exists,
  queue-wait-then-stream with its pipe and EPIPE rules, the three designed failure messages, and how
  the context is packed and `.dockerignore`d.
- [cexec-env-mirror.md](cexec-env-mirror.md) — the **denylist** boundary (ambient − `KUBECODER_*` −
  the curated list), the ruling that secrets **do** cross into a tool sidecar (D118), and the three
  `KUBECODER_*` names with no tool-side copy, the sandbox scope among them, which crosses as a request
  field instead.
- [sandbox.md](sandbox.md) — the write-scope box a sandboxed headless session's `claude` and its
  `cexec` commands run in (D292): kernel-enforced by read-only mounts in a user and mount namespace
  the worker builds itself, the deepest-root scope rule, the `sandboxinit` steps and why each, the
  `KUBECODER_SANDBOX_SCOPE` variable, the `kc sandbox-hook` that tells the agent first, and what the
  suite can and cannot prove.
- [cexec-tool-activation.md](cexec-tool-activation.md) — the per-tool exec socket, activation wrapper
  and skip-parity flag, their off-codegen delivery channel, the always-`bash` login shell, and the
  on-connect preflight (D117).
- [project.md](project.md) — the pure-local `kc project` runner over `.kubecoder/project.yaml`: the
  hand-written Go mirror, the per-verb stopping rule (D262), component selection (positional or
  `--project`), the nothing-ran exit 3 (D276), the exit-code map, and the config.yaml boundary.
- [project-output.md](project-output.md) — what a run prints: the terse init.d status line, its
  terminal-width-aligned and fixed-gap layouts, the colour seam resolved once at construction, and
  the discouraged `-v`.
- [project-introspection.md](project-introspection.md) — `kc project list` / `info`: what each prints,
  the JSON shape, and how they diverge on an absent manifest.
- [env-describe.md](env-describe.md) — `kc env describe`: the pod's own compose-time facts — the
  D147 instruction feeds, the ports, the composed services and their memory limits, the memory
  limit, the host the env is reached at and its DNS name, the image builder and the three composed
  capabilities — joined with the live env self-read, which also carries each service's last
  termination, the repos `config.yaml` declares now and its capacity exemption (D186); the setup
  state beside a `running` status, shared with `kc status` (D303); and the image warning for a
  container or the `.local` volume on an older digest.
- [timer-cli.md](timer-cli.md) — `kc timer create` / `list` / `delete`: this env's own project's
  timers over the env-scoped routes, why they are CLI verbs and not in-pod MCP tools (D270), the
  prompt passed verbatim, the list's columns and verbatim JSON, and times in the timer's own zone
  off an embedded zone database.
- [vscode-extension.md](vscode-extension.md) — the `.vsix` as an image file resolved relative to the
  executable (never Go-embedded), the two ways it reaches a VS Code server (the tunnel's argv flag and
  the install the worker spends once per pod through a Remote-SSH server or an editor release — the
  Remote root first, the newest non-staging tree in it), and the packaging script the image build
  needs.
- [vscode-machine-settings.md](vscode-machine-settings.md) — the Remote server's Machine
  `settings.json` symlinked onto one fleet-shared file: the two home tiers that make it work, the
  seed-only-when-absent rule, and why the establish is ungated and non-fatal.
- [vscode-server-stores.md](vscode-server-stores.md) — the pod-start prune of the env's three VS Code
  server stores (D278): the two most recent server trees plus `lru.json`'s front kept — run-recency
  for a client's trees, unpack time for the editor's releases — staging trees and unkept
  `code-<commit>` binaries deleted, `lru.json` rewritten in the CLI's order, the tunnel store emptied
  while the tunnel is off, and why it runs before sshd, the editor and the setup chain.

## HTTP surfaces (`api/`)

- [api/surface-3.md](api/surface-3.md) — the control API: the route inventory (the shared fixture is
  authoritative), the thin-route convention, forgiving decodes and the two write bodies that are
  validated instead, and the remote project surface's deliberately `repoDirs`-only fan-out (D203).
- [api/auth.md](api/auth.md) — the constant-time per-env bearer check, why it is wrapped **per route**,
  and why it is not the self-action token.
- [api/problem-json.md](api/problem-json.md) — the ten slugs, the editor gate's two and the HTTPS ports' two among them,
  the always-absent `detail`, and the two non-2xx paths that are plain text because the worker never
  renders them.
- [api/localhost-subpath.md](api/localhost-subpath.md) — the unauthenticated `127.0.0.1:44556`
  sub-path (off-pod exclusion, not co-pod isolation), the cwd-carrying start, the two hook routes —
  the SessionStart report and the bodyless turn-boundary poke that folds the display fields — the VS
  Code viewer-claim route, and
  the open-session push channel with its
  window-id routing and its non-routing launch id (D071/D082/D103/D143/D201/D202).
- [api/notifications.md](api/notifications.md) — the SSE stream the controller subscribes to, the
  best-effort hub, the nine producers the `status-changed` poke fires from and the one route that
  fires only where its own fold wrote nothing, and what stays reaper-sampled (D074/D126).
- [api/mcp-server.md](api/mcp-server.md) — the loopback MCP server (root handler, no mux), its two
  tools — forward-only `notification` and the pod-acting `queue_resume_nudge` — how a call's identity
  header names the calling session, what `--strict-mcp-config` costs a session that spawns with it,
  and honest delivery reporting.

## Setup (`setup/`)

- [setup/state-machine.md](setup/state-machine.md) — the ordered gating steps driving `/readyz`, the
  first-failure-stops rule, the per-step settled signal, and what sits deliberately outside the
  machine.
- [setup/advisory.md](setup/advisory.md) — the apt + project-setup + `setup:` phase that returns no
  error and so cannot gate readiness, its walk over every configured checkout carrying a manifest
  (D263) — after the git credential, each checkout's setup one environment at a time (D266) — its
  4 KiB tails, the framed pod-log relay (D108), and the terminal publish that marks the
  sequence over.
- [setup/github-auth.md](setup/github-auth.md) — git identity, the token-gated credential store, and
  the read-before-write rule that keeps steady state lock-free (D109).
- [setup/claude-launch.md](setup/claude-launch.md) — unattended-launch config, the managed policy an
  init container renders before the dev container starts and the outcome `render-claude-md` reports,
  why the three hook registrations live in container-local managed settings rather than the shared
  home (D235), the
  SessionStart hook and its report, the turn-boundary hooks and the two events they register on, the
  shared no-op guard that keeps both inert outside a worker-launched session, the
  resume→survival→fresh dance, the optimistic create path (D157), and the fleet MCP registration a
  granted environment gets — including the call timeout that makes a fleet tool's wait usable.
- [setup/claude-md-template.md](setup/claude-md-template.md) — the single embedded preamble template,
  its seven rendered sections, the eager-cost policy and the `## Tooling` carve-out (D054/D187).
- [setup/claude-json-write-discipline.md](setup/claude-json-write-discipline.md) — the locked, atomic,
  merge-preserving `~/.claude.json` writes that interoperate with Claude Code's directory lock (D138).

## Sessions (`sessions/`)

- [sessions/registry-and-tmux.md](sessions/registry-and-tmux.md) — the runtime-state registry and its
  two state-dir occupants, the hook-report fold, the turn-boundary display-field fold and what it
  declines to write, naming and the cross-kind authority, the manager primitives, why the boot
  restore takes the mutex per row rather than across the loop, and exact-match tmux targeting
  (D069/D070).
- [sessions/last-activity.md](sessions/last-activity.md) — why `lastActivityAt` comes from transcript
  message **records** and never the file mtime, the discriminator, the fallback the environment's use
  never takes, and the read cost (D164).
- [sessions/working.md](sessions/working.md) — the required `working` on every session view (D269):
  what counts as use and what does not (an attached client), the interactive verdict off one quiet
  status-directory snapshot per list and its cost, the headless verdict, the narrower mid-turn
  verdict the environment's use reads, and why the controller's cached copy can lag the live one.
- [sessions/session-title.md](sessions/session-title.md) — the required, never-empty `title` on every
  view and snapshot: Claude's own resume-list algorithm over an `(mtime, size)`-memoized whole-file
  read, the memo folded onto the registry and seeded back from it at boot, one derivation on every
  surface, off both locks.
- [sessions/status-machine.md](sessions/status-machine.md) — the running/was-running machine: the
  SIGTERM flip and the shutdown mark that makes it the pod's last registry mutation, the boot
  restore's pre-relaunch write of crash-path rows, the reaper's in-lock re-check, and its second
  caller, the launch-survival watch.
- [sessions/first-instruction.md](sessions/first-instruction.md) — the create's optional first user
  turn: the positional-prompt argv it rides, why it is one-shot and cannot be replayed by a resume or
  a boot restore, and which create paths carry none (D257).
- [sessions/restore-nudge.md](sessions/restore-nudge.md) — the two prompts a resumed session can
  come back with: Claude's private status file as the was-working evidence, the `{busy, shell}`
  allowlist, the capture points and the crash-path persist that precedes the first relaunch, the
  session's own queued nudge and why it outranks the evidence, the launch paths deliberately left
  un-nudged, and the exclusion that keeps a background-shell nudge out of the environment's use
  (D200).
- [sessions/headless-engine.md](sessions/headless-engine.md) — the headless session kind: the
  queue-less status machine and the opted-in message a busy turn takes in, marked as its user's own
  (D306), the one conversation id a session is bound to, how a turn is counted
  terminal and the single bounded wait behind that, the one nudge a task the model left running
  gets, the whole-turn reply a resolution buffers and the nudge exchange it leaves out, the
  replayable on-disk log with its offset stream, the message line that carries each main-thread
  assistant message whole and when it is settled final or not, the raw file of `claude`'s stdout
  less the nudge's turn short of its tagged `result` and its own offset stream (D291, D301), the idle
  reaper, pod-restart non-survival and the boot sweep (D149/D150), the two ways a session gives up
  the fleet tools and the one that takes the credential too (D295), a boxed session's scope,
  refusals and per-turn box and hook, and why a headless turn refuses inbound peer messages unless
  the create opted in (D241).
- [sessions/connect-cli.md](sessions/connect-cli.md) — the one interactive `kc session` verb (bare /
  `--new` / `--ui`), TTY detection and the no-TTY create rule, the two-tab picker's construction, and
  the two tabs' row rules (D072/D163/D172).
- [sessions/picker-frame.md](sessions/picker-frame.md) — the picker's tab bar, full keymap, the one
  question it asks the terminal (its background colour) and the default when nothing answers, and
  the frame budget that decides how many rows a short terminal shows.
- [sessions/picker-mouse.md](sessions/picker-mouse.md) — the picker's pointer surface: unconditional
  all-motion mouse reporting and the drag-select it costs (D211), the one assembly that both renders
  the frame and hit-tests it, the whole-line row target, the click that acts at once, the derived
  hover chevron, and the wheel.
- [sessions/open-transport.md](sessions/open-transport.md) — `--attach` / `--no-attach` / auto: where
  a session opens, routing-aware deliverability, the two not-deliverable causes, the launch id that
  turns `--attach`'s emit back on, and the short bound that emit alone runs under (D103/D201).
- [sessions/session-list-cli.md](sessions/session-list-cli.md) — the read-only cross-kind
  `kc session list`, why it filters nothing, and the one thing it does shorten: the trailing title,
  cut to the terminal width above a 20-column floor (D254).
- [sessions/cwd-flag.md](sessions/cwd-flag.md) — `kc session --cwd`: local not persistent, resolved
  against the caller's pwd, and the deliberate `--cwd ""` asymmetry.
- [sessions/headless-cli.md](sessions/headless-cli.md) — the headless-drive verbs
  (create-headless / send / interrupt / status / end): the synchronous `send` contract, the dedicated
  streaming client, the reconnect ceiling, the two `-e/--env` refusals, the fleet and sandbox flags,
  and how a create the worker refused prints.
- [sessions/attach.md](sessions/attach.md) — the non-interactive `kc session attach <name>` the
  extension runs (poll-then-attach, never creates, needs a terminal).
- [sessions/phantom-attach-reaper.md](sessions/phantom-attach-reaper.md) — detaching the tmux clients
  whose VS Code window has gone away (D202): the viewer claim table and why membership is adoption,
  the three-part reap rule, the ptyHost jurisdiction fence, and the accepted costs.
- [sessions/launch-cwd-discovery.md](sessions/launch-cwd-discovery.md) — discovering tracked-`CLAUDE.md`
  launch-cwd candidates across the configured repos *and* every other git repo under the work root,
  the case-insensitive natural-numeric order the discovered half takes, the HEAD-keyed per-folder
  cache, the env's configured launch folder served beside the candidates on the localhost endpoint
  (D104), and the rule the controller's own list shares, held by a shared fixture (D309).

## Capabilities (`capabilities/`)

- [capabilities/code-tunnel.md](capabilities/code-tunnel.md) — the `code tunnel` state machine, the
  enablement-vs-autostart split and why the deployment opts into a tunnel at all (D219), the
  deep-link URL, shared auth and server retention.
- [capabilities/sshd.md](capabilities/sshd.md) — the unprivileged in-pod OpenSSH daemon: its state
  machine, the rendered config and its one `SetEnv` line, the render→spawn→restart supervisor, the
  open-session count off `/proc` and the login line (OpenSSH 10.0 or later), the pushed host identity
  applied over SIGHUP, and the path a Remote-SSH window opens.
- [capabilities/editor.md](capabilities/editor.md) — the web editor, `code serve-web`, in every
  environment from the pod's start (D310): why it listens on a Unix socket, the token gate that
  publishes it on the pod's address and is bound per run, the environment's one editor token, the
  supervisor's sshd backoff, the answer probe that sends nothing, the process-group reap, and the
  argv and environment it starts with.
- [capabilities/https.md](capabilities/https.md) — the HTTPS of the env's ports that ask for it, where
  the deployment has no HTTPS proxy (D327): the pushed certificate, kept in memory alone and acted on at
  its end, HTTPS and plain HTTP told apart on one number, the plain request that is led on and never
  reaches the program, and what the program sees of a request.

## The `claude` shim (`claude-shim/`)

- [claude-shim/contract.md](claude-shim/contract.md) — how the worker invokes the stand-in: one run
  as an injected `Options` value with the one-way import rule, the strict argv vocabulary that is
  exactly the two tables the worker emits and what exits 2, the exit-status table, and why only an
  interactive run catches signals.
- [claude-shim/modes.md](claude-shim/modes.md) — what each mode then does: the headless turn loop
  ended by EOF and its two-prefix scripting table, the interactive start order and its never-`busy`
  status file, and the command-hook discovery both modes share.
- [claude-shim/goldens.md](claude-shim/goldens.md) — the twenty-four captures of the real binary,
  the dev-container-only `capture.sh` that takes them, all or the named scenarios (holding stdin
  open for the ones a stdin EOF would distort) and the `provenance.json` that records what produced
  them, the standing chore that catches drift from the real binary, the textual per-group scrub with
  its synthetic values and the redaction that blanks machine- and account-specific payloads, and
  what the captures turned out to hold.
- [claude-shim/templating.md](claude-shim/templating.md) — how a capture becomes one run's output:
  what is rewritten (session id, every identifier, the capture root, the unscripted answer) and what
  is replayed exactly as captured.
- [claude-shim/introspection-log.md](claude-shim/introspection-log.md) — the `CLAUDE_SHIM_LOG` JSONL
  channel: no-op when unset, one line per write so shared logs interleave rather than tear, the seven
  fixed fields and the five events, and the `start`+`exit` pair a rejected argv still leaves.
- [claude-shim/in-the-suite.md](claude-shim/in-the-suite.md) — the five bindings the worker's own
  suite runs the shim through (the shared in-process turn script, the binary end-to-end, the spawner
  contract, the two reader-agreement tests, the interactive launch under real tmux), the one test
  that spawns a `claude` of its own to hold a turn open, and the accepted risk a reimplementation
  carries.
- [claude-shim/image.md](claude-shim/image.md) — the one-file `scratch` image whose root *is* a home
  directory's `.local`, so the binary lands where `images.localHome` must provide `claude`: the two
  build stages, the repo-root context, and why it needs no `ENTRYPOINT`.

## Process docs

- [code-style.md](code-style.md) — the module's two `package main`s, the dependency directions worth
  protecting, the map-merge carve-out, the single error path, and the mode-decided logging rule.
- [testing.md](testing.md) — which binaries the suite drives for real (tmux through the `tmuxtest`
  throwaway-server harness, the `claude` shim, git, the cexec transport and its pty) and what stays
  faked above them, the `internaltest` factories, `httptest` for the API, the three golden families
  and which of them `-update` refreshes, the shim's captures beside them, and what "covered" means.

## Maintaining this index

Add a one-line entry when a doc is added and delete it when one is removed; keep this a pure fan-out.
When a convention changes, update its topic doc, not this index. The set is built and swept per the
[documentation model](../../docs/documentation-model.md).
