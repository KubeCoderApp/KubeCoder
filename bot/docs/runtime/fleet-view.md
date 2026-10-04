# The held fleet, and what an observed change means

`FleetView` (`fleet.py`) is the bot's in-memory picture of every environment, and the decision layer
over it: given one pushed projection, it says which alerts the change fires. It is deliberately apart from the rendering that acts on it
([event-rendering.md](event-rendering.md)) — `EventRenderer` owns one privately.

The controller pushes **state**, never words
([topology.md](../../../docs/architecture/topology.md), D225). Working out whether a change is one
the operator should be alerted to is the client's job, because only the client knows how many seats
it is speaking to: the same flip is one alert in each alerts chat here and one marker per window in
the VS Code extension.

## Seeding is silent; observing is not

`seed(envs, retain=…)` adopts the fleet as it stands, **replacing** what was held. It is run on every
connect to the fleet stream ([fleet-subscription.md](fleet-subscription.md)), and nothing in it is
observed, so an env already failed — or already restarted — at seed time alerts nothing.

Replacing rather than merging is what the reconnect needs: an env deleted while the bot was away
rides no departure frame it can see, so a seed that only added would leave that env standing in the
list a chat is showing forever.

`retain` is the one exception, and it is the fetch's own second class: the `unprojectable` env-ids
the controller could not project ([controller-client.md](controller-client.md)). Those envs are
present, and the fetch simply carries no state for them, so each one the bot already holds survives
the replacement exactly as it stood — its projection and its restart facts both. The restart facts
ride along rather than being recomputed, because they advance only when a restart is *alerted*: a
recomputed baseline would alert a restart the operator has already been told about. An env in
`retain` the bot does not hold is nothing to retain, and is skipped rather than adopted.

Silent is not inert. `EventRenderer.seed`, which drives this one, marks what it adopted, so each UI
chat's live message is repainted onto it — by edit, and with no alert
([event-rendering.md](event-rendering.md)). What this section rules out is an alert, not a pixel.

Everything after the seed is an **observation**, and only observations alert. A change the bot did
not observe is therefore never alerted — one that landed while it was restarting, or a status that
flipped and reversed between two frames, since the stream coalesces per env
([fleet-stream.md](../../../controller/docs/surfaces/fleet-stream.md)). That is the accepted cost of
deciding this at the client, not a defect.

The bot stays **diskless**: the seed is a fetch and the map is in memory. There is no durable
last-rendered store and no state on the bot's own node.

## What an observed change fires

`observe(env)` folds the projection into the held fleet and returns an `Observation` — three flags,
one per alert ([event-rendering.md](event-rendering.md) sends them):

- **`failed`** — an observed **arrival at `error`**: the status differs from the one held, or the env
  is a first sighting. An env held at `error` that changes again alerts nothing, and neither does
  one the seed adopted at `error`.
- **`cleanup_notice`** — an observed arrival at `running` with a repo cleanup pending (D165). It
  fires on *any* such arrival, so a first build reaching ready over a repo carrying dead weight gets
  it too; firing twice for one arrival is what the arrival gate prevents.
- **`restarted`** — an involuntary restart the operator has not been told about (below).

Nothing else alerts. An env being created, coming up, starting, stopping or stopped fires none of
them: the operator ruled those moments noise, and the card shows them. A **first
sighting** — an env that showed up after the seed — is an arrival like any other.

## A restart comes from the pod's own facts

An involuntary restart is not a status flip: the pod goes down and comes back `running`, so there is
no arrival to read. The bot watches the three pod facts every projection carries instead —
`restartCount`, `restartReason` and `restartExitCode` — and alerts when all of these hold:

- the env is `running` and has a pod;
- that pod reports a **restart reason** (a clean restart reporting none alerts nothing);
- the triple differs from the one held for that env.

The triple advances **only on an alert**, which is what keeps a reason that flaps without a
further restart — the same triple arriving again after a clean snapshot in between — from alerting
twice. A seed entry and a first sighting are baselines, not restarts, so an env whose pod restarted
before the bot ever saw it is silent.

`forget(env_id)` drops a departed env, `environment(env_id)` hands back the env as last held — the
display name a `notification` frame does not carry — and `environments()` is the fleet the
env-list render reads.
