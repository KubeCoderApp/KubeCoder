# Surface ③ — the control API

The worker's control API (`internal/server`, built by `New`) is surface ③ — inbound from the
controller (south). It is a plain `net/http` mux bound on the control port (`0.0.0.0`, default 44555).
Routes hold **no logic**: each delegates to the runtime's capability, setup, or session seam and
serialises the result. The contract is `api/worker-api.md`.

## The routes

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /healthz` | none | liveness |
| `GET /readyz` | none | the load-bearing ready signal — 503 until setup completes |
| `GET /status` | bearer | the full `WorkerStatus` snapshot (phase + capabilities + setup) |
| `GET /capabilities/claude-code` | bearer | the read-only claude-code status |
| `GET\|POST\|POST /capabilities/code-tunnel[/start\|/stop]` | bearer | tunnel status / start / stop |
| `GET\|POST /sessions`, `DELETE /sessions/{name}`, `POST /sessions/{name}/clear` | bearer | the session primitives |
| `GET /sessions/cwds` | bearer | the launch-cwd candidate list (proxied by the controller on surface ①) |
| `POST /env-name` | bearer | the live-rename push: rewrite/remove the per-pod env-name file (204) |
| `GET /notifications` | bearer | the SSE notification stream |

`/healthz` and `/readyz` are unauthenticated (Kubernetes probes); `/readyz` reports per-step setup
progress and is 503 until ready (see [../setup/state-machine.md](../setup/state-machine.md)).
Everything else requires the per-env bearer token (see [auth.md](auth.md)).

## Conventions

- **Capability shape.** A capability is a runtime interface (`ClaudeCode`, `CodeTunnel`, `Sessions`)
  fronted by a thin route; a tunnel route first calls `requireTunnelEnabled`, which 409s
  `capability-unavailable` when the env carries no tunnel.
- **Idempotent mutations.** `DELETE /sessions/{name}` returns 204 even for an unknown/already-stopped
  name, and tunnel `stop` is a no-op when inactive — mirroring the controller's idempotent-lifecycle
  contract.
- **Surface-③ start carries an optional cwd.** `POST /sessions` decodes the generated
  `SessionStartRequest{Cwd}` **forgivingly** — a present `cwd` launches (and records, D081) the
  session in that directory through the single rule (D091); an absent/empty/malformed/extra-field
  body defaults to the env's cwd and never 4xxs (D104). The candidate cwds come from the
  [launch-cwd discovery routine](../sessions/launch-cwd-discovery.md).
- **The live-rename push (`POST /env-name`).** The controller pushes the env's new display name here
  on a rename so the running pod's `/run/kubecoder/env-name` file (which feeds the in-pod shell
  prompt) reflects it without a restart. The body is the inline `{"name": "<trimmed>"}` — **not** a
  shared contract model, kept off the worker Go-codegen closure — decoded **forgivingly** like
  `POST /sessions` (a decode error / empty body leaves the name `""` and clears the file; the sole
  caller, the controller, always sends a well-formed body). A non-empty name rewrites the file; an
  empty name removes it; the route answers **204**. A local write/remove failure surfaces a **500**
  problem+json, but that 500 is **worker-internal best-effort** — the controller treats the push as
  best-effort and swallows any failure (CT-07), so it is an honest internal-failure code we report,
  **not** a controller-relied-on contract guarantee (the wire contract lists `[204, 401]`).
- **Errors** are RFC 9457 problem+json (see [problem-json.md](problem-json.md)).
