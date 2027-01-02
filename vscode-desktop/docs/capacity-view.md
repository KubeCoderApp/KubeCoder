# The capacity view

The third view in the container, pinned to the bottom by being last in the manifest's list.

## When it reads

Capacity is not on the state stream, so it is read — and there is no refresh button
([conventions.md](conventions.md)), so the reads are **paced rather than pressed**. Four things ask
for one, and the view holds a single timer for whichever the state as it stands calls for:

- **nothing is read while the view is not visible.** A view collapsed to its header, or one whose
  container is not open, costs the controller nothing — which is also what makes remembering the
  collapsed state worth something. Neither that view nor one in a window with no usable credential
  holds a timer.
- **a view that becomes visible reads at once**, activation's own visibility snapshot included, and
  so does **a credential that lands**. Both are the operator's own move, so neither waits out a
  gap: what they just opened shows the fleet as it stands.
- **while it is visible the figures are re-read every five minutes** (`CAPACITY_TICK_MS`). The
  memory row is a node-wide `metrics.k8s.io` sample that moves with no relation to the fleet's
  projections, so an idle fleet pushes no frame and the panel would otherwise go on presenting the
  reading taken when it was opened.
- **a move of the fleet re-reads it too**, since the figures are a function of which environments
  hold a pod — with one exception, a `sessions` change, which moves no pod
  ([fleet-state.md](fleet-state.md)). This is the one read with a floor under it: no fleet-change
  read starts within ten seconds (`CAPACITY_MIN_READ_GAP_MS`) of the last one, which is what bounds
  a provisioning burst.

Both cadences are measured from when the last read **started**, not from when it landed, so a slow
answer does not push the next read out by its own duration. A burst of frames arriving under a read
in flight still collapses into exactly one further read, and that read waits the floor out rather
than going the instant the read in flight lands.

A generation guard drops an answer read with a credential that has since been dropped, so figures
never repaint into a window that has just lost its credential. Every read ends by scheduling again,
that one included — a discarded answer leaves the view asking the state as it now stands rather
than waiting on a read nothing will issue.

Neither view declares a manifest `visibility` and nothing collapses a view from code: the collapsed
state is the host's alone, and it survives a restart because VS Code remembers it.

## The rows

| Row | What it shows |
| --- | --- |
| **Memory** | measured usage across the whole node against its allocatable total, with a percentage tail. A metrics read that failed reports no usage rather than a zero |
| **Committed** | summed container limits — dev container and sidecars — of every environment holding a live pod |
| **Running environments** | the admission gate's slot count, expanding to a per-environment breakdown of the running environments and those starting or stopping |
| **Node** | the node the fleet is on |

Two figures deliberately may exceed what looks like their ceiling, and both say so in their hovers:
the memory row is the **whole node's**, system pods included, so it may exceed the sum of the rows
under the count; and admission is a count cap that deliberately overcommits, so the committed
figure may exceed the allocatable total.

The **count row is the one row that states a limit**, and its numerator is the wire's own slot
count, never the length of the list under it. A parenthetical after it names, as the bot does and
each only while its figure is above 0, the environments on a timer overflow slot
(`overflowEnvironments`) — `1 on a timer overflow slot`, `N on timer overflow slots` for more — so a
count above the cap reads as the scheduled timer runs the gate let past it
([admission.md](../../controller/docs/lifecycle/admission.md#the-timer-overflow-allowance-d283)),
then the capacity-exempt environments on the node outside the count (`exemptEnvironments`):
`5 / 5 (+2 exempt)`, `9 / 8 (1 on a timer overflow slot, +2 exempt)` (`besideTheCount`). The
uncapped line carries it too: `3 · no configured cap (+2 exempt)`. It turns yellow and rewrites its
hover in two cases:

- **at the cap** — the admission gate refuses the next create or start until a slot frees up; only
  a scheduled timer run's start may still take an overflow slot above it, and a capacity-exempt
  environment's start is not held to the count;
- **with no configured cap at all** — which is *not* an absent limit. A node with neither an entry of
  its own in the controller's configuration nor a default to fall back on has every create and start
  on it refused, so an uncapped reading is a warning rather than a licence.

The per-environment children are the running environments and those starting or stopping — a
first start (`provisioning`) counts as starting; stopped, errored and deleting environments are not
listed. They are labelled from the fleet **this window holds**, and each carries
its measured-against-committed figures, or its committed figure alone where the environment holds
no pod and nothing was measured. They take the status-only icon the fleet tree draws, so one
environment never appears with two different icons across the environment and capacity views.

Memory quantities are normalised to `Gi` the way the bot normalises them; nothing else of that
screen is ported.

**A refusal is a row, not a popup** — `Capacity unavailable`, carrying the cause. Nothing about
capacity is worth interrupting the operator for.
