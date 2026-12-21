# The surface-③ route inventory (CN-07)

A wire model can be perfectly projected and still be unreachable, because the *route* that carries it
moved. The route inventory guards that separately from the models: the repo-root fixture
`contracts_fixtures/surface3_routes.json` enumerates the token-authed surface-③ contract routes as
`{method, path, status}`, and each side checks itself against it.

This is a **distinct mechanism from the codegen drift gate** (D133 covers both). The emitter never
reads this fixture, and the re-emit gate does not enforce route drift — nothing in
[go-codegen.md](go-codegen.md) should be read as if it did.

## What each side asserts

- **The worker** (a Go test over its live mux) drives every *fixture* route against the built handler
  and compares the observed status against the declared one, and the pattern the mux matched against
  the route's own method and path — so a literal `/sessions/<x>` row the mux lacks, which
  `GET /sessions/{name}` would answer, still fails.
- **The controller** (a Python test over its worker client) asserts that every route its client calls
  appears in the fixture, matched on `(method, path)`.

Both sides carry a negative self-check that reds on one-sided drift, so the assertion cannot rot into
a tautology.

## What it does not catch

The two checks are one-directional, in opposite directions, and neither is an equality:

- The worker's check is *fixture ⊆ mux*. It introspects no route table, so a route the worker
  registers but the fixture omits passes.
- The controller's check discards `status`. Status drift is only ever caught on the Go side.

So the fixture is authoritative about routes the contract *promises*, not about the complete set the
worker serves. When you add a surface-③ route, add it to the fixture in the same change — nothing
will notice its absence.
