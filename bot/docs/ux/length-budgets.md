# Message length budgets

Telegram rejects a message over ~4096 rendered characters. Almost every string the bot renders comes
off the wire and is bounded by nothing in the contract — an operator's setup hooks, a repo path, an
agent's notification, an exception text embedded in an issue detail. So the render layer bounds them
itself, and the arithmetic below is what keeps the longest possible env card sendable.

## The clamping primitives

Most free strings go through `_clamp_escaped(raw, budget, keep=…)`. It HTML-escapes the value
so the **escaped** result fits `budget`, marking the cut with a literal `…`.

One **button label** is clamped: a session row, labelled with the session title, takes the sibling
`_clamp_plain(raw, budget)` — whose only call sites are the two inside `_session_row_labels`, the
base clamp and the shorter re-clamp a disambiguated row takes. Both session screens lay their rows
out through that one function, so the bound is the same on either. Telegram button text is plain,
never `parse_mode=HTML`, so it clamps without escaping — an escaped label would put a literal
`&amp;` on the button. Same visible contract otherwise: keep the start, mark the cut with one
trailing `…`. No other button label is clamped: the env list's `{icon} {label} · {status}` row (with
its ` · recovery` suffix), the repo picker's repo name and the launch-folder picker's candidate path
are all unbounded by the render layer. So is the samba UNC path, built from `endpoints.host` — that
is the controller's own generated name or an IPv4 address, so the worst case is measured rather than
clamped. And so is the env list's withheld-ids line ([button-rows.md](button-rows.md)): the ids are
escaped, but neither clamped nor capped by count.

Two details of `_clamp_escaped` are load-bearing. It slices the **raw** string and re-escapes, never
the escaped HTML — cutting escaped text could split an entity like `&amp;` into garbage. And what it
keeps is the **longest** slice that fits, exactly: `_shrink_to_fit` binary-searches the kept length,
which is well defined because `esc()` is per-character and never shrinks, so a slice's escaped length
grows monotonically with it. Exactness is what makes a *share* of a budget mean the same thing at any
escape density — the two-ended cut below hands its tail a fixed number of rendered characters, and a
closing sentence has to fit in them whether the text being elided expands 1× or 6×.

`keep` names which end of an over-length value survives — one mode per shape of value:

- **`"start"`** keeps the opening, which is how a command, a URL or a path reads.
- **`"end"`** keeps the end, where an error lands.
- **`"both"`** keeps the opening **and** the closing and elides the middle, marking that one cut with
  a `…` between them. It is for producer-authored prose whose *last* sentence is the instruction the
  operator acts on — an `EnvIssue.detail` and the `status_reason` rider that promotes one — where a
  keep-start cut drops exactly the remedy. The tail takes half the body budget rounded up: 200
  rendered characters of the issue detail's 400 and 100 of the rider's 200, each clearing the longest
  closing sentence any controller producer writes at that budget (135 and 95). The two halves come
  off disjoint slices of the raw string — the tail is taken from what the head left — so an
  escape-heavy value can never print the same characters on both sides of the marker. The
  producer-side half of the bargain — a detail closes on its remedy and its fixed prose fits inside
  400 — is [the controller's](../../../controller/docs/state/issues-channel.md).

One field is bounded at **both** kinds of site: the session title labels a button (`_clamp_plain`)
and, one tap later, is also the session detail's own body line (`_clamp_raw_escaped`). There the
60-char budget counts **raw** characters, not escaped ones — the detail clamps the identical raw
prefix `_clamp_plain` would and escapes what survives, rather than bounding the escaped form the way
every other body field does — so the row and its detail cut at the same point, byte-identical,
instead of merely sharing a number. A row whose label collided is the one exception: it spends part
of the 60 on its ` (claude-2)` suffix ([button-rows.md](button-rows.md)), so it keeps a shorter
prefix of the title than its detail does. The **cap** is the same 60 either way — the suffix comes
out of the budget, never past it — which is what keeps this table's entry the whole story.

## Per-field caps

| Field                                   | Budget | Cut   |
| --------------------------------------- | ------ | ----- |
| `status_reason` (card header, failed alert) | 200 | both  |
| Each `repo` / `ref` / `profile` meta field | 100  | start |
| Each issue title                         | 120    | start |
| Each session title                       | 60     | start |
| Each issue detail                        | 400    | both  |
| Each setup step's command                | 200    | start |
| Each failed step's output tail           | 600    | end   |
| Each port link's label                   | 30     | start |
| Each port link's url                     | 90     | start |
| A degraded agent notification's body     | 3900   | start |
| The restart alert's reason               | 200    | start |
| Each judged environment's detail (timer alert and detail) | 200 | start |
| The sessions a timer's forced stop ended, joined (forced-stop alert) | 1000 | start |
| Each environment name on a timer's detail | 100   | start |
| A timer's `cron` expression (detail)     | 100    | start |
| Each run's result excerpt (timer detail) | 200    | start |
| A timer's prompt (timer detail)          | 800    | start |

Two lists are additionally capped by **count**, with the remainder summarised as one `… and N more`
line: at most 3 port links, and at most 5 judged environments under a timer's skip or failure.

A timer's title and repo are not clamped: the controller bounds a title at 64 characters and GitHub
bounds a repo. An environment's name is bounded too (64, the rename rule), but it escapes up to six
times over and a timer's detail can name environments eight times — the run in flight, both records
and five judged lines — which is what its 100-character fit is for. With every timer cap maxed at
once, and every free string escaping at the widest substitution, the skip / failure message, the
forced-stop message and the detail each stay under the limit (`test_render.py`'s
`test_the_worst_case_timer_notification_fits_telegram`,
`test_the_worst_case_forced_stop_notification_escapes_and_fits_telegram` and
`test_the_worst_case_timer_detail_fits_telegram`).

## Two sections have a ceiling instead of a count cap

The failed-setup steps and the issues list are the **elastic** contributors: the number of setup steps
is uncapped by the contract — one per operator `setup:` hook plus one per checkout the worker sets up
at pod start — and continue-through-failure lets every one of them fail, while `Environment.issues` is
a list with no length bound. Per-entry clamping alone would still scale without
limit, so both sections are **budget-driven**:

- The first entry always renders — each entry's own fields are individually bounded, so one alone can
  never exceed the ceiling.
- Each further entry is added only while the running total stays under the ceiling.
- Whatever is left becomes one `… and N more` tail.

The running total counts **each line plus the `"\n"` the join adds**. Without that, a section of many
tiny failed steps overshoots by roughly one character per step; counting the join is what makes the
ceiling a *true rendered-length* ceiling that everything else can rely on.

The issues ceiling is `_ISSUES_BUDGET` (800). The setup step ceiling is `_SETUP_BUDGET` (2400) **minus
what is charged to it**.

## The charging rule

The setup section pays for two things that are not its own steps: the *Open in Headlamp* link, and the
whole issues section above it. Both costs are **subtracted from the step ceiling** rather than added on
top of it.

This is not tidiness. A per-section budget only adds up while the sections are **mutually exclusive** —
the port links render under `running` only, so they never share a card with an error-only section. The
issues channel is not gated on status at all, which is the entire point of it, so the running branch
carries the port links, the samba line *and* the issues at once. Adding the issues on top of the
setup ceiling, or the Headlamp link on top of it, puts both branches past the 4096 limit.

Charging both against the setup ceiling inverts what gives way: however long the surfaced link and the
env's issues run, it is the **failed steps** that get summarised, never the 4096 limit. The steps are
the elastic contributor; the issues are the operator's actual signal.

## The measured guards

Worst-case tests sweep every setup-step shape (tiny steps pack the newline overhead hardest) and every
issue-list shape against every per-field cap maxed simultaneously, across all three link shapes the
renderer can produce: a link sized exactly at `_HEADLAMP_LINK_BUDGET` (the longest one that can be
emitted, since anything past it is dropped whole), the realistic ~85-character link the controller
mints, and no link at all.

The branch maxima are **3110** (error) and **3637** (running), reachable with a link and without one
alike — so a link never *raises* the bound, and the exact-length guards sit at **3095** and **3622**.
The guards are non-vacuous: a link genuinely renders where
one is passed. The worst-case env is a **recovery** one, which is what makes those the maxima: the
mode rider is 23 rendered characters of fixed chrome on the header that a normal env does not pay.

The session detail screen is not part of this sweep — it is not the env card. Of its three lines
(name + state, the title, cwd + age) only the title is clamped, and it tops out at 360 rendered
characters — the maximum is a title of exactly 60 raw chars, which fits the raw budget and is
escaped whole at the widest expansion `esc()` makes (6×, `'` → `&#x27;`); anything longer is cut to
59 kept chars plus the `…` and renders shorter. The name and the cwd are escaped but not clamped,
so nothing in the render layer bounds those two lines.
