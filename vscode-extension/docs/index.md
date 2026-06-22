# VS Code extension documentation index

Topic-area docs for the KubeCoder session-restore VS Code extension. Each link below points
at one focused area.

- [code-style.md](code-style.md) — the JS/Node code-style baseline: the module layout (pure
  `lib/` vs `vscode` wiring), CommonJS, the zero-runtime-dependency rule, quiet-failure
  logging, and naming.
- [testing.md](testing.md) — the `node --test` layout, the pure-module and localhost-http
  fixture patterns, and what "covered" means here (the LV-03 host-bound behaviour is out of
  automated scope).

## Maintaining this index

This file is a pure fan-out index — it only links to the topic docs above, with a one-line
description each. When you add a new topic-area doc under `docs/`, add a line here; when you
remove one, delete its line. Keep the descriptions to a single line and put the actual
content in the topic file, not here.
