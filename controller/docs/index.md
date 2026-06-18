# Controller documentation index

Topic-area docs for the KubeCoder controller. This page is a pure fan-out — the rules live in
the linked files. Plan-writers survey this index to build the required-reading list for each
plan.

- **[code-style.md](code-style.md)** — the ruff ruleset (py313, line 100, E/W/F/I/B/C4/UP),
  type-hint expectations, and the error-handling + logging patterns the controller uses.
  *Required reading for every plan.*
- **[testing.md](testing.md)** — how `controller/tests/` is organized, the pytest conventions
  (`--import-mode=importlib`), and the real `conftest.py` fixtures / `FakeCoreV1` / TestClient
  / `InlineExecutor` patterns that let a test stand up the runtime with no cluster.
- **[conventions.md](conventions.md)** — the controller's architecture conventions: the
  request → service → k8s-client layering, the reconcile-from-cluster (no-DB) model,
  event emission against the contract, the shared `kubecoder-contracts` models, ESO-projected
  secrets, per-hop bearer auth, and the anyio/async patterns.

## Maintaining this index

When you add a new topic-area doc under `docs/`, add a one-line entry here so the survey picks
it up. Keep entries to a single descriptive line; the detail belongs in the linked file, not
in this index. Plan-writers dispatch an Explore agent to survey `docs/`, so a doc that isn't
linked here is a doc that won't be read.
