# Status, labels, and value formatting

How individual values reach the operator: the status header, the name an env goes by, and the handful
of formatters that normalise raw contract values. What the env-detail *body* is assembled from is in
[env-card.md](env-card.md).

## The status header

The status is a **single header line** — `{icon} <b>{Word}</b>`, plus at most two riders — and there
is no separate status line, so the icon and the word each appear exactly once.

| Status       | Icon (`_STATUS_EMOJI`) | Word (`_STATUS_WORD`) |
| ------------ | ---------------------- | --------------------- |
| provisioning | 🛠️                     | Provisioning          |
| running      | ✅                     | Running               |
| stopping     | ⏳                     | Stopping…             |
| stopped      | ⏸️                     | Stopped               |
| starting     | ⏳                     | Starting…             |
| deleting     | 🗑️                     | Deleting…             |
| error        | ❌                     | Error                 |

Transient words carry a trailing `…`. An unknown status falls back to `•` and to the raw status value
— both maps are read with `.get(..., fallback)`, so a future status renders rather than raising.

**The icon comes from `_env_icon`**, a function of the env's status **and** its issues channel: a
`running` env carrying a warning-severity entry heads ⚠️ instead of ✅, so the icon cannot read
healthy while the body reports a problem. That substitution is the *only* one — every other status
keeps its own icon, and a `running` env whose channel holds errors alone still heads ✅, the error
having its own ❌ on the line that explains it ([env-card.md](env-card.md)). The **env-list row**
takes its icon from the same `_env_icon`, so the warning is visible from the list rather than only
once the operator opens the card, and the two never disagree about one env; the row's ` · {status}`
word beside it still names the plain status, so the row says both. `_env_icon` has exactly those two
callers, and the per-status map is reached through it and nowhere else. The **word** comes from
the caller when one is passed, else from `_STATUS_WORD`. Two things pass one: the bot's own reading of
a change it observed ([../runtime/fleet-view.md](../runtime/fleet-view.md)) — the arrival words
`Creating…` / `Ready` / `Stopped` / `Failed`, and `Restarted` for an observed involuntary restart —
and the create handler, which passes `Creating…` for a fresh direct create. A caller-passed word never
moves the icon, so an announced restart shows the running icon beside the word `Restarted`.

A change that carries no word at all — a detail moving under an unchanged status, an env already held
at the status it arrives at — heads the card with the env's own `_STATUS_WORD`. A caller-passed word
is therefore transient: it stands from the pass that set it until that env's next such re-render,
which replaces it with the status word. `Ready` and `Restarted` are both the `running` status and are
carried by the word alone, so each lasts exactly that long — both re-head as `Running` — and the
create handler's `Creating…` gives way to `Provisioning`. Only the word moves: the icon rule above is
unchanged, and so is the rest of the card.

## The two header riders

Both ride the header line, in this order, and both are absent when they do not apply — no dangling
separator either way:

1. **The mode.** An env whose `Environment.mode` is `recovery` carries ` · <b>Recovery mode</b>`
   directly after the word: its pod is a minimal stand-in rather than the environment its operator
   declared ([the controller's recovery-mode doc](../../../controller/docs/lifecycle/recovery-mode.md)).
   It is a plain branch on the wire field — never a match against the prose of the issue that
   explains it, which renders through the generic channel like any other entry
   ([env-card.md](env-card.md)). Placing it **after** the caller's word is what stops an arrival at
   `running` from heading a floor pod's card `✅ Ready` with nothing qualifying it: it
   reads `✅ Ready · Recovery mode` instead.
2. **The curated `status_reason`**, joined by ` — ` and clamped to `_STATUS_REASON_BUDGET`.

The **env-list row** carries the mode too, as ` · recovery` appended to `{icon} {label} · {status}`.
Button text is plain and never HTML, so the row spells the wire's own value — and it reads *beside*
the status rather than replacing it, a recovery env being stopped or running like any other.

## The display label

An env is named by its **display label**: its operator-set display name when one is set, else its
`env_id`. The fallback rule lives in exactly one place — `display_label_or(name, env_id)`, with
`display_label(env)` delegating to it — so there is no inline `name or env_id` conditional anywhere
else. Both `None` and the empty string count as unset.

The label is the primary name in every view: the env list, the env-detail title, the confirm dialogs,
the deleted line, the agent-notification scoping label and the capacity list.
**Callback routing and message tracking always key on the `env_id`**, never the label — a rename never
changes the `env_id`.

On the env-detail card the bold title is the label, and when a name is set the `env_id` rides a
secondary identifier line directly below it (it stays the Headlamp / kubectl handle). When no name is
set the label *is* the `env_id`, so that line is suppressed rather than printing it twice.

Three sites hold no `Environment` and resolve the label another way:

- **Confirm dialogs** GET the env first, purely to label the copy; a GET failure renders the refusal
  and no dialog.
- **The capacity view** is passed an `env_id → label` map the handler builds from `list_environments`,
  because a `CapacityEnvironment` carries no name. An unmapped row falls back to its `env_id`.
- **The `gone` and `notification` frames** carry no name at all — just the env-id — so those resolve
  the label from the env the bot holds ([../runtime/fleet-view.md](../runtime/fleet-view.md)), read
  before a departure drops it. A frame for an env the bot never held falls back to the env-id.

## Escaping

Everything goes out `parse_mode=HTML`, so every operator- or producer-supplied string is escaped
through `esc()` before interpolation. There is exactly **one** deliberate exception: an agent
notification's body is passed through verbatim so the agent's own Telegram markup renders —
malformed HTML from the agent is the agent's problem, and the degrade path
([../runtime/event-rendering.md](../runtime/event-rendering.md)) catches the fallout. The scoping label
around it is still escaped.

Free strings are additionally clamped — see [length-budgets.md](length-budgets.md).

## The value formatters

- **Session title.** The worker-derived label a session goes by, rendered **as the wire gives it**:
  the field is required and never empty — an untitled session carries its own name, substituted at
  the worker — so the bot writes no `title or name` fallback anywhere and never derives a label of
  its own. It is free text lifted out of a Claude transcript, so it is escaped in the body like
  every other producer string and bounded at both of its render sites
  ([length-budgets.md](length-budgets.md)). It labels every row of both session screens, which is what
  tells two sessions apart from a list alone — and where two titles clamp to the *same* label each
  of those rows also carries its session's name, which the worker allocates one per live session
  ([button-rows.md](button-rows.md)).
- **Relative age.** A session's last activity renders on that session's detail as a coarse
  **single-unit** age — `just now` under a minute, then minutes / hours / days with correct singular
  and plural, and no "ago" suffix — never an ISO timestamp. `now` is caller-supplied so the renderer
  stays pure and the result is deterministic; a naive datetime on either side is defensively treated
  as UTC, and a future timestamp reads as `just now`.
- **Working directory (D087).** A session's recorded absolute cwd renders on its detail relative
  under `/work`:
  `/work/DesignAssistant` → `DesignAssistant`, `/work/a/b` → `a/b`. `/work` itself, a bare `/work/`,
  and any non-`/work` path render verbatim — the trailing slash on the prefix is load-bearing, since
  it is what keeps `/workshop` from being read as a child of `/work`. This is **display-only**: the bot
  never stores, matches or sends a cwd, so the transform never feeds back into anything. It mirrors the
  worker's own `displayCwd`, degenerate-case guard included. The launch-folder picker's candidates
  arrive already `/work`-relative and are **not** put through it.
- **Capacity memory.** Every memory figure in the capacity view — the header's usage and allocatable
  total, and each env's usage and limit — is normalised to a uniform `Gi` to one
  decimal by `_to_gi`. The controller's figures are free-form k8s quantity strings in mixed units
  (`Ki` / `Mi` / `Gi` / a bare byte count, binary or decimal suffix), and the bot normalises them in
  the render layer rather than showing the operator mixed units. Multi-char binary suffixes are
  matched before the single-char decimal ones so `Mi` wins over `M`. An unparseable quantity is
  returned **verbatim** rather than raising — the same degrade posture as the two status maps.
- **The admission pair.** The capacity view's third header line is the one line on that screen that
  states a limit: `Running environments: <b>1</b> / <b>5</b>`, from `running_environments` and
  `max_environments` verbatim. Neither is computed here — the numerator is the wire's own slot
  count, never `len(cap.environments)`, since a stopped env is a row below that holds no slot. An
  **uncapped node** carries no `max_environments`, and the line renders the count alone: no trailing
  slash, no `None`, no invented cap. The label is `Running environments:` rather than
  `Environments:` because the env-row section header below already reads the latter, and the
  collision would invite reading the numerator as the row count. It is a **header** line, not part
  of the env section, so a node with no envs still states its pair where that section is omitted.
  While `overflow_environments` is above 0 — environments a scheduled timer run started on an
  overflow slot above the cap — the line adds `(1 on a timer overflow slot)` or `(N on timer
  overflow slots)` (`_on_overflow`), so a count above the cap reads as intended: `Running
  environments: 9 / 8 (1 on a timer overflow slot)`. At 0 it reads as before.
- **The capacity percentage.** The usage line's share of the node is not a wire field:
  `_percent_tail` computes it from the two parsed quantities, at one decimal. It returns an empty
  tail — leaving the line its figures alone — when either quantity is unparseable or the allocatable
  total is zero, so no ratio is guessed and nothing divides by zero. It is the view's **only**
  computed ratio: the node-level `committedMemory` the wire also carries is not rendered, and neither
  is the overcommit factor over it — admission counts environments rather than summing memory (D066),
  so that figure gates nothing and the screen leaves it out. The per-env `committedMemory` still
  renders, as the limits half of an env row.
- **A pod's restart reason is not formatted at all.** `PodInfo.restart_reason` is a raw Kubernetes
  token (`OOMKilled`, `Error`), and the involuntary-restart broadcast escapes it and prints it
  verbatim under its own clamp. The bot keeps no token→label map: inventing one would put the bot's
  wording between the operator and what Kubernetes actually said.
