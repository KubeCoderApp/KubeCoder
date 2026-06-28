# Component topology

What KubeCoder is made of and how the pieces talk. KubeCoder runs per-project dev environments on
Kubernetes; the parts are deployed together and there are no external consumers.

## The components

| Component | What it is |
| --- | --- |
| **controller** | The FastAPI control plane — "the brain." Owns all orchestration; reconciles env state from the cluster (see [no-database.md](../conventions/no-database.md)). |
| **worker** | The in-pod agent, one per env pod — a static **Go** binary. Sets the env up and serves a per-env REST surface; it is a pure server (see below). |
| **bot** | The Telegram menu adapter (python-telegram-bot). Holds no business logic; reconciles env state from the controller and renders a click-first menu UI. |
| **kubecoder-contracts** | The shared Pydantic wire-contract models — the executable counterpart of the three `api/*.md` contracts; imported by the controller and bot. |
| **vscode-extension** | A KubeCoder-owned VS Code workspace extension; a read-only client of the worker's localhost surface. A peripheral, not part of the control plane. |

## The call graph

```
operator (Telegram)
     │  taps menu buttons / types a repo name
     ▼
   bot ──① REST──▶ controller ──③ REST──▶ worker
       ◀─② events─            (k8s watch +    (env pod)
                               worker calls)
```

The operator drives the **bot**; the bot drives the **controller** over the north REST surface ①
and receives lifecycle events back on its callback sink ②; the controller drives the **worker** over
the south REST surface ③. The three surfaces are described in [wire-surfaces.md](wire-surfaces.md).

## The directional / trust rules

These constraints are load-bearing — they keep the control plane single-directional and the trust
boundaries simple:

- **The worker *server* never originates a call.** It is a pure server. The controller learns env
  and pod state from its **Kubernetes watch** (pods labelled `env-id`) and by *calling* the worker
  over ③: it pulls the worker's `GET /status` into an in-memory cache for a running env's live detail
  (advisory setup, session, tunnel) — it no longer reads any worker status file off the share, so a
  running env with a cache entry projects that detail and a stopped/unreachable env (no entry) shows
  none (D002). "setup complete" is just pod Readiness, not a callback. The controller *subscribes*
  to a worker SSE notification channel (D074/D097), but even there the controller is the client that
  dials — so the rule is "the worker *server* never dials out," not "no controller↔worker traffic."
- **The worker's in-pod CLI may call surface ① — but only for its own env (D101).** The non-serve,
  operator-invoked CLI modes are separate short-lived client processes acting *as the operator*; they
  may call the controller's inbound REST API restricted to their **own** env via a per-env
  self-action token + a controller-side guard (D102, see
  [controller auth.md](../../controller/docs/architecture/auth.md)). This refines — does not break —
  the rule above: the long-lived server is still pull-only, and the action still goes through the one
  orchestration boundary (D043) rather than mutating cluster state directly.
- **The worker daemon's on-disk state is private (D099).** Its runtime/durable state (the session
  registry `runtime-state.json`) lives in a per-env directory `<env-id>/state`, mounted into the env
  pod at `/var/lib/kubecoder-worker`, owned solely by the daemon — no other component reads or writes
  its contents; cross-component access goes through the worker's documented endpoints (③ + the SSE
  stream). The controller owns the directory's *lifecycle* (provision + chown at create, preserve on
  restart, wipe on reset, remove on delete) but never its *contents*.
- **The bot never touches Kubernetes, OpenBao, or the worker.** Surfaces ① and ② are its whole
  world; it is a thin adapter over the controller (D040). Operator → bot auth is a Telegram user-id
  allowlist.
- **The controller owns all orchestration.** It is the only component that talks to the cluster and
  to the worker, and the only one that mounts the durable share (see
  [shared-home.md](../platform/shared-home.md)). The controller is the leading subproject: a wire
  contract change ripples outward from it to the bot and worker.
