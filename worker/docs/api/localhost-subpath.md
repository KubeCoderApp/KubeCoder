# The localhost session sub-path

A second listener, bound to `127.0.0.1:44556` only, serves an **unauthenticated** session sub-path
for in-pod callers (D071). It is the deliberate, localhost-scoped exception to the API boundary: same-
pod callers (the connect CLI) shouldn't need the per-env control token, and binding to loopback keeps
that token boundary intact for every external caller.

## The bind is the boundary

`server.NewLocal` (`internal/server/localserver.go`) mounts the `/local/*` routes and carries **no**
`requireToken`. The surface-③ mux (`server.New`) keeps the token on every protected route and **never
mounts a `/local/*` route**, so a `/local/*` request against the pod IP is a 404 — proving the
boundary is the bind, not a path check. Both listeners reuse the **same** `rt.Sessions` seam; there is
no second registry/tmux implementation.

## The routes

- `GET /local/sessions` — the **summary-enriched** session list. Identical to the surface-③ list
  except each view may carry a best-effort `/resume`-style summary (read from the session's transcript
  tail); ordered most-recently-active first so the picker renders in order from one call. The
  surface-③ `GET /sessions` deliberately omits the summary (it never calls the summarizer), so the
  pod-IP list stays summary-absent.
- `POST /local/sessions` — start a fresh session in the request body's **cwd** (the TUI's pwd). The
  body is decoded **forgivingly**: an empty/absent/malformed body yields cwd `""` (default to the env
  cwd), never a 4xx — the localhost surface is the TUI's own trusted in-pod client (`StartRequest` is
  a worker-local, non-contract shape, D082, so carrying the pwd needs no wire change).
- `GET /local/sessions/{name}` — connect-info for one session (summary-enriched); an unknown name is
  404 `not-found`.

The CLI side that drives these is the connect picker ([../sessions/connect-cli.md](../sessions/connect-cli.md)),
reached through the `localclient` HTTP client — the only caller (no worker→controller surface, D002).
