# The held fleet, and what an observed change means

`FleetView` (`fleet.py`) is the bot's in-memory picture of every environment, and the decision layer
over it: given one pushed projection, it says which word heads the card and which standalone messages
fire. It is deliberately apart from the rendering that acts on it
([event-rendering.md](event-rendering.md)) — `EventRenderer` owns one privately.

The controller pushes **state**, never words
([topology.md](../../../docs/architecture/topology.md), D225). Working out whether a change is a
lifecycle moment the operator should hear about is the client's job, because only the client knows
how many seats it is speaking to: the same flip is one Telegram message here and one marker per
window in the VS Code extension.

## Seeding is silent; observing is not

`seed(envs, retain=…)` adopts the fleet as it stands, **replacing** what was held. It is run on every
connect to the fleet stream ([fleet-subscription.md](fleet-subscription.md)), and nothing in it is
observed, so an env already failed — or already restarted — at seed time announces nothing.

Replacing rather than merging is what the reconnect needs: an env deleted while the bot was away
rides no departure frame it can see, so a seed that only added would leave that env standing in the
list a chat is showing forever.

`retain` is the one exception, and it is the fetch's own second class: the `unprojectable` env-ids
the controller could not project ([controller-client.md](controller-client.md)). Those envs are
present, and the fetch simply carries no state for them, so each one the bot already holds survives
the replacement exactly as it stood — its projection and its restart facts both. The restart facts
ride along rather than being recomputed, because they advance only when a restart is *announced*: a
recomputed baseline would announce a restart the operator has already been told about. An env in
`retain` the bot does not hold is nothing to retain, and is skipped rather than adopted.

Silent is not inert. `EventRenderer.seed`, which drives this one, re-renders what it adopted into the
messages already on screen — a departure line, the cards, each chat's list — by edit and with no
announcement ([event-rendering.md](event-rendering.md)). What this section rules out is a *word* and
a standalone message, not a pixel.

Everything after the seed is an **observation**, and only observations announce. A change the bot did
not observe is therefore never announced — one that landed while it was restarting, or a status that
flipped and reversed between two frames, since the stream coalesces per env
([fleet-stream.md](../../../controller/docs/surfaces/fleet-stream.md)). That is the accepted cost of
deciding this at the client, not a defect.

The bot stays **diskless**: the seed is a fetch and the map is in memory. There is no durable
last-rendered store and no state on the bot's own node.

## The header word comes from the status the bot watched the env arrive at

`_ARRIVAL_WORD` maps the four settled statuses to the word that heads the card:

| status | word |
| --- | --- |
| `provisioning` | `Creating…` |
| `running` | `Ready` |
| `stopped` | `Stopped` |
| `error` | `Failed` |

The transient statuses — `stopping`, `starting`, `deleting` — are deliberately absent: passing
through one is no lifecycle moment of its own. They, and any change to an env the bot already holds
at that status, carry **no** word, and the card heads with the env's own synthesized status word
instead ([../ux/status-formatting.md](../ux/status-formatting.md)).

An env arriving at `running` is `Ready` however it got there — a first build, a resume and an
auto-start are one word, because the bot sees one status and the controller ships nothing that would
tell them apart.

A **first sighting** — an env that showed up after the seed — is an arrival like any other and
announces.

## `Restarted` comes from the pod's own facts

An involuntary restart is not a status flip: the pod goes down and comes back `running`, so there is
no arrival to read a word off. The bot watches the three pod facts every projection carries instead —
`restartCount`, `restartReason` and `restartExitCode` — and announces when all of these hold:

- the env is `running` and has a pod;
- that pod reports a **restart reason** (a clean restart reporting none announces nothing);
- the triple differs from the one held for that env.

The triple advances **only on an announcement**, which is what keeps a reason that flaps without a
further restart — the same triple arriving again after a clean snapshot in between — from announcing
twice. A seed entry and a first sighting are baselines, not restarts, so an env whose pod restarted
before the bot ever saw it is silent.

`Restarted` **beats** the arrival word on the one change that can carry both — an arrival at `running`
with the restart facts moving — because what the card should say is what happened to the pod, not
that it is up.

## One observed change, one card, plus its standalone messages

`observe(env)` returns an `Observation`: the header word (`None` ⇒ the env's own status word), and
the two standalone messages the change fires. Both messages are separate broadcasts beside the card,
never edits of it ([event-rendering.md](event-rendering.md)):

- **the repo-cleanup notice** — an observed arrival at `running` with a cleanup pending (D165). It
  fires on *any* such arrival, so a first build reaching ready over a repo carrying dead weight gets
  it too; firing twice for one arrival is what the arrival gate prevents.
- **the restart notice** — every restart the bot announces, carrying the reason it announced on.

`forget(env_id)` drops a departed env, `environment(env_id)` hands back the env as last held — the
display name a `gone` or `notification` frame does not carry — and `environments()` is the fleet the
env-list render reads.
