# Wire contracts

The worker's wire types are **not** hand-written. `internal/contracts` is a generated, normalized
projection of the Python `kubecoder-contracts` package (D067) — the executable counterpart of the
`api/*.md` surfaces. Treat it as read-only output.

- **Never hand-edit anything under `internal/contracts/`.** It is regenerated from the Pydantic
  source and drift-gated in CI; a manual edit is overwritten and fails the gate.
- The projection is **parse-compatible, not byte-identical** with the Python models: Go `omitempty`
  drops a zero leaf the Python side serialises as present-but-null. This is why the worker's tests
  decode-and-assert against the contract type rather than comparing raw JSON bytes (see
  [testing.md](testing.md)).
- The full codegen pipeline, the worker-closure rule, and the CI drift gate live with the source in
  the [contracts go-codegen doc](../../packages/kubecoder-contracts/docs/go-codegen.md). Read that
  before adding a field or enum value the worker consumes.

The worker's **own** structs — `config.Config`, `runtime.Runtime`, `claudemd.Context`,
`setupstate.Step`, the `session.Report` (the SessionStart-hook started-session report) and its
`runtime.SessionReport` interface form, the `localclient.StartRequest` / `OpenRequest` — are
*in-process* state, not wire types, and stay local. Some are deliberately non-wire shapes precisely
so they need no contract change (e.g. the localhost `StartRequest` and the started-session report,
D082). That is what let the VS Code window id be threaded onto both localhost create/open bodies and
onto the open-session signal with **no** contract change and **no** Go regeneration — while the
surface-③ `contracts.SessionStartRequest` gained nothing, because the bot has no window to name.
Never redefine a wire shape or hand-roll its JSON.
