# The Kubernetes watch

The watch is the controller's single source of live env state (D002): it never polls the worker for
env state and never does a fresh `get` in the request path — reads come from the cache the watch
feeds ([reconcile-from-cluster.md](reconcile-from-cluster.md)). What that cache cannot survive is a
process restart, which is why one durable fact is stamped off these same observations
([pod-alive-marker.md](pod-alive-marker.md)).

## list → watch → relist

`WatchLoop` (`watch.py`) runs one daemon thread per watched resource — pods and Services — each doing
`list → watch → relist` and normalising objects into the `LiveCache` (`live.py`). An **initial
synchronous resync** warms the cache before `/readyz` flips ready; after that the streams keep it
current, and a one-time `on_synced` baselines statuses without emitting so a restart does not
re-announce running envs.

After each cache change the loop calls `on_change` with the env-id. Four consumers are composed onto
it, in this order: the [pod-alive observation](pod-alive-marker.md), the
[uncommanded-departure detector](../lifecycle/departure.md), the event reconciler, and the
notification manager's subscriber start/stop. **Observation and detection run ahead of the
reconciler**, so the reconcile that follows derives status from the state *this* event carries — which
is what makes a departure go `running → error` in one step, with no `starting` flicker.

Note what the hook is **not**: it is not a pod-delete hook. It fires for every pod **and** Service
event, and the replay below fires it for every cached env-id on each reconnect — which is exactly why
a departure whose pod events were lost in a stream gap is still caught.

## Self-healing and the crash-only watchdog

A stream that ends — a clean server-timeout reconnect, or a 410/network error — triggers a **relist +
replay**: the cache is replaced wholesale and `on_change` fires for every cached env-id, so a DELETE
or a transition missed during the gap is still reconciled. Beyond that the loop carries a resilience
layer:

- a **client-side read timeout** strictly greater than the server-side watch timeout, so a genuinely
  hung apiserver read raises and reconnects instead of blocking the thread forever;
- a per-kind **last-activity** clock, updated on every received event and every resync — including
  events the loop ignores, since the signal wanted is "the stream is delivering". `/readyz` reports a
  thread unhealthy once its activity is older than the **staleness deadline**, even if the thread is
  technically alive;
- a **crash-only watchdog** thread that, when a watch kind is dead or stale, exits the process with a
  non-zero code so the kubelet restarts the pod with a fresh watch. It never fires during shutdown.

An env's HTTPS-offload front Service shares the env-id label but is not the env's main Service; the
watch identifies it by its marker label and skips it in both resync and event handling, before it can
touch the main-Service cache slot or fire a reconcile — [https-offload.md](../kubernetes/https-offload.md).
