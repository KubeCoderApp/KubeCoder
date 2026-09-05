# The shim's goldens: captured, never authored

The shim's stream, transcript, status and hook bodies are templated from ten captures of the real
binary, taken by a committed, re-runnable script — no shape in them is an imagined one, which is what
lets the worker's own parsers be tested against them ([in-the-suite.md](in-the-suite.md)). The one
value the shim authors rather than replays is what a *failing* hook reports, because every captured
hook succeeded ([modes.md](modes.md)). How a capture becomes one run's output is
[templating.md](templating.md).

`internal/claudeshim/goldens/` holds the ten captures, the `capture.sh` that produced them, and a
`provenance.json` recording the binary, the date and each capture's argv, stdin and exit status. They
sit **beside** the library: `goldens.go` embeds the ten and exports `Golden(name)` plus a `Golden…`
constant per name, so a reader package's agreement test parses the raw capture through that accessor
and the import direction stays one-way. `capture.sh` and `provenance.json` are the record, not
inputs, and are not embedded.

| Capture | What it holds |
| --- | --- |
| `headless_success.jsonl` | a successful `--print` turn's whole stdout |
| `headless_error.jsonl` | a turn naming a model the binary does not know: `init`, one assistant message, an `is_error` result, exit 1, no model called |
| `headless_task.jsonl` | one backgrounded `Bash` call, so `task_started` / `task_notification` bracket a non-terminal result |
| `transcript_headless.jsonl` | the transcript that successful turn wrote |
| `transcript_interactive.jsonl` | an interactive session's transcript after one turn |
| `status_interactive.json` | the `~/.claude/sessions/<pid>.json` of an idle interactive session, copied while it was alive |
| `hook_session_start_startup.json`, `hook_session_start_resume.json`, `hook_user_prompt_submit.json`, `hook_stop.json` | the stdin body of each hook event the worker registers |

## What `capture.sh` does

One run produces all ten, into a throwaway `HOME` under the fixed capture root
`/tmp/claude-shim-capture`. Fixed rather than overridable because the captures embed it — `cwd`,
`transcript_path`, the transcript's project directory — so a re-capture diffs only where the binary's
output actually changed. The script owns that tree and wipes it on start.

The throwaway home holds a copy of the operator's `.credentials.json`, a `settings.json` carrying
`skipDangerousModePermissionPrompt`, and a `.claude.json` answering onboarding. Without those last
two the interactive launch parks on a first-run wizard and never writes a status file.

- **The headless captures** are driven with `buildArgv`'s list verbatim, including the cross-session
  refusal payload it passes as `--settings`, and the worker's own one-line user envelope on stdin.
- **The hook bodies** come from a hook of the script's own, registered through `--settings`, which
  fires *beside* the managed registrations rather than replacing them — the same additive merge the
  shim itself implements — so one run yields all three events' stdin.
- **The interactive artefacts** come from a session on a private tmux server: the status file is
  copied while the session idles, because the binary removes it at exit, and the transcript once the
  answer and its `aiTitle` record have both landed. `KUBECODER_SESSION_NAME` is deliberately not
  exported, so the managed SessionStart hook has no worker daemon to POST to.

Every nested launch runs with the `CLAUDECODE` / `CLAUDE_CODE_CHILD_SESSION` nesting markers stripped
from the child environment; with them set the binary refuses or misreports the session.

The script **needs a dev container** — the Go toolchain sidecar has no `claude` — so it is never a
gate step. It is self-verifying instead: it fails if a golden does not parse or if a value of a shape
the scrub maps survived the scrub, and it rewrites `provenance.json` on every run.

## When a re-capture is owed

Nothing in this repo pins the binary the captures came from: an environment's `claude` arrives in the
local-home image and follows upstream's release cadence rather than anything KubeCoder declares, so
the goldens go stale silently. What ties an upstream bump to re-capturing them is a **standing chore
on the issue tracker**, deliberately not a gate: the capture needs a dev container and a logged-in
credential, which no gate step has, and upstream releases often enough that a check on it would sit
red. Re-capturing is cheap — re-run `capture.sh`, read the diff, commit what the binary now emits —
and `provenance.json`'s `claudeVersion` says which binary the captures in the tree answer for.

## The scrub

The scrub is **textual, over the raw bytes**, with one identifier map per capture group. Ids that
cross files inside a group stay referentially intact — a transcript's `parentUuid` chain, the session
id a stream shares with the transcript it wrote — and groups are independent, so two goldens from
different runs are two sessions. Nothing is trimmed, renamed or re-serialised: fields and whole
events no worker parser reads stay in.

| Shape | Synthetic value |
| --- | --- |
| uuid | `00000000-0000-4000-8000-<group><10 digits>`, `<group>` being `01` success, `02` error, `03` task, `04` hooks, `05` interactive |
| `msg_` / `req_` / `toolu_` ids | the prefix plus 24 digits |
| task id | `t` plus 8 digits |
| the claude.ai bridge session, in both its shapes (`cse_…`, `/code/session_…`) | 24 digits |
| `pid` | `424242` |
| the messaging socket | `/tmp/cc-socks/424242.sock` |
| `procStart` | `10000000` |
| `pidDomain` | `linux:0…0:pid:[4026531836]` |
| `tmux` | `claude-shim-capture:@0.%0` |

Because it maps by shape and by a small set of keys, a live value in a shape it does not map survives
it, and the script's own verification pass can only re-check the shapes the map covers. An assistant
`thinking` block's `signature` is one such: an opaque blob the scrub never touches, carried through
into the goldens as captured.

## What the captures turned out to hold

Taken as captured, not corrected:

- the error `result` is `subtype: "success"` with `is_error: true` — the subtype does not carry the
  failure;
- `task_notification` carries no `usage`;
- every headless stream opens with a `hook_started` / `hook_response` pair *before* `init`, because
  the capture container had a managed hook registered;
- `thinking_tokens`, `task_updated` and `background_tasks_changed` have no worker reader, as the
  transcripts' bookkeeping records do not, and are replayed unchanged.
