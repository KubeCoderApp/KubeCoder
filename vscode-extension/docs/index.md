# VS Code extension documentation index

Topic-area docs for the KubeCoder session-restore VS Code extension. Each link below points
at one focused area.

- [conventions.md](conventions.md) — what the extension is and does (reopen panels, never
  recreate sessions; D095), the `vscode`-free testability split, and the
  workspace-extension kind.
- [restore-flow.md](restore-flow.md) — activation (onStartupFinished, never-throw), the two
  idempotency guards, the `planRestore` scoping/ordering/dedupe pipeline, the shared
  `openPanel` create path, the transient-terminal + `kc session attach`-as-the-panel-process
  model (D169),
  the live open-session SSE consumer (`lib/events.js` + `planOpen`, no-focus/no-folder-scope,
  reconnect resilience, teardown), and the window-id routing that decides which window opens
  an incoming panel.
- [window-title.md](window-title.md) — the single `${kubecoderRootName}` window-title variable
  (D175): what it renders, its two inputs, the context-key + directory-watch mechanism behind
  live rename tracking, and why the `registerWindowTitleVariable` call is unguarded.
- [packaging.md](packaging.md) — `npm run package` → `.vsix`, the zero-runtime-dep / devDep-pin
  rules, and the worker-owned embed → `--install-extension` → `kc session attach` contract this
  artifact plugs into.
- [code-style.md](code-style.md) — the JS/Node code-style baseline: CommonJS + strictness, the
  zero-runtime-dependency rule, quiet-failure logging, error handling, and verbatim path
  compares.
- [testing.md](testing.md) — the `node --test` layout, the pure-module and localhost-http
  fixture patterns, and what "covered" means here (the LV-03 host-bound behaviour is out of
  automated scope).

## Maintaining this index

This file is a pure fan-out index — it only links to the topic docs above, with a one-line
description each. When you add a new topic-area doc under `docs/`, add a line here; when you
remove one, delete its line. Keep the descriptions to a single line and put the actual
content in the topic file, not here.
