# Worker documentation index

Topic-area docs for the KubeCoder worker. Each link below points at one focused area.

- [code-style.md](code-style.md) — the Go formatting/vet rules, error-handling and logging
  patterns (`log/slog`), and the package-layout conventions the worker actually uses.
- [testing.md](testing.md) — how the `*_test.go` files are organized, the shared
  `internaltest` factory + fake capabilities, `httptest` API tests, and how filesystem /
  subprocess / tmux / tunnel / clock behaviour is faked via injectable seams.
- [conventions.md](conventions.md) — the worker's structural conventions: the `cmd/worker` +
  `internal/{server,capability,setup,…}` layout, per-env-token bearer auth, the
  ConfigMap/Secret input contract, the setup state machine, the control port, filesystem
  helpers, and use of the generated `internal/contracts` package.

## Maintaining this index

This file is a pure fan-out index — it only links to the topic docs above, with a one-line
description each. When you add a new topic-area doc under `worker/docs/`, add a line here;
when you remove one, delete its line. Keep the descriptions to a single line and put the
actual content in the topic file, not here.
