# The Kubernetes watch

The watch is the controller's single source of live env state (D002): it never polls the worker for
env state and never does a fresh `get` in the request path — reads come from the cache the watch
feeds ([reconcile-from-cluster.md](reconcile-from-cluster.md)). What that cache cannot survive is a
process restart, which is why one durable fact is stamped off these same observations
([pod-alive-marker.md](pod-alive-marker.md)).

## list → watch → relist

`WatchLoop` (`watch.py`) runs one daemon thread per watched kind — pods and Services, and where it has
to, [KubeCoder's own Service](#kubecoders-own-service-is-a-kind-of-its-own) — each doing
`list → watch → relist`. The first two normalise objects into the `LiveCache` (`live.py`). An **initial
synchronous resync** lists every kind and warms both halves of the cache before `/readyz` flips ready
and before any thread starts; after that the streams keep them current, and a one-time `on_synced`
publishes every env's projection, which is what seeds the state streams' change gates
([change-reconciler.md](../surfaces/change-reconciler.md)).

That warm-up itself fires no `on_change`, but each thread's own opening `list → watch` does. It is
issued with no `resourceVersion`, so the apiserver replays every object that already exists as a
synthetic `ADDED` before the first real event — a **boot burst** of one hook entry per surviving pod
and Service, saying what exists rather than that anything changed. Two consumers below have to know
the difference: the [departure detector](../lifecycle/departure.md) takes no verdict at all until the
lifespan arms it after the boot stuck-env pass, and that pass is what decides for the envs whose pods
went while the controller was down.

After each cache change the loop calls `on_change` with the env-id. Five consumers are composed onto
it, in this order: the [pod-alive observation](pod-alive-marker.md), the
[last-Ready restart watermark](ready-watermark.md), the
[uncommanded-departure detector](../lifecycle/departure.md), the event reconciler, and the
notification manager's subscriber start/stop. **Observation and detection run ahead of the
reconciler**, so the reconcile that follows derives status from the state *this* event carries — which
is what makes a departure go `running → error` in one step, with no `starting` flicker.

Note what the hook is **not**: it is not a pod-delete hook. It fires for every pod **and** Service
event, the boot burst above fires it for every object that already exists, and the replay below
fires it for every env the controller knows about on each reconnect and each new address of
KubeCoder's own — which is exactly why a departure whose pod events were lost in a stream gap is
still caught.

## Self-healing and the crash-only watchdog

A stream that ends — a clean server-timeout reconnect, or a 410/network error — triggers a **relist +
replay**, so a DELETE or a transition missed during the gap is still reconciled. Both halves of it
are narrower than the warm-up (D132):

- **The relist replaces only the reconnecting kind's cache.** The two streams reconnect
  independently and a wholesale replace is a *snapshot* overwrite, so a pods reconnect that also
  replaced the Services cache would roll it back to the moment of that list, discarding whatever the
  Services stream had already applied past it — and vice versa. Each stream owns its own cache; only
  the warm-up fills both.
- **The replay drives the caches ∪ the durably-known env-ids** (`MetadataStore.list_env_ids`, wired
  in at both composition roots). The caches alone are not that set: a port-less env (no Service)
  whose pod vanished during the gap holds an entry in neither, so a cache-only replay would skip it
  and leave it on whatever status it carried before the gap.

Beyond that the loop carries a resilience layer:

- a **client-side read timeout** strictly greater than the server-side watch timeout, so a genuinely
  hung apiserver read raises and reconnects instead of blocking the thread forever;
- a per-kind **last-activity** clock, updated on every received event — including events the loop
  ignores, since the signal wanted is "the stream is delivering". The warm-up seeds **every** clock
  before any thread starts, so the watchdog has no first-window false positive; a reconnect re-seeds
  **its own kind alone**, because marking them all would let a healthy Services stream hide a wedged pods
  stream indefinitely. `/readyz` reports a thread unhealthy once its activity is older than the
  **staleness deadline**, even if the thread is technically alive;
- a **crash-only watchdog** thread that, when a watch kind is dead or stale, exits the process with a
  non-zero code so the kubelet restarts the pod with a fresh watch. It never fires during shutdown.

`stop()` sets the loop's stop event and returns; nothing joins the threads, and they are daemons, so
one can still be running when the process exits. A thread that hit the error backoff is the case that
shows: it wakes a couple of seconds later, relists and replays `on_change` over every known env id
once more, and only then sees the flag. Everything hanging off the hook therefore has to tolerate a
poke that arrives after shutdown began ([notifications.md](../surfaces/notifications.md)), and a test
that starts a real loop has to take its threads down deterministically
([testing.md](../testing.md)).

## KubeCoder's own Service is a kind of its own

Where KubeCoder's links to itself go by the address of its own Service
([own-address.md](../architecture/own-address.md)), a third thread, `watch-own-service`, watches that
one Service. It selects it **by name** (`metadata.name`), because the chart makes it and it carries none
of the managed labels the other two go by. It fills no cache slot: each state goes to
`OwnAddress.observe`, a Service that isn't there as no address. An event that changes the address runs
the reconnect's replay, since every env's links to KubeCoder start with it; any other event drives nothing.
The thread is held to the freshness deadline like the other two, so a hung one restarts the controller.
Where `externalBaseUrl` is set, or no Service is named, there is no third thread.

## Front Services are skipped

An env's HTTPS-offload front Service shares the `homelab.local/env-id` label but is not the env's
main Service; the watch identifies it by its marker label and skips it in both resync and event
handling, before it can touch the main-Service cache slot or fire a reconcile —
[https-offload.md](../kubernetes/https-offload.md).
