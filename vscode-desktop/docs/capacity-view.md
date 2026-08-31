# The capacity view

The second view in the container, pinned to the bottom by being second in the manifest's list.

## When it reads

Capacity is not on the state stream, so it is read — and the read is bounded by two facts rather
than by a button:

- **only while the view is visible.** A view collapsed to its header, or one whose container is not
  open, costs the controller nothing — which is also what makes remembering the collapsed state
  worth something.
- **while it is visible, every move of the fleet re-reads it**, since the figures are a function of
  which environments hold a pod — with one exception, a `sessions` change, which moves no pod
  ([fleet-state.md](fleet-state.md)). A burst of frames collapses into one further read: a change
  arriving under a read in flight marks the figures stale and the loop goes round once more when
  that read lands.

A generation guard drops an answer read with a credential that has since been dropped, so figures
never repaint into a window that has just lost its credential.

Neither view declares a manifest `visibility` and nothing collapses a view from code: the collapsed
state is the host's alone, and it survives a restart because VS Code remembers it.

## The rows

| Row | What it shows |
| --- | --- |
| **Memory** | measured usage across the whole node against its allocatable total, with a percentage tail. A metrics read that failed reports no usage rather than a zero |
| **Committed** | summed container limits — dev container and sidecars — of every environment holding a live pod |
| **Running environments** | the admission gate's slot count, expanding to a per-environment breakdown |
| **Node** | the node the fleet is on |

Two figures deliberately may exceed what looks like their ceiling, and both say so in their hovers:
the memory row is the **whole node's**, system pods included, so it may exceed the sum of the rows
under the count; and admission is a count cap that deliberately overcommits, so the committed
figure may exceed the allocatable total.

The **count row is the one row that states a limit**, and its numerator is the wire's own slot
count, never the length of the list under it — a stopped, pod-less environment is a row that holds
no slot. It turns yellow and rewrites its hover in two cases:

- **at the cap** — the admission gate refuses the next create or start until a slot frees up;
- **with no configured cap at all** — which is *not* an absent limit. A node carrying no entry in
  the controller's node configuration has every create and start on it refused, so an uncapped
  reading is a warning rather than a licence.

The per-environment children are labelled from the fleet **this window holds**, and each carries
its measured-against-committed figures, or its committed figure alone where the environment holds
no pod and nothing was measured. They take the status-only icon the fleet tree draws, so one
environment never appears with two different icons across the two views.

Memory quantities are normalised to `Gi` the way the bot normalises them; nothing else of that
screen is ported.

**A refusal is a row, not a popup** — `Capacity unavailable`, carrying the cause. Nothing about
capacity is worth interrupting the operator for.
