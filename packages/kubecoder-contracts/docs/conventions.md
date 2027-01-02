# Wire model conventions

How a model in `src/kubecoder_contracts/` declares absence, serializes it, closes its enums, and
decides what belongs on the wire at all. The base classes themselves are
[base-classes.md](base-classes.md); the mechanical style is [code-style.md](code-style.md).

## Optionality and defaults

- Optional scalars are `X | None = None` — `Environment.ref`, `PodInfo.node_name`.
- Collections default through `Field(default_factory=list)` / `default_factory=dict`, never a
  mutable literal — `Environment.services`, `Manifest.secrets`.
- A nested model that should always exist defaults through `default_factory=<Model>` —
  `WorkerEnvConfig.preamble`, `Manifest.capabilities`, `Manifest.preamble`.
- A nested model is `X | None = None` only when its absence *means* something: `Environment.pod` is
  null while the env is stopped or deleting; a `WorkerEnvConfig` with no `code_tunnel` means an env
  with no tunnel at all, which the worker answers `409 capability-unavailable` — the shape every env
  carries on a deployment that does not enable the tunnel (D219). Say which, inline at the field.
- A **scalar**'s null carries meaning on the same terms, and saying so matters more than it does for
  a nested model, because a scalar usually has a zero its absence could be mistaken for.
  `CapacityView.used_memory` and `CapacityEnvironment.used_memory` (D190) are the worked example:
  null is **no reading** — the metrics API did not answer, the env has no pod, the pod carries no
  sample — while `"0"` is a reading of zero. Three layers hold the two apart, each in its own idiom:
  the field declares it here, the controller's capacity projection leaves `None` where a metrics tier
  did not answer instead of formatting a zero quantity, and the bot's Capacity view branches on
  the null to report usage unavailable instead of rendering a figure. A producer that defaults such a
  field to zero, or a consumer that reads zero as absent, breaks the field at that layer.
  `CapacityView.max_environments` on the same view is the other flavour, where the mistakable value
  is not zero but *unlimited*: null means the node has neither a `maxEnvironments` entry nor the
  deployment's default, which is the state the admission gate refuses everything on (D140), so a
  consumer reading it as "no limit" would render the opposite of what it says. Its neighbours `running_environments`,
  `overflow_environments`, `overflow_slots` and `exempt_environments` are left **required** — the
  counts are always knowable, and a defaulted zero would read as an idle node, no overflow or no
  exempt environment.
- A **tri-state** boolean — true, false, or unstated — is declared where the third state is
  load-bearing, and its carrier need not be a `bool | None` field. The manifest's kubeconfig grants
  (D085) are the worked example, and they are free-form `ManifestCapabilities` extras rather than
  declared fields like `github`, `fleetAdmin` and `capacityExempt`
  ([base-classes.md](base-classes.md)): a key absent from `.grants` inherits the deployment's
  default for that grant while an explicit `true`/`false` forces it ([the controller's kubeconfig
  projection](../../../controller/docs/kubernetes/secrets-and-kubeconfig.md)). That is why an
  authored `false` is carried rather than dropped, and why a non-boolean value is refused rather
  than coerced ([manifest-validation.md](manifest-validation.md)).
- On the worker's persisted registry an absent optional reads as the safe answer, so that a row
  written before the field existed degrades to it. `SessionEntry.was_working` and
  `SessionEntry.nudge_queued` both read as "no" when absent, so such a row, or one whose evidence
  could not be established, ends in *no* restore nudge rather than a false one.
  `SessionEntry.was_working_shell` absent beside a true `was_working` reads as a turn in flight,
  the reading a worker that could not tell the two apart always gave, and an absent
  `SessionEntry.nudge_exclusion` is no exclusion in effect.

A field is left **required** when a default would let a wrong value pass quietly.
`Capabilities.samba.enabled` (D170) has no default anywhere on its path for exactly that reason: a
defaulted `False` would let some later `Capabilities` construction report "no samba", vanish the
operator's share line, and still leave the suite green. `Environment.mode` (D205) is required for the
same reason: the safe-looking default is `normal`, and a projection that forgot to fill it would hand
every consumer an environment that looks like it is running what its operator declared. `SessionView.mode` is required for a second
reason — its natural default `interactive` is a non-Go-zero string, which the codegen's
non-Go-zero-default guard rejects (see [go-codegen.md](go-codegen.md)).

## Optionals serialize as present `null` keys (D083)

The package never uses `exclude_none`. An unset optional appears on the wire as an explicit `null`,
never dropped, so a pushed `state` frame and a read of the same model carry the **identical shape**.
That is what lets a client apply a frame or a `GET /environments` snapshot through one code path.

Two consequences:

- The Go projection does **not** inherit the rule. Go `omitempty` drops a zero leaf — an **empty
  list included** — so a collection a Go surface serves reaches the wire as an absent key rather
  than `[]`, and its consumer reads absence as the empty list. That is why the projection is
  parse-compatible rather than byte-identical (D067, [go-codegen.md](go-codegen.md)).
- A list that is a *channel* rather than an option is `[]`, not null **wherever these models do the
  serializing**. `Environment.issues` is always present and empty when there is nothing to report,
  so a consumer renders it unconditionally instead of branching on absence.

## Enums

String enums subclass `enum.StrEnum`, so they serialize as their string form with no encoder. The
rule is that the **member name is a clean Python identifier and `.value` is the verbatim wire slug**,
which may hold characters an identifier cannot: `PortType.tcp_udp = "tcp/udp"`,
`SessionRegistryStatus.was_running = "was-running"`, `ProblemType.not_found = "not-found"`. The slug
is the contract — never rename one to match its member.

Behaviour hangs off an enum when it belongs to the type rather than to a caller:
`EnvStatus.counts_against_admission` answers "does this status count against the admission gate"
(D013) once, on the status itself. It is one term of the controller's gate, not the whole of it —
an env holding a pod occupies a slot whatever its status
([admission.md](../../../controller/docs/lifecycle/admission.md)).

The sets are closed, and some are closed *against each other*:

- **`PortType`** is a closed L4 set — `http | https | tcp | udp | tcp/udp` — with no catch-all
  `other`, so every exposed port is classifiable to an L4 protocol (D084). The expansion to actual
  protocols is [shared-rules.md](shared-rules.md).
- **`SessionRegistryStatus` and `SessionState` are disjoint.** `was-running` is the SIGTERM teardown
  marker in the persisted registry and must never surface on a live session list.
- **`SetupStepStatus` and `StepStatus` are separate enums** covering separate concerns: readiness
  `failed` is fatal and holds `ready=false`, advisory setup `failed` is non-blocking.
- **`EnvMode` has exactly two members** — `normal` and `recovery` — because there are exactly two
  shapes a pod is composed from: the environment's own configuration, or the constant floor
  ([the controller's recovery-mode doc](../../../controller/docs/lifecycle/recovery-mode.md), D205).
  A third value would mean a third shape, which is a design decision, not a wire change.
- **`IssueSeverity` has exactly two members**, and their *definition* lives on the enum rather than
  in prose a producer would have to hunt for: `error` means the environment can't start, `warning` is
  everything else. There is deliberately no `info` — a level nobody acts on gets ignored, and an
  ignored level is worse than an absent one. Adding a third is a new decision.

## The wire model leads; the projection adapts (D165)

A wire model is designed for **what the operator needs to see**, and the projection that fills it
adapts the internal sources to that shape — never the reverse. A field that exists on the wire only
because some internal producer happens to be shaped that way is a **leak, not a contract**: it turns
the API into a mirror of the controller's mechanics and grows a new field every time a new mechanic
appears.

`Environment`'s advisory surface is the worked example that produced the rule. It had accumulated one
field per detection mechanism, so its shape was driven by its data sources — exactly that inversion.
The correction is **one generic channel** that a new problem source files *onto*, rather than a
fourth field growing beside the other three; the per-mechanism fields it absorbed were retired with
their last producer.

**The rule binds advisories.** Pod **facts** may sit on `PodInfo` beside `restart_count`:
`restart_reason` and `restart_exit_code` say what Kubernetes observed about the pod, not what the
operator should do about it, and their consumer renders a transient message that reports the fact and
is gone — not a card entry that would have to be cleared. What must not grow is
a per-detection-mechanism *advisory* field beside `issues`; the nested `PodRestart` advisory that
retirement removed stays removed.

`Environment.mode` (D205) is the other thing the rule does not bind, and for a reason worth naming:
it is the environment's **declared state**, written by the controller and read back, not a detection
some producer made about it. Consumers branch on it — every recovery banner keys off `mode` — so that
they never have to parse the prose of the entry that explains it, which the no-discriminator rule
below would otherwise force. A field earns that place by being state the environment carries, never
by being a second, machine-readable way to say what an entry already says.

- **`Environment.issues: list[EnvIssue]`** is that channel, always present, `[]` when empty.
- **An entry is pure prose** — `severity`, `title`, optional `detail`, optional `time`. No `kind`, no
  id, no machine-readable discriminator, so a consumer cannot branch on issue identity and producers
  own their own wording. `time` is optional because an entry re-derived on every read has no
  meaningful timestamp; `detail` is optional because a title-only entry is valid.
- **Entries carry no action and no action payload.** Where an operator action exists a separate field
  carries it — `Environment.cleanup_pending` — and the entry's prose points the operator at it.
- **`EnvIssue` is not wire-only.** It is designed for two homes, this wire field and the controller's
  persisted issue list, so it must round-trip through plain JSON persistence as faithfully as through
  the API. That is why it stays a plain `CamelModel` with no wire-side-only behaviour on it.
- **`SetupStatus` is deliberately not folded in.** It carries per-step command output and renders
  differently; a generic prose channel would not serve it.
