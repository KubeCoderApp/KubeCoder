# Session rows, and the verbs on them

An environment's children in the fleet tree, the fetch policy that keeps them honest without a
refresh button, and the cross-extension call the attach makes.

## Why sessions need a policy at all

Sessions are **not on the state stream**, and no frame announces one. The only session fact the
environment projection carries is the boot session's tmux liveness, and an unchanged projection is
published to nobody — so a second interactive session, and every headless one, move the wire not at
all.

So the only way this window learns a session list is to ask for it, and there is no refresh button
to press instead. That leaves the **cache's lifetime** as the whole of the policy:

- a list is fetched when a row is expanded and nothing is held for that environment;
- a held list is **read again every 15 s**, for as long as the row stays open **and the panel is
  visible**. A panel that comes back kicks the loop: it reads at once where the loop had exited, and
  otherwise lets the gap it is already sitting in run out;
- it is dropped when the row is **collapsed**, so the next expansion asks again;
- it is dropped when that environment's own projection moves — a narrow fast path, covering the
  boot session's liveness and a status leaving `running` and nothing else of the session set;
- it is dropped for every environment when the fleet is re-seeded or cleared.

Holding the rows between those moments is what keeps the whole-tree re-render that every frame
fires from re-asking the controller once per expanded row. A re-read that comes back with what is
already held fires nothing.

**15 s is the bound on how long a session started or stopped elsewhere — the TUI, the bot, another
window — can stay off an open row, and it is the only bound there is.** The extension's own session
verbs forget the list rather than waiting it out.

## Which rows are collapsible

A row carries a twistie **only while its environment is `running`**. Every route in the
worker-proxied family runs one gate and answers `409 conflict` at any other status, so a twistie
elsewhere could only ever open on a refusal.

**Headless sessions are rows like any other** — the list route is unified across both kinds and the
kind rides the hover. The tmux-only gate is on the attach button, not on the row.

## The row

- **Icon**: the sparkle, the same one the in-pod extension gives a session's terminal panel, so one
  session reads as one thing across the two extensions. A stopped session keeps the icon and loses
  the colour, exactly as a stopped environment row does.
- **Label**: the session's title. Beside it, as the row's `description`, the session's folder in
  the TUI's own form — relative to `/work`, absolute when outside it. The trailing slash on the
  prefix is load-bearing: it is what keeps `/workshop` from reading as a child of `/work`.
- **Hover**: the session's title, then its name with the state's and the kind's words, then the
  raw folder, then a coarse single-unit age. Like the environment hover it is not
  `supportThemeIcons`, for the same reason ([environment-rows.md](environment-rows.md)).
- **Id**: `<envId>::<name>`. Env-ids are DNS-label-safe, so a colon cannot occur in one and no
  child id can collide with the bare env-id an environment row carries — which is what keeps the
  host's selection and expansion straight across a re-render.

An expanded environment with nothing to show gets a **notice row**, not a popup: `No sessions` for
an empty list, `Sessions unavailable` carrying the cause for a refusal. The operator opened the
node; the answer belongs in it.

## The verbs

The row carries the arrow (attach) at `inline@1` and stop at `inline@2`, so both row kinds read the
same way left to right. The sparkle that **starts** a session is on the parent environment row, in
its reserved slot, and is on a `running` row and no other.

**Stop is ungated on liveness.** The delete removes the session and its slot either way, so it is
what clears a stopped row too. A `not-found` is silence, as the environment delete's is; every
other refusal is relayed, including the `409` a stopped environment answers — which is what stands
in for a re-check on that verb.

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

Both verbs forget the environment's session list when the call lands, refused or not.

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
intersected with `interactive` + `running`. The resolution settles once and never moves, so the
press takes no second gate; what a press can report is the cross-extension call **rejecting** — a
pod carrying no such command.

The in-pod side takes the session's **name and nothing else**, and resolves the folder off the
worker's own list, so no caller can ask for a panel in a folder its session does not run in. A name
that list does not carry as a running interactive session opens nothing and says so in that
extension's output channel. The checks are the boot restore's minus the two that belong to a
restore — no workspace-folder scoping, no ordering — leaving the well-formed check, the running
check and the headless exclusion. It takes focus, unlike the signal-driven open, because the press
that reaches it is in this window.

**A session that already has a panel is the in-pod side's own existing guard**: it skips, and
focusing that panel is out of scope. An attach that opens nothing is silent on both sides.
