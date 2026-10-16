# Wire contracts and worker-local shapes

The worker's wire types are **not** hand-written. `internal/contracts` is a generated, normalized
projection of the Python `kubecoder-contracts` package (D067) — the executable counterpart of the
`api/*.md` surfaces. Treat it as read-only output.

- **Never hand-edit anything under `internal/contracts/`.** It is regenerated from the Pydantic source
  and drift-gated in CI; a manual edit is overwritten and fails the gate.
- The projection is **parse-compatible, not byte-identical** with the Python models: Go `omitempty`
  drops a zero leaf the Python side serialises as present-but-null. That is why the worker's tests
  decode-and-assert against the contract type rather than comparing raw JSON bytes
  ([testing.md](testing.md)).
- The package is not purely Go types — it also embeds the MCP tool-definition artifact the loopback
  server serves verbatim ([api/mcp-server.md](api/mcp-server.md)).
- The codegen pipeline, the worker-closure rule and the CI drift gate live with the source in the
  [contracts go-codegen doc](../../packages/kubecoder-contracts/docs/go-codegen.md). Read that before
  adding a field or enum value the worker consumes.

## What is deliberately worker-local

Not every shape the worker exchanges is a wire contract. Three families stay local, and each stays
local for a reason.

**In-process state** — `config.Config`, `runtime.Runtime`, `claudemd.Context`, `setupstate.Step`,
`projectcli.Manifest`. These never cross a wire at all.

**Loopback shapes.** The localhost sub-path's `StartRequest` / `StartResponse`, `OpenRequest` /
`OpenResponse`, the SessionStart-hook `session.Report` and the VS Code window's `viewerReport` are
deliberately non-wire (D082) — and the turn-boundary poke is the sub-path's one route with no body at
all, in either direction, so it has no shape to be either
([api/localhost-subpath.md](api/localhost-subpath.md#turn-boundary-poke)). Because
they are worker-private on both ends, a field can be added to them with no contract change and no Go
regeneration — which is exactly how the VS Code window id reached both create and open bodies while
the surface-③ request gained nothing, the bot having no window to name. The response halves carry
`deliverable`, the field surface ③ deliberately strips.

**Tolerant projections of somebody else's document.** `controllerclient` decodes the controller's
surface-① responses into its own subset types — the rename result, the `Problem` a non-2xx carried
(its `type`, `title` and `detail`, plus five `admission-blocked` extension members — `node`,
`runningEnvironments`, `maxEnvironments`, `overflowEnvironments` and `exemptEnvironments` — and a
`validation-error`'s `errors` list, which `kc` renders), the catalog view, a `Timer` subset carrying
only what `kc timer list` renders beside the document it was decoded from
([timer-cli.md](timer-cli.md)), and an `Environment` subset that reads only what `kc` renders from
the controller: the **live** fields, and the declared `repos` and the capacity exemption — what `kc
env describe` reports as `config.yaml` declares it now rather than as the pod was composed. The
compose-time half of the rundown comes off the pod's own env file instead
([env-describe.md](env-describe.md)), so the other fields a config edit could arrive early through —
the ports, the endpoints, the memory limit, the compose-time capabilities — are not decoded here at
all. They are explicitly *not* contracts: the worker is a client here, and a tolerant subset means a
controller field addition cannot break `kc`. `envdescribecli` then projects that further into its
**own** render shape, so `--output=json` emits kc's view rather than the raw controller document;
`kc timer list --output=json` is the one that emits the controller's documents, verbatim, from that
kept original. Tolerance is not silence for the **capabilities** block: its leaf set is pinned to
the contracts package's model by a shared fixture, so a capability the controller gains and this
subset misses reds instead of quietly leaving `kc env describe`
([capabilities-inventory.md](../../packages/kubecoder-contracts/docs/capabilities-inventory.md)).
The catalog subset's json tags double as `kc catalog --output=json`'s render shape, deliberately
mirroring the controller's projection verbatim — which is why a service and a toolchain decode into
**two** shapes rather than one shared entry: only the toolchain carries the memory limit and the
home overlays, only the service carries `mountWork`, and a verbatim mirror cannot emit a key the
controller does not. Claude Code's own per-process status file is read the same way — a four-field
subset (the session id, the status and the file's two timestamps) that ignores everything else, so a
`claude` release adding keys cannot break the parse
([sessions/restore-nudge.md](sessions/restore-nudge.md)).

`projectcli.Manifest` is the one hand-written **mirror** of a contracts model — `.kubecoder/project.yaml`
— kept outside the codegen closure because its `str | list[str]` union has no faithful Go projection.
No gate covers it; see [project.md](project.md).

Never redefine a wire shape or hand-roll its JSON.
