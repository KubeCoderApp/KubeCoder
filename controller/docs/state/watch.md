# The Kubernetes watch

The watch is the controller's single source of live env state (D002): it never polls the worker for
env state and never does a fresh `get` in the request path — reads come from the cache the watch
feeds.

## list → watch → relist

`WatchLoop` (`watch.py`) runs one daemon thread per watched resource (pods, services), each doing
`list → watch → relist`, normalising objects into the `LiveCache` (`live.py`). An **initial
synchronous resync** warms the cache before `/readyz` flips ready (`start`); after that the streams
keep it current. After each cache change the loop calls back into `on_change` so the pod-alive
observation can stamp the durable marker (`pod_alive.py`, see
[storage-and-metadata.md](storage-and-metadata.md)), the event reconciler can emit on a status
transition, and the notification manager can start/stop a subscriber — composed in that order in
`build_context` (the observation runs **ahead of** the reconciler, so a decision taken off the marker
sees the state this event carries); a one-time `on_synced` baselines statuses without emitting.

## Self-healing and the crash-only watchdog

A stream that ends — a clean server-timeout reconnect or a 410/network error — triggers a **relist +
replay**: the cache is replaced wholesale and `on_change` fires for every cached env-id, so a DELETE
or transition missed during the gap is still reconciled. Beyond that, the loop has a resilience layer:

- a **client-side read timeout** strictly greater than the server-side watch timeout, so a genuinely
  hung apiserver read raises and reconnects instead of blocking the thread forever;
- a per-kind **last-activity** clock updated on every received event and resync; `/readyz` reports a
  thread unhealthy once its activity is older than the **staleness deadline** even if the thread is
  technically alive;
- a **crash-only watchdog** thread that, when a watch kind is dead or stale, exits the process with a
  non-zero code so the kubelet restarts the pod with a fresh watch.

## Front-Service filtering

An env's HTTPS-offload front Service shares the env-id label but is **not** the env's main Service (it
carries no LB IP/DNS). The watch identifies it by its marker label and skips it in both resync and
event handling, so a front Service never populates — and wipes — the env's main-Service cache slot,
and never fires a spurious reconcile. See [https-offload.md](../kubernetes/https-offload.md).
