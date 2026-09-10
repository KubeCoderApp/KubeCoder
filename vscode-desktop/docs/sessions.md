# Session rows, and the verbs on them

An environment's children in the fleet tree, how the stream keeps them current, and the
cross-extension call the attach makes.

## The rows come off the stream

The fleet stream carries an environment's **whole** Claude Code session set on its own `sessions`
frame, latest-wins per environment, and the controller seeds one frame per environment on connect —
empty sets included (`api/controller-api.md`). So a session created, ended or reaped anywhere (the
`kc` TUI, the bot, the MCP adapter, another window), and a title or last-activity that moved on a
Claude turn, reach these rows when the frame lands.

There is nothing here to fetch, cache, revalidate or drop: `FleetStore` holds the set
([fleet-state.md](fleet-state.md)) and `FleetTree.getChildren` is **synchronous**, rendering what the
store holds. The window asks the controller for no session list at all. The one moment an environment
has no set is between the reconnect fetch landing and the frames queued behind it draining — the
fetch drops the sets on its way in, all but a withheld environment's, precisely so a stale one
cannot outlive its connection, and the re-seeding frames are behind it, never in front.

A `sessions` change re-reads no capacity and re-probes no attachment: a session set moves no pod and
no transport.

## Which rows are collapsible

An environment row carries a twistie **iff it currently has sessions**, and its status is no part of
the question. A row that is a KubeCoder environment already says sessions are the thing it could
hold, so the missing expander is what says it holds none right now — which is why there is no
placeholder row saying so, and no notice row of any kind.

## Two rows are muted, and one of them carries no verbs

- **A headless session** is a driven engine session no operator is sitting in front of, so it reads
  as secondary: headless rows sort **below** the interactive ones as a block, each half keeping the
  worker's own order, and their labels are muted.
- **Every row under an environment that is not running** is *lingering* — the set the controller
  reads off that environment's own session registry when no worker can answer for it, which is the
  interactive sessions its next start restores (`api/controller-api.md`). Those rows are muted too
  and carry **no buttons at all**.

`SessionRow.lingering` is the second of those conditions, set from the environment's status when the
rows are built. The two treatments are deliberately **one** decoration rather than two, and the
environment's own row above is what says why a lingering row is muted. The two conditions never meet
on one row: a lingering set carries interactive rows only, because a headless session is an in-memory
reservation its worker never persisted.

The gate is the environment's **status**, not its worker's reachability. A running environment whose
worker has gone keeps live, actionable rows, and an action that does not go through reports the
controller's refusal as a proper notification — a quieter UI with no real loss of function. Its set
is thinner while that lasts: the controller has fallen back to the registry there too, so the
environment's headless rows are absent until its worker answers again.

## The row

- **Icon**: the sparkle, the same one the in-pod extension gives a session's terminal panel, so one
  session reads as one thing across the two extensions. A stopped session keeps the icon and loses
  the colour, exactly as a stopped environment row does. A **lingering** row takes the stopped tint
  whatever its `state` reads — that state names nothing that is running now. A live headless row
  keeps its state's tint; only its label mutes.
- **Label**: the session's title. Beside it, as the row's `description`, the session's folder in
  the TUI's own form — relative to `/work`, absolute when outside it. The trailing slash on the
  prefix is load-bearing: it is what keeps `/workshop` from reading as a child of `/work`.
- **Hover**: the session's title, then its name with the state's and the kind's words, then the
  raw folder, then a coarse single-unit age. On a lingering row the state word is kept — what the
  worker last said is what a lingering row is — but qualified `(last known)`, so the hover cannot
  read as a claim about now beside an icon that says stopped. Like the environment hover it is not
  `supportThemeIcons`, for the same reason ([environment-rows.md](environment-rows.md)).
- **Id**: `<envId>::<name>`. Env-ids are DNS-label-safe, so a colon cannot occur in one and no
  child id can collide with the bare env-id an environment row carries — which is what keeps the
  host's selection and expansion straight across a re-render.
- **`resourceUri`**: `kubecoder-session:/<envId>::<name>`, and **only on a muted row**. It is the
  resource the decoration provider tints the label through, the sibling of the environment rows'
  ([environment-rows.md](environment-rows.md)).

## The verbs

The row carries the arrow (attach) at `inline@1` and stop at `inline@2`, so both row kinds read the
same way left to right. A lingering row carries neither: its `contextValue` is the kind marker alone,
and every session-row menu entry is gated on one of the two verb tokens
([row-actions.md](row-actions.md)). The sparkle that **starts** a session is on the parent environment
row, in its reserved slot, and is on a `running` row and no other.

**Stop is ungated on liveness.** The delete removes the session and its slot either way, so it is
what clears a stopped row too. A `not-found` is silence, as the environment delete's is; every
other refusal is relayed, including the `409` a stopped environment answers.

**Create** reads the launch folders first; a refused read reports and starts nothing, since both
routes share one gate. **Zero candidates skip the picker** and start with no folder at all — that
test reads `cwds`, not the rows the picker would draw.

The one cwds read answers both halves of the list, so the picker costs one call
(`api/controller-api.md`, `GET /environments/{envId}/sessions/cwds`):

- the **candidates**, in the order the controller listed them (config-ordered, primary first — the
  only order that surface states);
- the environment's **configured launch folder** (`configuredCwd`, the folder a body-less start
  resolves to), **prepended** where the candidate list does not already hold it, and nowhere at all
  where it does.

Every row is a real path and every pick posts one. Rows render **verbatim**: the route answers the
`/work`-relative display form the session rows already render (D087) and `configuredCwd` arrives in
that same form, so nothing here re-renders or prefixes one and the no-duplicate compare is a plain
string match within one response.

Neither verb touches the store: the session set moves when its next frame lands, and nothing here
anticipates it.

## The attach is a cross-extension command

The arrow attaches the tmux session — and it can only do that for **the environment this window is
attached to**.

The mechanism is a command the **in-pod extension** contributes, `kubecoder.openSessionPanel`,
invoked by `executeCommand`. Both extensions run in the same window and a window has one command
registry across its two extension hosts, so VS Code routes the call across them. No wire contract
changes, and neither the controller nor the worker is involved.

That indirection is not a preference. The worker's own open-a-panel route is bound to loopback
**inside the pod** and is unreachable from a desktop; neither the worker's authenticated surface
nor the controller exposes an equivalent.

The desktop side's gate is the attached-window resolution ([open-transports.md](open-transports.md))
intersected with `interactive` + `running`, on a row that is not lingering. The resolution settles
once and never moves, so the press takes no second gate; what a press can report is the cross-extension call **rejecting** — a
pod carrying no such command.

The in-pod side takes the session's **name and nothing else**, and resolves the folder off the
worker's own list, so no caller can ask for a panel in a folder its session does not run in. A name
that list does not carry as a running interactive session opens nothing and says so in that
extension's output channel. The checks are the boot restore's minus the two that belong to a
restore — no workspace-folder scoping, no ordering — leaving the well-formed check, the running
check and the headless exclusion. It takes focus, unlike the signal-driven open, because the press
that reaches it is in this window.

**A session that already has a panel is answered with that panel**: the in-pod side reveals the
terminal panel and focuses that tab rather than opening a second onto the same tmux session. An
attach that opens nothing — a name the worker's list does not carry — is silent on both sides.
